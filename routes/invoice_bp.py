# routes/invoice_bp.py
import os
from flask_login import current_user, login_required
from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from sqlalchemy.exc import SQLAlchemyError

from core.database import db
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models import form_choice        # 載入後 create_all 才會建立 hidden_form_choices
from database.services.CRUD.services import invoice_service, payment_card_service
from routes.auth_bp import is_local_path
from services.document_kinds import DOCUMENT_KINDS
from services.invoice_fields import to_iso_date
from services.export_service import CATEGORY_LABELS, form_suggestions, full_table, payer_name, read_items, to_csv, whole_category
from services.image_service import UnreadableImage
from services.invoice_service import InvoiceService, method_label
from services.payment import METHODS, NEW_CARD
from services.record_form import RecordError, ask_about_date, parse_payer, parse_payment, parse_record, scan_originals, scanned_form
from services import stats_service, tracker_views, trackers
from services.stats_service import InvoiceFilter, filter_invoices
from utils.decorators import get_active_membership

invoice_bp = Blueprint("invoice", __name__, url_prefix="/invoice")


@invoice_bp.app_template_global()
def record_form_suggestions():
    """ 單據表單的建議：家裡以前記過的「給誰用」和分類小項，拿掉的不算，另外附上整理按鈕要用的資料 """
    if not current_user.is_authenticated:
        return {"給誰用": [], "細項": {}, "常用給誰用": ["全家", "父母", "小孩"], "常用細項": {},
                "已拿掉": {"給誰用": [], "細項": {}}, "可以整理": False, "整理範圍": None}
    return form_choices_state(get_active_membership())

def form_choices_state(membership):
    """ 常用選項的按鈕、打字提示、自己能放回的、能不能整理；表單的 JSON 與整理 API 都回傳這個 """
    hidden, mine = form_choice.hidden_choices(membership, current_user.id)
    state = form_suggestions(invoice_service.get_visible_invoices(current_user.id, membership), hidden)
    removed = {"給誰用": [], "細項": {}}
    for kind, category, value in mine:
        if kind == form_choice.FOR_WHOM:
            removed["給誰用"].append(value)
        else:
            removed["細項"].setdefault(category, []).append(value)
    scope = form_choice.scope_of(membership, current_user.id)
    state.update({
        "已拿掉": removed, "可以整理": scope is not None,
        "整理範圍": None if scope is None else ("family" if scope["user_id"] is None else "self"),
        "網址": {"拿掉": url_for("invoice.hide_choice"), "放回": url_for("invoice.restore_choice")},
    })
    return state

def _read_choice():
    """ 整理 API 送來的 {kind, category, value}；看不懂時丟出 RecordError """
    data = request.get_json(silent=True) or {}
    kind = data.get("kind")
    value = str(data.get("value") or "").strip()
    category = str(data.get("category") or "").strip() if kind == form_choice.SUB else ""
    if kind not in form_choice.KINDS or not value or len(value) > form_choice.VALUE_LIMIT:
        raise RecordError("看不懂要整理哪一個選項")
    if kind == form_choice.SUB and category not in CATEGORY_LABELS:
        raise RecordError("請先選分類")
    if kind == form_choice.FOR_WHOM and value == form_choice.WHOLE_FAMILY:
        raise RecordError("全家是預設，不能拿掉")
    return kind, category, value

def _change_choice(change):
    membership = get_active_membership()
    scope = form_choice.scope_of(membership, current_user.id)
    if scope is None:
        return refuse("唯讀家人不能整理常用選項", 403)
    try:
        kind, category, value = _read_choice()
        change(scope, kind, category, value)
    except RecordError as error:
        return refuse(str(error), 400)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("常用選項整理失敗")
        return refuse("沒有成功，請稍後再試一次", 500)
    return jsonify({"success": True, "常用選項": form_choices_state(membership)})

@invoice_bp.route('/api/choices/hide', methods=['POST'])
@login_required
def hide_choice():
    """ 從常用拿掉一個按鈕；家長／主人是全家，小孩只有自己。單據不會改 """
    return _change_choice(lambda scope, kind, category, value:
                          form_choice.hide_choice(scope, kind, category, value, current_user.id))

@invoice_bp.route('/api/choices/restore', methods=['POST'])
@login_required
def restore_choice():
    """ 放回自己範圍內拿掉的按鈕（小孩不能放回家長拿掉的） """
    return _change_choice(form_choice.restore_choice)

# 使用項目目錄下的 uploads 資料夾（解決 Windows /tmp 路徑問題）
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(PROJECT_DIR, 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)  # 確保資料夾存在

# 路由 1：負責「圖片上傳與辨識」，不負責存入資料庫
@invoice_bp.route('/', methods=['GET', 'POST'])
def index():
    return render_template('index.html')

@invoice_bp.route('/scan', methods=['POST'])
@login_required
def scan():
    img_file = request.files.get('file')
    if not img_file or img_file.filename == '':
        return refuse("沒有收到照片，請重新選擇", 400)
    try:
        form = scanned_form(InvoiceService.recognize(img_file), visible_cards())
        if not form.get("店名") and form.get("賣方統編"):
            form["店名"] = _remembered_shop(form["賣方統編"])      # 電子發票的 QR Code 沒有店名
        saved = _already_saved(form)
        if saved:                                                 # 一讀到就說，不用等按儲存
            form["提醒"] = [saved, *form.get("提醒", [])]
        return jsonify(form)
    except UnreadableImage as error:
        return refuse(str(error), 400)
    except Exception:
        current_app.logger.exception("照片辨識失敗")
        return refuse("照片沒有讀成功，請稍後再試一次", 500)

def refuse(message, status, **details):
    """ 沒有成功時的回覆；message 會直接顯示給使用者 """
    return jsonify({"success": False, "message": message, **details}), status

def detail_url(invoice):
    """ 明細頁的網址；看不到的單據（例如已停用的成員）回傳 None """
    return url_for("invoice.invoice_detail", invoice_id=invoice.id) if _can_view(invoice) else None

def payer_choices(membership, invoice=None):
    """ 可以選的付款人 {user_id: 名字}：啟用中的家人，編輯時再加上這張單據原本的付款人 """
    if membership is None:
        return {current_user.id: current_user.username}
    choices = {member.user_id: member.nickname for member in membership.family.members if member.is_active}
    if invoice:
        choices.setdefault(invoice.payer_id, payer_name(invoice, membership.family.nicknames))
    return choices

def visible_cards():
    """ 可以選的信用卡：自己和家人加入的 """
    return payment_card_service.visible(current_user.id, get_active_membership())

def payment_choices(invoice=None):
    """ 付款方式裡的信用卡；編輯時再加上這張單據原本記的，卡片刪掉了也還能保留 """
    choices = list(dict.fromkeys(card.label for card in visible_cards()))
    if invoice and invoice.payment_method and invoice.payment_method not in [*METHODS, *choices]:
        choices.append(invoice.payment_method)
    return choices

def add_card(record, new_card):
    """ 單據檢查都通過、要存之前才加入新的信用卡 """
    if new_card:
        record["payment_method"] = payment_card_service.find_or_add(
            current_user.id, get_active_membership(), *new_card).label

def back_url(default):
    """ 處理完後回到原本的頁面（例如篩選過的單據列表），只接受站內路徑 """
    target = request.values.get("next", "")
    return target if is_local_path(target) else url_for(default)

def _already_saved(form):
    """ 讀到的發票家裡已經存過時，回傳提醒的話；儲存時一樣會擋下 """
    number, day = form.get("發票號碼"), form.get("開立日期")
    if form.get("單據種類") != "invoice" or not number or not day:
        return None
    duplicate = invoice_service.find_duplicate(current_user.id, "invoice", number, day)
    if not duplicate:
        return None
    return "這張發票已經存過了，不用再存一次，可以按「刪除這張」。" if duplicate.user_id == current_user.id \
        else "家人已經存過這張發票，不用再存一次，可以按「刪除這張」。"

def _remembered_shop(seller):
    """家裡以前存過同一個賣方統編、有填店名的單據，就用那個店名；沒有就留空"""
    records = invoice_service.get_visible_invoices(current_user.id, get_active_membership())
    named = [record for record in records if record.seller_invoice_num == seller and record.shop_name]
    return max(named, key=lambda record: record.id).shop_name if named else None

# 路由 2：使用者核對後按下儲存，發送 POST 請求到這裡
@invoice_bp.route('/api/save_invoice', methods=['POST'])
@login_required
def save_invoice():
    """ 接收核對後的資料，檢查有沒有重複，再寫入資料庫 """
    membership = get_active_membership()
    if membership and membership.family_role == FamilyRole.VIEWER:
        return refuse("唯讀家人不能新增單據", 403)
    data = request.get_json(silent=True)
    try:
        record = parse_record(data)
        record["payer_user_id"] = parse_payer(data, payer_choices(membership), current_user.id)
        record["payment_method"], new_card = parse_payment(data, payment_choices())
        details = trackers.parse_details(data, membership)        # 油錢、水電瓦斯的明細數字（公升、度數…）
    except RecordError as error:
        return refuse(str(error), 400)

    kind, number, day = record["document_kind"], record["invoice_num"], record["invoice_date"]
    try:
        duplicate = invoice_service.find_duplicate(current_user.id, kind, number, day)
        if duplicate:
            message = ("這張發票已經存過了" if duplicate.user_id == current_user.id
                       else "家人已經存過這張發票，不用再存一次")
            return refuse(message, 409, detail_url=detail_url(duplicate))
        if data.get("已確認") is not True:
            # 用套票的 0 元洗車：同一天洗兩次也是兩次，不用問是不是重複
            free_wash = trackers.uses_pass_for_free(details, record["total_amount"])
            similar = None if free_wash else invoice_service.find_similar(
                current_user.id, membership, kind, number, day, record["total_amount"])
            questions = [ask_about_date(day), similar and _ask_about(similar, membership, day)]
            if any(questions):
                return refuse("".join(filter(None, questions)), 409, needs_confirm=True,
                              detail_url=similar and detail_url(similar))
        add_card(record, new_card)
        saved = invoice_service.create(**record, **scan_originals(data), user_id=current_user.id,
                                       family_id=membership.family_id if membership else None, commit=False)
        trackers.save_details(saved, details, current_user.id,       # 和單據在同一個交易裡
                              membership.family_id if membership else None)
        db.session.commit()
    except RecordError as error:           # 例如洗車套票剛好被用完了：單據也不存
        db.session.rollback()
        return refuse(str(error), 400)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("單據儲存失敗")
        return refuse("沒有存成功，請稍後再試一次", 500)
    try:                                   # 打了拿掉過的名字，就放回常用（單據已經存好了）
        items = read_items(saved)              # 有品項時，分類小項跟著第一個品項的分類（和表單一樣）
        category = saved.category or (items[0].category if items else None)
        form_choice.restore_used(membership, current_user.id, saved.for_whom, saved.sub_category, category)
        choices = form_choices_state(membership)
    except Exception:                      # 單據已經存好，這裡失敗不影響
        db.session.rollback()
        current_app.logger.exception("常用選項更新失敗")
        choices = None
    return jsonify({"success": True, "message": "已儲存", "detail_url": detail_url(saved),
                    "付款方式": saved.payment_method, "常用選項": choices})

def _ask_about(similar, membership, day):
    """ 可能重複時的說明：是哪一種單據、誰存的 """
    who = "你" if similar.user_id == current_user.id else membership.family.nicknames[similar.user_id]
    when = "同一天" if to_iso_date(similar.invoice_date) == day else "日期只差一天"
    return (f"{'家裡' if membership else '你'}已經有一張{when}、同金額的單據"
            f"（{DOCUMENT_KINDS[similar.document_kind].label}，{who}存的）。如果是另外一次花費，請按「照樣儲存」。")

@invoice_bp.route('/base', methods=['GET'])
def base_view():
    return render_template('base.html')

@invoice_bp.route('/upload', methods=['GET'])
@login_required
def upload_view():
    return render_template('upload.html', kinds=DOCUMENT_KINDS, item_categories=CATEGORY_LABELS,
                           today=stats_service.today().isoformat(), payers=payer_choices(get_active_membership()),
                           methods=METHODS, cards=payment_choices(), new_card=NEW_CARD)

@invoice_bp.route('/<int:invoice_id>', methods=['GET'])
@login_required
def invoice_detail(invoice_id):
    """ 已儲存單據的明細：記錄人本人或同一個家庭的成員才看得到 """
    invoice = invoice_service.get_by_id(invoice_id)
    if not invoice or invoice.is_deleted or not _can_view(invoice):
        abort(404)
    membership = get_active_membership()
    items = read_items(invoice)
    return render_template(
        'invoice_detail.html', invoice=invoice, items=items,
        detail=InvoiceService.describe(
            items, invoice.total_amount, invoice.sales_amount, invoice.total_item_count),
        whole_category=whole_category(invoice), method=method_label(invoice.method),
        nicknames=membership.family.nicknames if membership else {},
        can_edit=membership is not None and membership.can_edit_record(invoice),
        is_parent=membership is not None and membership.family_role == FamilyRole.PARENT,   # 刪除時問的話不同
        entry=stats_service.read_invoices([invoice])[0],
        facts=tracker_views.record_facts(invoice, membership),     # 油耗、度數（從交易內容讀的＋另外填的）
        back_url=back_url("user.user_invoices" if membership else "join.start"))

def _can_view(invoice):
    """ 自己存的一定看得到（離開家庭後也是）；家人存的要是這個家庭的紀錄 """
    if invoice.user_id == current_user.id:
        return True
    membership = get_active_membership()
    if membership is None:
        return False
    if invoice.family_id is not None:
        return invoice.family_id == membership.family_id
    return FamilyMember.query.filter_by(family_id=membership.family_id, user_id=invoice.user_id).first() is not None

@invoice_bp.route('/export.csv', methods=['GET'])
@login_required
def export_csv():
    """ 下載 CSV：看得到的單據整張表，條件和「全部單據」相同，沒有條件就是全部 """
    membership = get_active_membership()
    if membership and membership.family_role == FamilyRole.VIEWER:
        abort(403)
    criteria = InvoiceFilter.from_args(request.args)
    found, _ = filter_invoices(invoice_service.get_visible_invoices(current_user.id, membership), criteria)
    if not found:
        flash("沒有符合條件的單據，所以沒有下載檔案", "warning")
        return redirect(url_for("user.user_invoices", **criteria.to_args()) if membership else url_for("join.start"))
    period = f"{criteria.start or 'first'}_{criteria.end or stats_service.today()}" if criteria.start or criteria.end else f"all_{stats_service.today()}"
    return Response(
        to_csv(full_table([entry.invoice for entry, _ in found],
                          membership.family.nicknames if membership else {})),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=invoices_{period}.csv"},
    )

# ===== ↑↑↑↑↑ 前端路由 與 API 串接 ↑↑↑↑↑ =====
