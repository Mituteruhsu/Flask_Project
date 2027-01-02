# routes/tracker_bp.py
"""
車輛、水電瓦斯：頁面上的資料全部從主帳單據衍生（油錢、維修保養、水電、瓦斯），不用先建立任何東西。
打開頁面時把還沒分好的單據分到車或地點（services/trackers.sync_family），明細的數字從單據的編輯頁改。

- /vehicles、/vehicles/<id>?tab=fuel|service|pass|loan|cost：分頁，一次只畫一頁；加油（公升、里程、單價、車上電腦油耗、實際油耗、偏差）、每月油錢、保養、套票、車貸、總成本
- /vehicles/import：從試算表「車輛油錢」補車上電腦的油耗（先試算，確認才寫入）
- /utilities、/utilities/<id>：每個地點的電、水、瓦斯，每一期的度數、每度單價、和去年同一期比

權限：看得到家庭單據的人都能看；家長（含自己一個人的家庭的主人）才能新增、改名車子和地點、管理套票和車貸；
記一次洗車：唯讀家人以外都可以；車貸只給家長看。明細跟著單據（FamilyMember.can_edit_record）。
"""
import json
from datetime import date

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError

from core.database import db
from database.models.tracker import (Tracker, TrackerEntry, VehicleLoanInstallment,   # noqa: F401  create_all 要先載入
                                     VehiclePass, VehiclePassUse)
from database.services.CRUD.services import invoice_service
from services import fuel_import, stats_service, tracker_views, trackers
from services.invoice_fields import to_iso_date, to_number
from services.record_form import RecordError
from services.sheet_import import SheetError
from utils.decorators import family_member_required

tracker_bp = Blueprint("trackers", __name__)

MAX_CONTENT = 400 * 1024
MAX_UPLOAD = 2 * 1024 * 1024
MAX_INSTALLMENTS = 120


def _records():
    return invoice_service.get_family_invoices(g.membership.family_id)


def _tracker_or_404(tracker_id, template):
    tracker = trackers.get_for(g.membership, tracker_id, template)
    if tracker is None:
        abort(404)
    return tracker


def _require(allowed):
    if not allowed:
        abort(403)


def _vehicle_url(vehicle_id, tab=None):
    """ 存完回到同一年、同一個分頁（預設的油耗分頁不放進網址） """
    year = request.form.get("year", type=int)
    tab = tab if tab and tab != tracker_views.DEFAULT_TAB else None
    return url_for("trackers.vehicle", tracker_id=vehicle_id, year=year, tab=tab)


def _commit(success, failure="沒有存成功，請稍後再試一次"):
    try:
        db.session.commit()
        flash(success, "success")
        return True
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("車輛／水電瓦斯儲存失敗")
        flash(failure, "danger")
        return False


def _whole(value, label, low=1, high=999):
    number = to_number(str(value or "").strip())
    if number is None or not float(number).is_integer() or not low <= number <= high:
        raise RecordError(f"{label}請填 {low}–{high} 的整數")
    return int(number)


def _day(value, label, required=True):
    text = str(value or "").strip()
    if not text:
        if required:
            raise RecordError(f"請填{label}")
        return None
    day = to_iso_date(text)
    if day is None:
        raise RecordError(f"{label}看不懂，例如 2026-01-06")
    return day


def _money(value, label):
    number = to_number(str(value or "").strip())
    if number is None or not 0 < number <= 100_000_000:
        raise RecordError(f"{label}請填大於 0 的數字")
    return number


@tracker_bp.route("/trackers")
@login_required
def old_index():
    """ 第一版的「追蹤項目」改成車輛、水電瓦斯兩頁 """
    return redirect(url_for("trackers.vehicles"))


# ==================== 車輛 ====================
@tracker_bp.route("/vehicles", methods=["GET"])
@login_required
@family_member_required
def vehicles():
    membership = g.membership
    records = _records()
    trackers.sync_safely(membership.family_id, records)
    items = trackers.family_trackers(membership.family_id, trackers.VEHICLE)
    if len(items) == 1 and "list" not in request.args:
        return redirect(url_for("trackers.vehicle", tracker_id=items[0].id, year=request.args.get("year", type=int)))
    rows = tracker_views.grouped(membership.family_id, records, trackers.VEHICLE)
    return render_template("trackers/vehicles.html", membership=membership, can_manage=trackers.can_manage(membership),
                           items=[(item, tracker_views.vehicle_line(item, rows.get(item.id, []))) for item in items])


@tracker_bp.route("/vehicles", methods=["POST"])
@login_required
@family_member_required
def add_vehicle():
    _require(trackers.can_manage(g.membership))
    try:
        name = trackers.check_name(request.form.get("name"))
    except RecordError as error:
        flash(str(error), "warning")
        return redirect(url_for("trackers.vehicles", list=1))
    vehicle = trackers.add_tracker(g.membership.family_id, current_user.id, trackers.VEHICLE, name)
    if _commit(f"已新增「{name}」。記油錢、保養時可以選這台車。"):
        return redirect(url_for("trackers.vehicle", tracker_id=vehicle.id))
    return redirect(url_for("trackers.vehicles", list=1))


@tracker_bp.route("/vehicles/<int:tracker_id>", methods=["GET"])
@login_required
@family_member_required
def vehicle(tracker_id):
    membership = g.membership
    item = _tracker_or_404(tracker_id, trackers.VEHICLE)
    records = _records()
    trackers.sync_safely(membership.family_id, records)
    rows = tracker_views.grouped(membership.family_id, records, trackers.VEHICLE).get(item.id, [])
    summary = tracker_views.vehicle_summary(item, rows, membership, request.args.get("year", type=int))
    see_loan = summary.loan is not None
    return render_template(
        "trackers/vehicle.html", vehicle=item, summary=summary, membership=membership,
        tab=tracker_views.pick_tab(request.args.get("tab"), see_loan), tabs=tracker_views.vehicle_tabs(see_loan),
        next_due=tracker_views.short_due(summary.loan.next_unpaid.due_date) if see_loan and summary.loan.next_unpaid else None,
        overdue_days=tracker_views.overdue_days(summary.loan.next_unpaid.due_date) if see_loan and summary.loan.next_unpaid else 0,
        can_manage=trackers.can_manage(membership), can_record=trackers.can_record(membership),
        others=[other for other in trackers.family_trackers(membership.family_id, trackers.VEHICLE) if other.id != item.id],
        today=stats_service.today().isoformat())


def _rename(template, tracker_id, endpoint, example):
    _require(trackers.can_manage(g.membership))
    item = _tracker_or_404(tracker_id, template)
    try:
        item.name = trackers.check_name(request.form.get("name"), example)
        _commit("已改名")
    except RecordError as error:
        db.session.rollback()
        flash(str(error), "warning")
    if template == trackers.VEHICLE:                     # 在哪個分頁改名，就回到那個分頁
        return redirect(_vehicle_url(item.id, tracker_views.pick_tab(request.form.get("tab"), True)))
    return redirect(url_for(endpoint, tracker_id=item.id, year=request.form.get("year", type=int)))


@tracker_bp.route("/vehicles/<int:tracker_id>/rename", methods=["POST"])
@login_required
@family_member_required
def rename_vehicle(tracker_id):
    return _rename(trackers.VEHICLE, tracker_id, "trackers.vehicle", "我的車")


# ---------- 套票 ----------
def _pass_or_404(pass_id):
    item = db.session.get(VehiclePass, pass_id)
    if item is None or trackers.get_for(g.membership, item.tracker_id, trackers.VEHICLE) is None:
        abort(404)
    return item


@tracker_bp.route("/vehicles/<int:tracker_id>/passes", methods=["POST"])
@login_required
@family_member_required
def add_pass(tracker_id):
    _require(trackers.can_manage(g.membership))
    item = _tracker_or_404(tracker_id, trackers.VEHICLE)
    try:
        name = trackers.check_name(request.form.get("name"), "洗車")
        total = _whole(request.form.get("total"), "總次數")
        bought_on = _day(request.form.get("bought_on"), "買的日期", required=False)
        record_id = request.form.get("record_id", type=int)
        record = invoice_service.get_by_id(record_id) if record_id else None
        if record_id and (record is None or record.is_deleted or trackers.record_kind(record) != trackers.MAINT
                          or record not in _records()):
            raise RecordError("找不到買套票的那張單據，請重新整理頁面")
    except RecordError as error:
        flash(str(error), "warning")
        return redirect(_vehicle_url(item.id, "pass"))
    db.session.add(VehiclePass(tracker_id=item.id, name=name, total=total, created_by=current_user.id,
                               bought_on=bought_on or (to_iso_date(record.invoice_date) if record else None),
                               bought_record_id=record.id if record else None))
    _commit(f"已新增套票「{name}」，共 {total} 次")
    return redirect(_vehicle_url(item.id, "pass"))


@tracker_bp.route("/passes/<int:pass_id>/use", methods=["POST"])
@login_required
@family_member_required
def use_pass(pass_id):
    _require(trackers.can_record(g.membership))
    item = _pass_or_404(pass_id)
    used = trackers.pass_used(item)
    if used >= item.total:
        flash(f"「{item.name}」已經用完了。剩下的次數不對的話，家長可以按「改次數」", "warning")
        return redirect(_vehicle_url(item.tracker_id, "pass"))
    try:
        day = _day(request.form.get("used_on"), "日期", required=False) or stats_service.today().isoformat()
    except RecordError as error:
        flash(str(error), "warning")
        return redirect(_vehicle_url(item.tracker_id, "pass"))
    db.session.add(VehiclePassUse(pass_id=item.id, used_on=day, count=1, created_by=current_user.id))
    _commit(f"「{item.name}」用了一次，剩 {item.total - used - 1} 次")
    return redirect(_vehicle_url(item.tracker_id, "pass"))


@tracker_bp.route("/passes/<int:pass_id>/adjust", methods=["POST"])
@login_required
@family_member_required
def adjust_pass(pass_id):
    """ 改剩下的次數：記一筆調整（看得到怎麼改的），不刪使用紀錄 """
    _require(trackers.can_manage(g.membership))
    item = _pass_or_404(pass_id)
    try:
        remaining = _whole(request.form.get("remaining"), "剩下的次數", 0, item.total)
    except RecordError as error:
        flash(str(error), "warning")
        return redirect(_vehicle_url(item.tracker_id, "pass"))
    change = trackers.pass_remaining(item) - remaining
    if change == 0:
        flash("次數沒有變", "info")
        return redirect(_vehicle_url(item.tracker_id, "pass"))
    note = " ".join(str(request.form.get("note") or "").split())[:80] or None
    db.session.add(VehiclePassUse(pass_id=item.id, used_on=stats_service.today().isoformat(), count=change,
                                  is_adjustment=True, note=note, created_by=current_user.id))
    _commit(f"「{item.name}」改成剩 {remaining} 次")
    return redirect(_vehicle_url(item.tracker_id, "pass"))


# ---------- 車貸 ----------
def _installment_or_404(installment_id):
    item = db.session.get(VehicleLoanInstallment, installment_id)
    if item is None or trackers.get_for(g.membership, item.tracker_id, trackers.VEHICLE) is None:
        abort(404)
    return item


def _next_number(vehicle_id):
    latest = db.session.scalar(db.select(db.func.max(VehicleLoanInstallment.number)).where(
        VehicleLoanInstallment.tracker_id == vehicle_id))
    return (latest or 0) + 1


def _add_months(day, months):
    month_index = day.month - 1 + months
    year, month = day.year + month_index // 12, month_index % 12 + 1
    for last in (31, 30, 29, 28):
        try:
            return date(year, month, min(day.day, last))
        except ValueError:
            continue


@tracker_bp.route("/vehicles/<int:tracker_id>/loan", methods=["POST"])
@login_required
@family_member_required
def add_installments(tracker_id):
    """ 新增車貸：一期，或一次產生好幾期（每個月同一天） """
    _require(trackers.can_see_loan(g.membership))
    item = _tracker_or_404(tracker_id, trackers.VEHICLE)
    try:
        first = _day(request.form.get("due_date"), "應繳日")
        amount = _money(request.form.get("amount"), "每期金額")
        count = _whole(request.form.get("count") or 1, "期數", 1, MAX_INSTALLMENTS)
        start = request.form.get("number")
        number = _whole(start, "從第幾期", 0, 999) if start not in (None, "") else _next_number(item.id)
        note = " ".join(str(request.form.get("note") or "").split())[:80] or None
    except RecordError as error:
        flash(str(error), "warning")
        return redirect(_vehicle_url(item.id, "loan"))
    first_day = date.fromisoformat(first)
    for offset in range(count):
        db.session.add(VehicleLoanInstallment(
            tracker_id=item.id, number=number + offset, due_date=_add_months(first_day, offset).isoformat(),
            amount=amount, note=note, created_by=current_user.id))
    _commit(f"已新增 {count} 期車貸（不算進花費總覽）")
    return redirect(_vehicle_url(item.id, "loan"))


@tracker_bp.route("/loan/<int:installment_id>/paid", methods=["POST"])
@login_required
@family_member_required
def mark_paid(installment_id):
    _require(trackers.can_see_loan(g.membership))
    item = _installment_or_404(installment_id)
    if request.form.get("paid") == "0":
        item.paid_on = None
        message = f"第 {item.number} 期改成還沒繳"
    else:
        try:
            today = stats_service.today().isoformat()
            item.paid_on = _day(request.form.get("paid_on"), "繳費日", required=False) or today
            if item.paid_on > today:
                raise RecordError("繳費日還沒到，請填已經繳的那一天")
        except RecordError as error:
            db.session.rollback()
            flash(str(error), "warning")
            return redirect(_vehicle_url(item.tracker_id, "loan"))
        message = f"第 {item.number} 期已繳"
    _commit(message)
    return redirect(_vehicle_url(item.tracker_id, "loan"))


@tracker_bp.route("/loan/<int:installment_id>/delete", methods=["POST"])
@login_required
@family_member_required
def delete_installment(installment_id):
    _require(trackers.can_see_loan(g.membership))
    item = _installment_or_404(installment_id)
    vehicle_id, number = item.tracker_id, item.number
    db.session.delete(item)
    _commit(f"已刪除第 {number} 期")
    return redirect(_vehicle_url(vehicle_id, "loan"))


# ---------- 從試算表補車上電腦的油耗 ----------
def _import_allowed():
    _require(trackers.can_record(g.membership))


@tracker_bp.route("/vehicles/import", methods=["GET"])
@login_required
@family_member_required
def import_upload():
    _import_allowed()
    return render_template("trackers/import.html", step="upload", membership=g.membership)


@tracker_bp.route("/vehicles/import", methods=["POST"])
@login_required
@family_member_required
def import_preview_or_save():
    """ 第一次是試算（不寫入）；按「確認」才寫，只寫對得上、數字不一樣的 """
    _import_allowed()
    membership = g.membership
    try:
        content = _content()
        rows, problems = fuel_import.read_fuel_sheet(content)
    except SheetError as error:
        flash(str(error), "warning")
        return redirect(url_for("trackers.import_upload"))
    records = _records()
    fuel = [record for record in records if trackers.record_kind(record) == trackers.FUEL]
    plan = fuel_import.plan(rows, records, trackers._entries_of(fuel), membership.can_edit_record, problems)
    if request.form.get("step") != "confirm":
        return render_template("trackers/import.html", step="preview", membership=membership, plan=plan,
                               rows=rows, content=content)
    try:
        trackers.sync_family(membership.family_id, records)
        for match in plan.new:
            entry = trackers.entry_of(match.record)
            entry.values = json.dumps(fuel_import.new_values(match, entry), ensure_ascii=False)
            if entry.source != trackers.USER:
                entry.source = trackers.SHEET
        db.session.commit()
    except (SQLAlchemyError, RecordError):
        db.session.rollback()
        current_app.logger.exception("車上電腦油耗匯入失敗")
        flash("沒有匯入成功，資料都沒有寫入，請稍後再試一次", "danger")
        return redirect(url_for("trackers.import_upload"))
    return render_template("trackers/import.html", step="done", membership=membership, plan=plan,
                           count=len(plan.new))


def _content():
    if "content" in request.form:
        content = request.form["content"]
    else:
        file = request.files.get("file")
        if not file or not file.filename:
            raise SheetError("請選擇試算表下載的 CSV 或 Excel 檔")
        data = file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            raise SheetError(f"檔案太大，請只下載「{fuel_import.SHEET_NAME}」這個分頁")
        content = fuel_import.to_csv_text(data)
    if len(content.encode()) > MAX_CONTENT:
        raise SheetError("資料太多了，請分成幾個檔案匯入")
    return content


# ==================== 水電瓦斯 ====================
@tracker_bp.route("/utilities", methods=["GET"])
@login_required
@family_member_required
def utilities():
    membership = g.membership
    records = _records()
    trackers.sync_safely(membership.family_id, records)
    rows = tracker_views.grouped(membership.family_id, records, trackers.PLACE)
    places = trackers.family_trackers(membership.family_id, trackers.PLACE)
    can_manage = trackers.can_manage(membership)
    return render_template("trackers/utilities.html", membership=membership, can_manage=can_manage,
                           places=[tracker_views.place_summary(place, rows.get(place.id, []), membership)
                                   for place in places],
                           empty_places={place.id for place in places if can_manage and not trackers.place_in_use(place)})


@tracker_bp.route("/utilities", methods=["POST"])
@login_required
@family_member_required
def add_place():
    _require(trackers.can_manage(g.membership))
    try:
        name = trackers.check_name(request.form.get("name"), "老家")
    except RecordError as error:
        flash(str(error), "warning")
        return redirect(url_for("trackers.utilities"))
    place = trackers.add_tracker(g.membership.family_id, current_user.id, trackers.PLACE, name)
    _commit(f"已新增「{name}」。記水電瓦斯帳單時可以選這個地點。")
    return redirect(url_for("trackers.place", tracker_id=place.id))


@tracker_bp.route("/utilities/<int:tracker_id>", methods=["GET"])
@login_required
@family_member_required
def place(tracker_id):
    membership = g.membership
    item = _tracker_or_404(tracker_id, trackers.PLACE)
    records = _records()
    trackers.sync_safely(membership.family_id, records)
    rows = tracker_views.grouped(membership.family_id, records, trackers.PLACE).get(item.id, [])
    return render_template("trackers/place.html", place=item, membership=membership,
                           summary=tracker_views.place_summary(item, rows, membership, request.args.get("year", type=int)),
                           can_manage=trackers.can_manage(membership), unit_note=trackers.UNIT_NOTE,
                           can_delete=trackers.can_manage(membership) and not trackers.place_in_use(item))


@tracker_bp.route("/utilities/<int:tracker_id>/rename", methods=["POST"])
@login_required
@family_member_required
def rename_place(tracker_id):
    return _rename(trackers.PLACE, tracker_id, "trackers.place", "老家")


@tracker_bp.route("/utilities/<int:tracker_id>/delete", methods=["POST"])
@login_required
@family_member_required
def delete_place(tracker_id):
    """ 刪除沒有帳單的地點（店名打錯字多出來的）；有帳單的不能刪 """
    _require(trackers.can_manage(g.membership))
    item = _tracker_or_404(tracker_id, trackers.PLACE)
    name = item.name
    try:
        trackers.delete_empty_place(item)
    except RecordError as error:
        flash(str(error), "warning")
        return redirect(url_for("trackers.place", tracker_id=tracker_id))
    _commit(f"已刪除地點「{name}」。")
    return redirect(url_for("trackers.utilities"))


# ==================== 給其他頁面用 ====================
@tracker_bp.app_template_global()
def record_form_details():
    """ 單據表單的車、地點（沒有傳 detail_state 時用）；唯讀家人、沒登入時是 None """
    if not current_user.is_authenticated:
        return None
    from utils.decorators import get_active_membership
    return trackers.form_state(get_active_membership())


@tracker_bp.app_template_global()
def detail_fields():
    """ 單據表單畫明細欄位用 """
    return trackers.FIELDS


@tracker_bp.app_template_global()
def loan_reminders(membership):
    """ 花費總覽的車貸提醒（只給家長） """
    try:
        return tracker_views.loan_reminders(membership)
    except SQLAlchemyError:
        db.session.rollback()
        return []


@tracker_bp.app_template_filter("num")
def num(value, digits=1):
    """ 12.345 → 12.3；整數不帶小數點；None → — """
    if value is None:
        return "—"
    text = f"{value:,.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


@tracker_bp.app_template_filter("signed")
def signed(value):
    """ 偏差 %：+12.5% / −3%；None → — """
    if value is None:
        return "—"
    text = num(abs(value))
    return f"+{text}%" if value > 0 else (f"−{text}%" if value < 0 else "0%")


@tracker_bp.app_template_filter("gap_word")
def gap_word(value):
    """ 偏差的白話：電腦比實際高 →「車上電腦偏高」，低 →「車上電腦偏低」，0 →「和實際一樣」，沒有 → "" """
    if value is None:
        return ""
    if value == 0:
        return "和實際一樣"
    return "車上電腦偏高" if value > 0 else "車上電腦偏低"
