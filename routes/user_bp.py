import json
# routes/user_bp.py
from flask import (Blueprint, render_template, redirect, request, session, url_for, flash, abort, g,
                   current_app, jsonify)
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError

from core.database import db
from database.models.family.family_member import FamilyMember
from database.services.CRUD.services import invoice_service
from routes.invoice_bp import back_url, add_card, detail_url, payer_choices, payment_choices, refuse
from services import stats_service, trackers
from services.document_kinds import DOCUMENT_KINDS
from services.export_service import CATEGORY_LABELS, FORMER_MEMBER, payer_name, tags_of
from services.invoice_fields import to_iso_date
from services.payment import BILLING_CYCLES, METHODS, NEW_CARD, cycle_label
from services.record_form import RecordError, ask_about_date, parse_payer, parse_payment, parse_record, saved_form, version
from utils.decorators import OwnRecords, family_member_required, own_records_allowed

user_bp = Blueprint("user", __name__, url_prefix="/user")

RECENT_INVOICES = 5
# 首頁可以切換的分析，第一個是預設
VIEWS = {"spending": "錢花在哪裡", "items": "常買哪些東西"}


# ---------- 模板用的顯示格式 ----------
@user_bp.app_template_filter("money")
def money(amount):
    """ 1234.5 → NT$ 1,234.5；負數的減號放在最前面 """
    digits = f"{abs(amount):,.2f}".rstrip("0").rstrip(".")
    return f"{'−' if amount < 0 else ''}NT$ {digits}"

@user_bp.app_template_filter("month_name")
def month_name(month):
    """ 2026-01 → 2026 年 1 月 """
    return f"{int(month[:4])} 年 {int(month[5:7])} 月"

@user_bp.app_template_filter("kind_label")
def kind_label(kind):
    """ receipt → 收據 """
    return DOCUMENT_KINDS[kind].label

@user_bp.app_template_filter("taiwan_time")
def taiwan_time(moment):
    """ 資料庫存的是主機當地時間（雲端主機是 UTC），顯示時換成台灣時間 """
    return moment.astimezone(stats_service.TAIWAN).strftime("%Y-%m-%d %H:%M")

user_bp.add_app_template_global(payer_name)
user_bp.add_app_template_global(tags_of)
user_bp.add_app_template_filter(cycle_label, "cycle_label")      # monthly → 每月

@user_bp.app_template_global()
def billing_cycle_choices():
    """ 單據表單的繳費週期選項 {key: 顯示文字} """
    return {key: label for key, (label, _) in BILLING_CYCLES.items()}

def chosen_view():
    """ 網址指定的分析優先，並記住供下次使用；沒有指定時用上次的選擇 """
    view = request.args.get("view")
    if view in VIEWS:
        session["spending_view"] = view
    elif view is None:
        view = session.get("spending_view")
    return view if view in VIEWS else next(iter(VIEWS))

def family_or_own_invoices(membership):
    """ 家庭成員看全家的，沒有家庭的人看自己存過的 """
    if isinstance(membership, OwnRecords):
        return invoice_service.get_own_invoices(membership.user_id)
    return invoice_service.get_family_invoices(family_id=membership.family_id)

# ==========================================================
#  使用者 Dashboard（家庭層：自己的家庭 / 單據紀錄）
# ==========================================================
# ---------- User：Index（首頁） ----------
@user_bp.route("/")
@login_required
@own_records_allowed
def user_index():
    """ 記帳主頁：某個月的花費，以及最近記下的幾張單據；帶 ?year= 時改看一整年 """
    membership: FamilyMember = g.membership
    family = membership.family
    invoices = family_or_own_invoices(membership)
    if not invoices and isinstance(membership, OwnRecords):
        return redirect(url_for("join.start"))         # 還沒有家庭也沒存過單據，先建立或加入家庭
    if "year" in request.args and "month" not in request.args:
        return render_template(                        # 每年花費：同一頁，網址帶 ?year=2026
            "dashboard/user/year.html",
            family=family,
            membership=membership,
            nicknames=family.nicknames,
            former_member=FORMER_MEMBER,
            report=stats_service.year_report(invoices, request.args.get("year")),
        )
    return render_template(
        "dashboard/user/index.html",
        family=family,
        membership=membership,
        nicknames=family.nicknames,
        former_member=FORMER_MEMBER,
        views=VIEWS,
        view=chosen_view(),
        report=stats_service.month_report(invoices, request.args.get("month")),
        recent=stats_service.read_invoices(invoices[:RECENT_INVOICES]),
    )

# ---------- User：Invoice List（全部單據）----------
@user_bp.route("/invoices")
@login_required
@own_records_allowed
def user_invoices():
    """ 全家的單據，可篩選與換頁 """
    membership: FamilyMember = g.membership
    family = membership.family
    invoices = family_or_own_invoices(membership)
    if not invoices and isinstance(membership, OwnRecords):
        return redirect(url_for("join.start"))         # 還沒有家庭也沒存過單據，先建立或加入家庭
    criteria = stats_service.InvoiceFilter.from_args(request.args)
    # 「整理」才在列表上放編輯／刪除；唯讀家人不放這顆（要改加入前自己存的，從明細頁改）
    manage = request.args.get("manage") == "1"
    can_manage = membership.family_role.value != "viewer" and any(
        membership.can_edit_record(invoice) for invoice in invoices)
    toggle_args = {key: value for key, value in request.args.items() if key != "manage"}
    if not manage:
        toggle_args["manage"] = 1
    return render_template(
        "dashboard/user/invoices.html",
        membership=membership,
        manage=manage,
        can_manage=can_manage,
        manage_toggle_url=url_for("user.user_invoices", **toggle_args),
        nicknames=family.nicknames,
        former_member=FORMER_MEMBER,
        criteria=criteria,
        result=stats_service.search_invoices(invoices, criteria, request.args.get("page", 1, type=int)),
        payments=stats_service.payments_used(invoices),
        months=stats_service.months_with_invoices(invoices),
        categories=stats_service.CATEGORIES,
        kinds=DOCUMENT_KINDS,
    )

# ---------- User：Invoice Edit（更新） ----------
@user_bp.route("/invoices/<int:invoice_id>/edit", methods=["GET", "POST"])
@login_required
@family_member_required
def user_edit_invoice(invoice_id):
    """ 編輯單據：GET 是表單，POST 收表單送出的 JSON；掃描讀到的原文不會改變 """
    membership: FamilyMember = g.membership
    invoice = invoice_service.get_by_id(invoice_id)
    if not invoice or invoice.is_deleted:  # 垃圾桶內的單據要先復原才能編輯
        abort(404)
    if not membership.can_edit_record(invoice):
        abort(403)
    if request.method == "GET":
        data = saved_form(invoice)
        data["明細"] = trackers.form_value(invoice)                 # 油錢、水電瓦斯的明細（交易內容讀到的也放進去）
        return render_template("dashboard/invoice_form.html", data=data,
                               detail_state=trackers.form_state(membership),
                               back_url=back_url("user.user_index"),
                               payers=payer_choices(membership, invoice),
                               methods=METHODS, cards=payment_choices(invoice), new_card=NEW_CARD,
                               kinds=DOCUMENT_KINDS, item_categories=CATEGORY_LABELS)

    data = request.get_json(silent=True)
    try:
        record = parse_record(data)
        record["payer_user_id"] = parse_payer(data, payer_choices(membership, invoice), invoice.payer_id)
        record["payment_method"], new_card = parse_payment(data, payment_choices(invoice))
        details = trackers.parse_details(data, membership)
        duplicate = invoice_service.find_duplicate(
            invoice.user_id, record["document_kind"], record["invoice_num"], record["invoice_date"],
            exclude_id=invoice.id)
        if duplicate:
            return refuse("已經有另一張號碼與日期相同的發票", 409, detail_url=detail_url(duplicate))
        is_outdated = data.get("版本") != version(invoice)
        old_date = None if record["invoice_date"] == to_iso_date(invoice.invoice_date) \
            else ask_about_date(record["invoice_date"])
        if is_outdated or (old_date and data.get("已確認") is not True):
            outdated = is_outdated and "你編輯的時候，這張單據已經被改過了。要換成你現在寫的內容，請按「照樣儲存」。"
            # 帶回最新的版本：使用者看過說明再按一次，就會存進去
            return refuse("".join(filter(None, [outdated, old_date])), 409, needs_confirm=True, 版本=version(invoice),
                          detail_url=detail_url(invoice) if is_outdated else None)
        add_card(record, new_card)
        updated = invoice_service.update(invoice.id, commit=False, **record)
        trackers.save_details(updated, details, current_user.id, membership.family_id)   # 和單據在同一個交易裡
        db.session.commit()
    except RecordError as error:
        db.session.rollback()
        return refuse(str(error), 400)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("單據更新失敗")
        return refuse("沒有存成功，請稍後再試一次", 500)
    try:                                   # 打了拿掉過的名字，就放回常用（單據已經存好了）
        from database.models import form_choice
        items = json.loads(record.get("items_json") or "[]")
        category = record.get("category") or (items[0].get("category") if items else None)
        form_choice.restore_used(membership, current_user.id, record.get("for_whom"), record.get("sub_category"), category)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("常用選項更新失敗")
    flash("單據已更新", "success")
    return jsonify({"success": True, "redirect": back_url("user.user_index")})

# ---------- User：Invoice Delete（軟刪除）----------
@user_bp.route("/invoices/<int:invoice_id>/delete", methods=["POST"])
@login_required
@family_member_required
def user_delete_invoice(invoice_id):
    """ 軟刪除：is_deleted 標記為已刪除，不真的從資料庫移除，可從垃圾桶復原 """
    membership: FamilyMember = g.membership
    invoice = invoice_service.get_by_id(invoice_id)
    if not invoice:
        abort(404)
        
    if not membership.can_edit_record(invoice):
        abort(403)
        
    # 💡 呼叫服務層執行軟刪除
    invoice_service.soft_delete(invoice_id)
    back = back_url("user.user_index")
    entry = stats_service.read_invoices([invoice])[0]
    # 提示旁邊放「復原」：按錯了不用去垃圾桶找（base.html 畫出按鈕，送到 user_restore_invoice 再回到這一頁）
    flash({"text": "單據已移到垃圾桶", "restore_id": invoice.id, "next": back,
           "label": entry.title or entry.number_text}, "success")
    return redirect(back)

# ---------- User：Invoice Trash（垃圾桶）----------
@user_bp.route("/invoices/trash")
@login_required
@family_member_required
def user_invoice_trash():
    """ 垃圾桶列表：呼叫服務層獲取已刪除數據 """
    membership: FamilyMember = g.membership
    family = membership.family
    deleted_invoices = invoice_service.get_family_invoices(
        family_id=family.id,
        is_deleted=True
    )
    
    return render_template(
        "dashboard/user/trash.html", invoices=stats_service.read_invoices(deleted_invoices),
        nicknames=family.nicknames, membership=membership
    )

# ---------- User：Invoice Restore（復原）----------
@user_bp.route("/invoices/<int:invoice_id>/restore", methods=["POST"])
@login_required
@family_member_required
def user_restore_invoice(invoice_id):
    """ 從垃圾桶還原單據 """
    membership: FamilyMember = g.membership    
    invoice = invoice_service.get_by_id(invoice_id)
    if not invoice:
        abort(404)
    if not membership.can_edit_record(invoice):
        abort(403)
    if invoice_service.find_duplicate(invoice.user_id, invoice.document_kind, invoice.invoice_num,
                                      invoice.invoice_date, exclude_id=invoice.id):
        flash("家裡已經有同一張發票，不能再復原，否則會重複計算", "warning")
        return redirect(back_url("user.user_invoice_trash"))
    invoice_service.restore_from_trash(invoice_id)
    flash("單據已復原", "success")
    return redirect(back_url("user.user_invoice_trash"))      # 刪除提示的「復原」帶 next 回到原本的列表