# routes/tracker_bp.py
"""
追蹤項目（特殊記帳）：列表、建立、改名、收起來、每個項目的明細頁，以及從試算表「車輛油錢」補里程。
範本與算法在 services/trackers.py；每一次的紀錄從單據表單記（「記到：我的車」）。

權限：追蹤項目屬於家庭，看得到家庭單據的人都能看；家長（含自己一個人的家庭的主人）才能建立、改名、收起來；
紀錄跟著連到的單據，小孩只能改自己的；唯讀家人只能看。
"""
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from core.database import db
from database.models.family.family_member import FamilyRole
from database.models.tracker import Tracker, TrackerEntry      # 載入後 create_all 才會建立這兩張表
from database.services.CRUD.services import invoice_service
from services import fuel_import, stats_service, trackers
from services.record_form import RecordError
from services.sheet_import import SheetError
from utils.decorators import family_member_required

tracker_bp = Blueprint("trackers", __name__, url_prefix="/trackers")

MAX_CONTENT = 400 * 1024
MAX_UPLOAD = 2 * 1024 * 1024
NEW_TRACKER = "new"


def _tracker_or_404(tracker_id):
    tracker = trackers.get_for(g.membership, tracker_id)
    if tracker is None:
        abort(404)
    return tracker


def _require_manager():
    if not trackers.can_manage(g.membership):
        abort(403)


@tracker_bp.route("", methods=["GET"])
@login_required
@family_member_required
def index():
    """ 追蹤項目列表；家長可以從範本建立新的 """
    items = trackers.family_trackers(g.membership.family_id)
    return render_template(
        "trackers/list.html", membership=g.membership, templates=trackers.TEMPLATES,
        kinds=trackers.UTILITY_KINDS, can_manage=trackers.can_manage(g.membership),
        active=[(tracker, trackers.short_summary(tracker)) for tracker in items if not tracker.is_archived],
        archived=[tracker for tracker in items if tracker.is_archived])


@tracker_bp.route("", methods=["POST"])
@login_required
@family_member_required
def create():
    _require_manager()
    try:
        tracker = trackers.create(g.membership, request.form.get("template"), request.form.get("name"),
                                  request.form.get("kind"))
        db.session.commit()
    except RecordError as error:
        db.session.rollback()
        flash(str(error), "warning")
        return redirect(url_for("trackers.index"))
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("追蹤項目建立失敗")
        flash("沒有建立成功，請稍後再試一次", "danger")
        return redirect(url_for("trackers.index"))
    flash(f"已建立「{tracker.name}」。之後記{trackers.template_of(tracker).label}的單據時，表單會問要不要記到這裡。", "success")
    return redirect(url_for("trackers.detail", tracker_id=tracker.id))


@tracker_bp.route("/<int:tracker_id>/rename", methods=["POST"])
@login_required
@family_member_required
def rename(tracker_id):
    _require_manager()
    tracker = _tracker_or_404(tracker_id)
    try:
        tracker.name = trackers.check_name(request.form.get("name"))
        db.session.commit()
        flash("已改名", "success")
    except RecordError as error:
        db.session.rollback()
        flash(str(error), "warning")
    return redirect(url_for("trackers.detail", tracker_id=tracker.id))


@tracker_bp.route("/<int:tracker_id>/archive", methods=["POST"])
@login_required
@family_member_required
def archive(tracker_id):
    """ 收起來（不再出現在表單）或拿回來；紀錄都留著 """
    _require_manager()
    tracker = _tracker_or_404(tracker_id)
    tracker.is_archived = request.form.get("archived") == "1"
    db.session.commit()
    flash(f"「{tracker.name}」" + ("已收起來，表單不會再問，紀錄都還在" if tracker.is_archived else "已拿回來"), "success")
    return redirect(url_for("trackers.detail", tracker_id=tracker.id))


@tracker_bp.route("/<int:tracker_id>", methods=["GET"])
@login_required
@family_member_required
def detail(tracker_id):
    membership = g.membership
    tracker = _tracker_or_404(tracker_id)
    common = dict(tracker=tracker, membership=membership, template=trackers.template_of(tracker),
                  can_manage=trackers.can_manage(membership), can_record=membership.family_role != FamilyRole.VIEWER)
    records = invoice_service.get_family_invoices(membership.family_id)
    common["unrecorded"] = trackers.unrecorded_records(tracker, records)
    if tracker.template == trackers.FUEL:
        return render_template("trackers/fuel.html", summary=trackers.fuel_summary(tracker, membership), **common)
    year = request.args.get("year", type=int)
    return render_template("trackers/utility.html", summary=trackers.utility_summary(tracker, membership, year),
                           unit_note=trackers.UNIT_NOTE, **common)


# ==================== 從試算表補里程 ====================
def _import_allowed():
    if g.membership.family_role == FamilyRole.VIEWER:
        abort(403)                              # 唯讀家人不能新增紀錄


def _fuel_trackers():
    return [tracker for tracker in trackers.family_trackers(g.membership.family_id, include_archived=False)
            if tracker.template == trackers.FUEL]


@tracker_bp.route("/import", methods=["GET"])
@login_required
@family_member_required
def import_upload():
    _import_allowed()
    return render_template("trackers/import.html", step="upload", membership=g.membership,
                           fuel_trackers=_fuel_trackers(), can_manage=trackers.can_manage(g.membership),
                           chosen=request.args.get("tracker", type=int))


@tracker_bp.route("/import", methods=["POST"])
@login_required
@family_member_required
def import_preview_or_save():
    """ 第一次是試算（不寫入）；按「確認」才新增紀錄，只新增對得上、還沒記過的 """
    _import_allowed()
    membership = g.membership
    try:
        content = _content()
        rows, problems = fuel_import.read_fuel_sheet(content)
    except SheetError as error:
        flash(str(error), "warning")
        return redirect(url_for("trackers.import_upload"))
    fuel_trackers = _fuel_trackers()
    choice = request.form.get("tracker") or (str(fuel_trackers[0].id) if fuel_trackers else NEW_TRACKER)
    if choice == NEW_TRACKER and not trackers.can_manage(membership):
        flash("家裡還沒有「車輛加油」的追蹤項目，請家長先建立", "warning")
        return redirect(url_for("trackers.import_upload"))
    tracker = None if choice == NEW_TRACKER else next(
        (item for item in fuel_trackers if str(item.id) == choice), None)
    if choice != NEW_TRACKER and tracker is None:
        flash("請重新選要記到哪一個追蹤項目", "warning")
        return redirect(url_for("trackers.import_upload"))

    records = invoice_service.get_family_invoices(membership.family_id)
    plan = fuel_import.plan(rows, records, _recorded(records), membership.can_edit_record, problems)
    if request.form.get("step") != "confirm":
        return render_template("trackers/import.html", step="preview", membership=membership, plan=plan,
                               rows=rows, content=content, fuel_trackers=fuel_trackers, tracker=tracker,
                               choice=choice, new_name=trackers.TEMPLATES[trackers.FUEL].example)

    try:
        if tracker is None:
            tracker = trackers.create(membership, trackers.FUEL, trackers.TEMPLATES[trackers.FUEL].example)
        for match in plan.new:
            trackers.save_entry(match.record, (tracker, fuel_import.entry_values(match.row)), current_user.id)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()                  # 多半是按了兩次「確認」，第一次已經寫入
        flash("這份試算表剛剛已經匯入過了，沒有再匯一次", "info")
        return redirect(url_for("trackers.index"))
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("油錢匯入失敗")
        flash("沒有匯入成功，資料都沒有寫入，請稍後再試一次", "danger")
        return redirect(url_for("trackers.import_upload"))
    return render_template("trackers/import.html", step="done", membership=membership, plan=plan,
                           tracker=tracker, count=len(plan.new))


def _recorded(records):
    """已經記到追蹤項目的單據 id（拿掉的不算）"""
    ids = [record.id for record in records]
    found = set()
    for start in range(0, len(ids), 500):
        found |= set(db.session.scalars(db.select(TrackerEntry.invoice_record_id).where(
            TrackerEntry.invoice_record_id.in_(ids[start:start + 500]), TrackerEntry.is_deleted.is_(False))))
    return found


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


@tracker_bp.app_template_global()
def record_form_trackers():
    """ 單據表單的追蹤項目（沒有傳 tracker_state 時用）：自己家庭沒收起來的 """
    if not current_user.is_authenticated:
        return trackers.form_state(None)
    from utils.decorators import get_active_membership
    return trackers.form_state(get_active_membership())


@tracker_bp.app_template_filter("num")
def num(value, digits=1):
    """ 12.345 → 12.3；整數不帶小數點；None → — """
    if value is None:
        return "—"
    text = f"{value:,.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


@tracker_bp.app_template_global()
def tracker_templates():
    """ 單據表單畫追蹤項目欄位用的範本 """
    return trackers.TEMPLATES
