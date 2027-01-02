# routes/admin_bp.py
from flask import Blueprint, abort, request, render_template, redirect, url_for, flash
from flask_login import current_user
from utils.decorators import admin_required
from werkzeug.security import generate_password_hash

from database.models.user import User
from database.models.RBAC.role import Role
from database.models.family.family import Family
from database.models.subscription.plan import Plan
from database.services.CRUD.services import user_service, family_service, family_member_service, invoice_service
from core.database import db
from core.login import renew_login
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from services import admin_tables

from forms.user_forms import UserForm
from forms.family_forms import FamilyForm, CreateFamilyForm

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

# 資料庫檢視器不顯示的機密欄位（完整清單在 services/admin_tables.py）
SECRET_COLUMNS = admin_tables.SECRET_COLUMNS


def account_is_available(form, user_id=None):
    """ 檢查帳號與 Email 沒有被其他使用者用掉，重複時把訊息寫到欄位上 """
    available = True
    for field, label in ((form.username, "帳號"), (form.email, "Email")):
        others = user_service.filter_by(**{field.name: field.data})
        if any(other.id != user_id for other in others):
            field.errors = [f"這個{label}已經有人使用"]
            available = False
    return available

# ==========================================================
#  管理者 Dashboard（平台層：全部使用者 / 家庭 / 方案）
# ==========================================================
# ---------- DB 全表檢視（首頁）：分頁、搜尋、排序，登記過的表可以新增／編輯／刪除 ----------
@admin_bp.context_processor
def _db_tables():
    """ 側欄的表清單（分組、中文名） """
    return {"db_tables": admin_tables.table_list(), "db_groups": admin_tables.GROUPS}


def _page_number(value):
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


@admin_bp.route("/")
@admin_required
def admin_index():
    tables = admin_tables.table_list()
    selected_table = request.args.get("table") or (tables[0]["name"] if tables else None)
    listing = None
    error = None
    if selected_table:
        if selected_table not in {table["name"] for table in tables}:
            abort(404)
        try:
            listing = admin_tables.list_rows(
                selected_table, page=_page_number(request.args.get("page")), q=request.args.get("q", ""),
                sort=request.args.get("sort"), direction=request.args.get("dir", "desc"),
                status=request.args.get("status", "all"))
        except SQLAlchemyError:
            db.session.rollback()
            error = "讀取這張表時資料庫發生錯誤，請重新整理再試一次"
    return render_template(
        "dashboard/admin/index.html", selected_table=selected_table, listing=listing, error=error,
        time_note=admin_tables.server_time_note(), policy=admin_tables.policy_for(selected_table) if selected_table else None)


def _allowed(table, action):
    try:
        return admin_tables.require(table, action)
    except admin_tables.TableNotFound:
        abort(404)
    except admin_tables.NotAllowed:
        abort(403)


def _row_or_404(table, pk):
    obj = admin_tables.get_row(table, pk)
    if obj is None:
        abort(404)
    return obj


def _back(table):
    return redirect(url_for("admin.admin_index", table=table, status="trash"))


def _commit_or_message(change=None):
    """ 做 change（可以不給）再 commit；違反資料庫限制時整批還原（含稽核紀錄），回傳 (結果, 給人看的訊息) """
    try:
        result = change() if change else None
        db.session.commit()
        return result, None
    except IntegrityError:
        db.session.rollback()
        return None, admin_tables.INTEGRITY_MESSAGE


@admin_bp.route("/db/<table>/new", methods=["GET", "POST"])
@admin_required
def admin_db_create(table):
    policy = _allowed(table, "create")
    fields = admin_tables.form_fields(table, "create")
    if request.method == "POST":
        values, errors = admin_tables.parse_form(table, "create", request.form)
        if not errors:
            obj, message = _commit_or_message(lambda: admin_tables.create_row(table, values))
            if not message:
                flash(f"已新增 {policy.label} #{obj.id}", "success")
                return redirect(url_for("admin.admin_index", table=table))
            flash(message, "danger")
        fields = admin_tables.form_fields(table, "create", data=request.form, errors=errors)
    return render_template("dashboard/admin/db_form.html", table=table, policy=policy, fields=fields, mode="create")


@admin_bp.route("/db/<table>/<int:pk>/edit", methods=["GET", "POST"])
@admin_required
def admin_db_edit(table, pk):
    policy = _allowed(table, "edit")
    obj = _row_or_404(table, pk)
    fields = admin_tables.form_fields(table, "edit", obj=obj)
    if request.method == "POST":
        values, errors = admin_tables.parse_form(table, "edit", request.form, obj=obj)
        if not errors:
            changes, message = _commit_or_message(lambda: admin_tables.update_row(table, obj, values))
            if not message:
                flash(f"已更新 {policy.label} #{pk}：" + "、".join(admin_tables.column_label(key) for key in changes)
                      if changes else "沒有修改任何欄位", "success")
                return redirect(url_for("admin.admin_index", table=table))
            flash(message, "danger")
            obj = _row_or_404(table, pk)
        fields = admin_tables.form_fields(table, "edit", obj=obj, data=request.form, errors=errors)
    return render_template("dashboard/admin/db_form.html", table=table, policy=policy, fields=fields, mode="edit", pk=pk)


def _typed_confirmation(pk):
    return (request.form.get("confirm_id") or "").strip() == str(pk)


@admin_bp.route("/db/<table>/<int:pk>/delete", methods=["GET", "POST"])
@admin_required
def admin_db_delete(table, pk):
    policy = _allowed(table, "delete")
    obj = _row_or_404(table, pk)
    problem = admin_tables.delete_problem(table, obj)
    if request.method == "POST" and not problem:
        if not _typed_confirmation(pk):
            flash(f"請輸入 ID「{pk}」確認刪除", "warning")
        else:
            done, message = _commit_or_message(lambda: admin_tables.delete_row(table, obj))
            flash(message or f"{policy.label} #{pk} {done}", "danger" if message else "success")
            return redirect(url_for("admin.admin_index", table=table))
    return render_template("dashboard/admin/db_confirm.html", table=table, policy=policy, pk=pk, action="delete",
                           problem=problem, impact=admin_tables.delete_impact(table, obj))


@admin_bp.route("/db/<table>/<int:pk>/restore", methods=["POST"])
@admin_required
def admin_db_restore(table, pk):
    policy = _allowed(table, "restore")
    obj = _row_or_404(table, pk)
    if not obj.is_deleted:
        flash(f"{policy.label} #{pk} 不在垃圾桶裡", "warning")
        return _back(table)
    admin_tables.restore_row(table, obj)
    db.session.commit()
    flash(f"已還原 {policy.label} #{pk}", "success")
    return _back(table)


@admin_bp.route("/db/<table>/<int:pk>/purge", methods=["GET", "POST"])
@admin_required
def admin_db_purge(table, pk):
    policy = _allowed(table, "purge")
    obj = _row_or_404(table, pk)
    problem = None if obj.is_deleted else "只有垃圾桶裡的資料可以永久刪除，請先移到垃圾桶"
    if request.method == "POST" and not problem:
        if not _typed_confirmation(pk):
            flash(f"請輸入 ID「{pk}」確認永久刪除", "warning")
        else:
            _, message = _commit_or_message(lambda: admin_tables.purge_row(table, obj))
            flash(message or f"已永久刪除 {policy.label} #{pk}", "danger" if message else "success")
            return redirect(url_for("admin.admin_index", table=table, status="trash"))
    return render_template("dashboard/admin/db_confirm.html", table=table, policy=policy, pk=pk, action="purge",
                           problem=problem, impact="這筆資料會從資料庫永久刪除，無法還原（操作紀錄會保留舊值）。")

# ---------- User：管理使用者 ----------
@admin_bp.route("/users")
@admin_required
def admin_users():
    users = user_service.get_all_users()
    return render_template("dashboard/admin/users.html", users=users)

# --------- User：建立使用者 ----------
@admin_bp.route("/users/create", methods=["GET", "POST"])
@admin_required
def admin_create_user():
    form = UserForm()
    form.role_ids.choices = [(r.id, r.name) for r in Role.query.all()]

    valid = form.validate_on_submit()
    if form.is_submitted() and not form.password.data:
        form.password.errors = ["請設定密碼"]
        valid = False
    if valid and account_is_available(form):
        user = user_service.create(
            username=form.username.data,
            email=form.email.data,
            password_hash=generate_password_hash(form.password.data),
        )
        user.roles = Role.query.filter(Role.id.in_(form.role_ids.data)).all()
        admin_tables.audit("create", "users", user.id, {
            "username": (None, user.username), "email": (None, user.email), "密碼": (None, "已設定"),
            "角色": (None, [role.name for role in user.roles])})
        db.session.commit()
        flash(f"已建立使用者「{user.username}」", "success")
        return redirect(url_for("admin.admin_users"))

    return render_template("dashboard/admin/users_form.html", form=form, mode="create")


@admin_bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@admin_required
def admin_edit_user(user_id):
    user = User.query.get_or_404(user_id)
    form = UserForm(obj=user)
    form.role_ids.choices = [(r.id, r.name) for r in Role.query.all()]

    if request.method == "GET":
        form.role_ids.data = [r.id for r in user.roles]

    valid = form.validate_on_submit()
    chosen_roles = Role.query.filter(Role.id.in_(form.role_ids.data or [])).all()
    if valid and user.id == current_user.id and "admin" not in [role.name for role in chosen_roles]:
        form.role_ids.errors = ["不能取消自己的 admin 角色，否則會進不了管理後台"]
        valid = False
    if valid and account_is_available(form, user_id=user.id):
        before = {"username": user.username, "email": user.email, "角色": sorted(role.name for role in user.roles)}
        user.username = form.username.data
        user.email = form.email.data
        if form.password.data:  # 有填才改密碼
            user.password_hash = generate_password_hash(form.password.data)
            if user.id == current_user.id:
                renew_login(user)
        user.roles = chosen_roles
        after = {"username": user.username, "email": user.email, "角色": sorted(role.name for role in user.roles)}
        changes = {key: (before[key], after[key]) for key in before if before[key] != after[key]}
        if form.password.data:
            changes["密碼"] = ("", "已修改")
        if changes:
            admin_tables.audit("update", "users", user.id, changes)
        db.session.commit()
        flash(f"已更新使用者「{user.username}」", "success")
        return redirect(url_for("admin.admin_users"))

    return render_template("dashboard/admin/users_form.html", form=form, mode="edit", user=user)

@admin_bp.route("/users/<int:user_id>/delete", methods=["POST"])
@admin_required
def admin_delete_user(user_id):
    if user_id == current_user.id:
        flash("不能刪除自己的帳號", "warning")
        return redirect(url_for("admin.admin_users"))

    user = User.query.get_or_404(user_id)
    username = user.username
    # 單據與家庭都指向這個帳號，直接刪除會讓家人的帳目遺失，所以拒絕
    if user.invoices:
        flash(f"「{username}」存過單據，不能刪除", "warning")
        return redirect(url_for("admin.admin_users"))
    if invoice_service.filter_by(payer_user_id=user.id):
        flash(f"有單據的付款人是「{username}」，不能刪除", "warning")
        return redirect(url_for("admin.admin_users"))
    if user.family_memberships or family_service.filter_by(owner_user_id=user.id):
        flash(f"「{username}」屬於一個家庭，請先移出家庭或刪除家庭", "warning")
        return redirect(url_for("admin.admin_users"))
    admin_tables.audit("delete", "users", user.id, admin_tables.snapshot(user))
    db.session.delete(user)
    db.session.commit()
    flash(f"已刪除使用者「{username}」", "success")
    return redirect(url_for("admin.admin_users"))


@admin_bp.route("/families")
@admin_required
def admin_families():
    families = Family.query.order_by(Family.id.asc()).all()
    return render_template("dashboard/admin/families.html", families=families)

@admin_bp.route("/families/create", methods=["GET", "POST"])
@admin_required
def admin_create_family():
    form = CreateFamilyForm()
    form.plan_id.choices = [(0, "未設定")] + [(p.id, p.name) for p in Plan.query.all()]

    if form.validate_on_submit():
        identifier = form.owner_identifier.data
        owner = user_service.get_by_identifier(identifier) if identifier else current_user
        # 每位使用者只能屬於一個家庭
        if not owner:
            form.owner_identifier.errors = ["找不到這位使用者"]
        elif family_member_service.blocks_joining(owner.id):
            form.owner_identifier.errors = [f"「{owner.username}」已屬於其他家庭，請改填其他使用者"]
        else:
            solo = family_member_service.solo_membership(owner.id)
            if solo:                                  # 自己一個人的家庭改成這個新家庭，單據跟著過去
                from services import trackers
                invoice_service.release_family(solo.family_id)
                trackers.release_family(solo.family_id)
                db.session.delete(solo.family)
                db.session.flush()
            family = family_service.create_with_owner(form.name.data, owner, form.plan_id.data or None)
            if solo:
                trackers.settle(owner.id, family.id)      # 追蹤項目也跟著過去
            admin_tables.audit("create", "families", family.id, {
                "name": (None, family.name), "owner_user_id": (None, owner.id), "plan_id": (None, family.plan_id)})
            db.session.commit()
            flash(f"已建立家庭「{form.name.data}」，家長為「{owner.username}」", "success")
            return redirect(url_for("admin.admin_families"))

    return render_template("dashboard/admin/family_form.html", form=form, mode="create")

@admin_bp.route("/families/<int:family_id>/edit", methods=["GET", "POST"])
@admin_required
def admin_edit_family(family_id):
    family = Family.query.get_or_404(family_id)
    form = FamilyForm(obj=family)
    form.plan_id.choices = [(0, "未設定")] + [(p.id, p.name) for p in Plan.query.all()]

    if form.validate_on_submit():
        changes = {key: (getattr(family, key), value) for key, value in
                   (("name", form.name.data), ("plan_id", form.plan_id.data or None)) if getattr(family, key) != value}
        family.name = form.name.data
        family.plan_id = form.plan_id.data or None
        if changes:
            admin_tables.audit("update", "families", family.id, changes)
        db.session.commit()
        flash(f"已更新家庭「{family.name}」", "success")
        return redirect(url_for("admin.admin_families"))

    return render_template("dashboard/admin/family_form.html", form=form, mode="edit", family=family)

@admin_bp.route("/families/<int:family_id>/delete", methods=["POST"])
@admin_required
def admin_delete_family(family_id):
    family = Family.query.get_or_404(family_id)
    admin_tables.audit("delete", "families", family.id, admin_tables.snapshot(family))
    family_service.dissolve(family)   # 單據回到存的人身上，每位成員回到自己一個人的家庭
    db.session.commit()
    flash(f"已刪除家庭「{family.name}」", "success")
    return redirect(url_for("admin.admin_families"))
