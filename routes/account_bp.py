# routes/account_bp.py
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from werkzeug.security import check_password_hash, generate_password_hash

from core.database import db
from core.login import renew_login
from database.models.family.family_member import FamilyRole
from database.services.CRUD.services import family_member_service, payment_card_service, user_service
from forms.account_forms import PasswordForm, ProfileForm
from routes.auth_bp import LOGIN_LIMIT
from services.record_form import RecordError, parse_card
from utils.decorators import get_active_membership
from utils.rate_limit import is_blocked, record

account_bp = Blueprint("account", __name__, url_prefix="/account")


# ---------- 我的帳號：自己改帳號、Email 和密碼 ----------
@account_bp.route("", methods=["GET", "POST"])
@login_required
def index():
    # 兩張表單在同一頁，欄位名稱用 prefix 分開；網址的 form 決定送出的是哪一張
    chosen = request.args.get("form") if request.method == "POST" else None
    profile = ProfileForm(None if chosen != "profile" else request.form, obj=current_user, prefix="profile")
    password = PasswordForm(None if chosen != "password" else request.form, prefix="password")

    if chosen == "profile" and profile.validate() and knows_password(profile):
        if user_service.update_account(current_user, profile.username.data, profile.email.data):
            flash("帳號資料已更新", "success")
            return redirect(url_for("account.index"))
        profile.username.errors = ["這個帳號或 Email 剛剛被使用了，請換一個"]
    elif chosen == "password" and password.validate() and knows_password(password):
        user_service.update(current_user.id, password_hash=generate_password_hash(password.password.data))
        renew_login(current_user._get_current_object())
        flash("密碼已更新。其他手機和電腦已經登出，要用新密碼重新登入", "success")
        return redirect(url_for("account.index"))
    return render_template("account.html", profile=profile, password=password, membership=get_active_membership(),
                           can_join=not family_member_service.blocks_joining(current_user.id))


# ---------- 信用卡：付款方式可以選的卡片，全家共用 ----------
@account_bp.route("/cards", methods=["GET", "POST"])
@login_required
def cards():
    membership = get_active_membership()
    can_add = membership is None or membership.family_role != FamilyRole.VIEWER      # 唯讀家人不能記帳，也不用加卡
    if request.method == "POST":
        if not can_add:
            abort(403)
        try:
            last4, name = parse_card(request.form.get("last4"), request.form.get("name"))
        except RecordError as error:
            flash(str(error), "warning")
        else:
            card = payment_card_service.find_or_add(current_user.id, membership, last4, name)
            flash(f"已新增「{card.label}」" if card.id is None else f"「{card.label}」已經在清單裡", "success")
            db.session.commit()
            return redirect(url_for("account.cards"))
    visible = payment_card_service.visible(current_user.id, membership)
    return render_template(
        "cards.html", cards=visible, membership=membership, can_add=can_add,
        nicknames=membership.family.nicknames if membership else {},
        removable={card.id for card in visible if can_remove(card, membership)},
        last4=request.form.get("last4", ""), name=request.form.get("name", ""))


def can_remove(card, membership):
    """ 自己加入的都能刪；家長可以刪全家的，規則和單據相同 """
    return card.user_id == current_user.id or (membership is not None and membership.can_edit_record(card))


@account_bp.route("/cards/<int:card_id>/delete", methods=["POST"])
@login_required
def delete_card(card_id):
    card = payment_card_service.get_by_id(card_id)
    if card and not can_remove(card, get_active_membership()):
        abort(403)
    if card:
        payment_card_service.delete(card_id)
        flash("信用卡已刪除，以前的單據不會改變", "success")
    return redirect(url_for("account.cards"))


def knows_password(form):
    """ 改資料前要再輸入一次現在的密碼，避免別人借用沒登出的手機來改 """
    if is_blocked(*LOGIN_LIMIT):
        form.current.errors = ["嘗試太多次了，請 15 分鐘後再試"]
        return False
    if current_user.password_hash and check_password_hash(current_user.password_hash, form.current.data):
        return True
    record("login")
    form.current.errors = ["現在的密碼不對"]
    return False
