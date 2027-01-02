# routes/import_bp.py
"""
從 Google 試算表匯入單據（一次搬家用）。對照規則在 services/sheet_import.py。

1. 上傳試算表「家庭記帳」分頁下載的 CSV 或 Excel → 只試算，列出可以匯入的筆數、每月合計和要決定的列，不寫入。
2. 使用者對退款、日期奇怪和內容重複的列做決定，按「確認匯入」→ 用同一份內容重新對照一次，
   全部一起寫入（一筆失敗就全部不寫）。

每一列有匯入編號 (source_ref)，資料庫不允許重複，所以同一份試算表匯入兩次、按兩次確認、
或匯入的單據已經丟進垃圾桶或改過內容，都不會再匯一次。真實帳目只在執行時上傳，不放進 repo。
"""
from collections import Counter

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from core.database import db
from database.models.family.family_member import FamilyRole
from database.models.invoice import InvoiceRecord
from database.services.CRUD.services import invoice_service, payment_card_service
from services import sheet_import, stats_service
from services.export_service import CATEGORY_LABELS
from services.sheet_import import ENTRY_YEAR, IMPORT, SKIP, SheetError
from utils.decorators import get_active_membership

import_bp = Blueprint("sheet_import", __name__, url_prefix="/account/import")

# 確認時整份內容會放在表單裡送回來；Flask 表單欄位預設上限 500KB，留一些空間
MAX_CONTENT = 400 * 1024
MAX_UPLOAD = 2 * 1024 * 1024                  # Excel 檔比較大，轉成 CSV 後再檢查 MAX_CONTENT
DECISIONS = {IMPORT, SKIP, ENTRY_YEAR}


def _membership_or_refuse():
    membership = get_active_membership()
    if membership and membership.family_role == FamilyRole.VIEWER:
        abort(403)                          # 唯讀家人不能新增單據
    return membership


def _scope(membership):
    return f"family:{membership.family_id}" if membership else f"user:{current_user.id}"


@import_bp.route("", methods=["GET"])
@login_required
def upload():
    membership = _membership_or_refuse()
    return render_template("sheet_import.html", step="upload", membership=membership)


@import_bp.route("", methods=["POST"])
@login_required
def preview_or_save():
    membership = _membership_or_refuse()
    try:
        content = _content()
        rows = sheet_import.read_sheet(content)
    except SheetError as error:
        flash(str(error), "warning")
        return redirect(url_for("sheet_import.upload"))

    plan = sheet_import.plan(rows, stats_service.today(), _decisions(request.form))
    refs = sheet_import.source_refs(rows)
    ready, already = _not_saved_yet(plan.ready, refs, membership)

    if request.form.get("step") != "confirm":
        return render_template(
            "sheet_import.html", step="preview", membership=membership, plan=plan, ready=ready,
            already=already, content=content, rows=rows,
            months=sheet_import.totals_by_month(record for _, record in ready),
            sheet_months=sheet_import.sheet_totals_by_month(rows),
            categories=_category_totals(ready), new_cards=_new_cards(plan.cards, membership))

    try:
        cards = {card: payment_card_service.find_or_add(current_user.id, membership, *card).label
                 for card in plan.cards}
        for row, record in ready:
            fields = {key: value for key, value in record.items() if key != "card"}
            if record["card"]:
                fields["payment_method"] = cards[record["card"]]
            if "created_at" in fields:                 # 試算表是台灣時間，資料庫存主機當地時間
                fields["created_at"] = _host_time(fields["created_at"])
            db.session.add(InvoiceRecord(
                **fields, source_ref=sheet_import.scoped_ref(refs[row.row], _scope(membership)),
                user_id=current_user.id, family_id=membership.family_id if membership else None))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()                          # 多半是按了兩次「確認匯入」，第一次已經寫入
        flash("這份試算表剛剛已經匯入過了，沒有再匯一次", "info")
        return redirect(url_for("user.user_index"))
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("試算表匯入失敗")
        flash("沒有匯入成功，資料都沒有寫入，請稍後再試一次", "danger")
        return redirect(url_for("sheet_import.upload"))
    months = sheet_import.totals_by_month(record for _, record in ready)
    return render_template("sheet_import.html", step="done", membership=membership, count=len(ready),
                           already=already, months=months,
                           skipped=len(plan.skipped) + len(plan.problems))


def _content():
    """這次要對照的 CSV 文字：預覽後按按鈕時是表單送回來的，第一次是上傳的檔案"""
    if "content" in request.form:
        content = request.form["content"]
    else:
        file = request.files.get("file")
        if not file or not file.filename:
            raise SheetError("請選擇試算表下載的 CSV 或 Excel 檔")
        data = file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            raise SheetError("檔案太大，請只下載「家庭記帳」這個分頁")
        content = sheet_import.to_csv_text(data)
    if len(content.encode()) > MAX_CONTENT:
        raise SheetError("資料太多了，一次最多大約 2,000 筆，請分成幾個檔案匯入")
    return content


def _host_time(moment):
    """台灣時間 → 主機當地時間（不帶時區），和 default=datetime.now 存的一樣"""
    return moment.replace(tzinfo=stats_service.TAIWAN).astimezone().replace(tzinfo=None)


def _decisions(form):
    """{列號: 決定}；表單送來的，只接受認得的值"""
    result = {}
    for key, value in form.items():
        if key.startswith("row-") and key[4:].isdigit() and value in DECISIONS:
            result[int(key[4:])] = value
    return result


def _not_saved_yet(ready, refs, membership):
    """排除網站上已經有的：以前匯入過同一列（含垃圾桶），或家裡存過同一張發票。回傳 (要寫入的, [(SheetRow, 原因)])"""
    scope = _scope(membership)
    wanted = {sheet_import.scoped_ref(refs[row.row], scope): row.row for row, _ in ready}
    # 以前還沒有家庭時用這個帳號匯入過的也算（每個人有自己的家庭以前，匯入編號是記在帳號上）
    wanted |= {sheet_import.scoped_ref(refs[row.row], f"user:{current_user.id}"): row.row for row, _ in ready}
    keys = list(wanted)
    found = set()
    for start in range(0, len(keys), 500):
        found |= set(db.session.scalars(
            db.select(InvoiceRecord.source_ref).where(InvoiceRecord.source_ref.in_(keys[start:start + 500]))))
    imported = {wanted[key] for key in found}
    todo, already = [], []
    for row, record in ready:
        if row.row in imported:
            already.append((row, "以前匯入過"))
        elif invoice_service.find_duplicate(current_user.id, record["document_kind"], record["invoice_num"],
                                            record["invoice_date"]):
            already.append((row, "家裡已經存過這張發票"))
        else:
            todo.append((row, record))
    return todo, already


def _category_totals(ready):
    totals = Counter()
    for _, record in ready:
        totals[CATEGORY_LABELS[sheet_import.record_category(record)]] += float(record["total_amount"])
    return [(label, int(amount) if amount == int(amount) else amount) for label, amount in totals.most_common()]


def _new_cards(cards, membership):
    """還沒有在網站上的信用卡（匯入時會自動加入）；沒有名稱的卡會用家裡同末四碼的那張"""
    visible = payment_card_service.visible(current_user.id, membership)
    return [sheet_import.card_label(last4, name) for last4, name in cards
            if not any(card.last4 == last4 and (not name or card.name == name) for card in visible)]
