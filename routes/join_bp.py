# routes/join_bp.py
from flask import Blueprint, flash, redirect, render_template, session, url_for
from flask_login import current_user, login_required, login_user

from database.models.family.family_member import RELATIONS
from database.services.CRUD.services import (family_member_service, family_service, invitation_service,
                                             invoice_service, user_service)
from routes.auth_bp import REGISTER_LIMIT
from forms.account_forms import JoinCodeForm, JoinForm, RegisterAndJoinForm, StartFamilyForm
from utils.decorators import get_active_membership
from utils.rate_limit import SITE, is_blocked, record

join_bp = Blueprint("join", __name__)

# 家庭代碼只有 8 碼，猜錯要限制：每人 15 分鐘 10 次，全站每小時 200 次
CODE_USER_LIMIT = ("join_code", 10, 900)
CODE_SITE_LIMIT = ("join_code", 200, 3600)
WRONG_CODE = "代碼不對或已過期。請再確認一次，或請家人重新產生邀請。"



# ---------- 還沒有家庭：建立自己的家庭，或等家人邀請 ----------
@join_bp.route("/start", methods=["GET", "POST"])
@login_required
def start():
    if get_active_membership():
        return redirect(url_for("user.user_index"))
    if family_service.ensure_solo(current_user):       # 還沒有家庭的人直接有自己一個人的家庭
        return redirect(url_for("user.user_index"))
    suspended = family_member_service.has_family(current_user.id)   # 有家庭，但被主人停用
    form = StartFamilyForm()
    if not suspended and form.validate_on_submit():
        family_service.create_with_owner(form.name.data, current_user, nickname=form.nickname.data)
        flash(f"已建立「{form.name.data}」，你是這個家庭的主人。接下來可以邀請家人", "success")
        return redirect(url_for("family.family_members"))
    return render_template("join/start.html", form=form, suspended=suspended)


# ---------- 打開邀請連結：沒有帳號就註冊並加入，已登入就直接加入 ----------
@join_bp.route("/join/<token>", methods=["GET", "POST"])
def join(token):
    invitation = invitation_service.find_valid(token)
    if not invitation:
        return render_template("join/invalid.html"), 404
    return _join_page(invitation, login_next=url_for("join.join", token=token))


# ---------- 輸入家庭代碼：代碼對了先確認是哪個家庭，按「加入家庭」才加入 ----------
@join_bp.route("/join/code", methods=["GET", "POST"])
@login_required
def join_code():
    form, user_key = JoinCodeForm(), f"user:{current_user.id}"
    if form.is_submitted():
        if is_blocked(*CODE_USER_LIMIT, key=user_key):
            return _code_page(form, "試太多次了，請 15 分鐘後再試。也可以請家人給你 QR 碼或邀請連結。", 429)
        if is_blocked(*CODE_SITE_LIMIT, key=SITE):
            return _code_page(form, "現在輸入代碼的人太多了，請稍後再試，或請家人給你 QR 碼或邀請連結。", 429)
    if form.validate_on_submit():
        invitation = invitation_service.find_by_code(form.code.data)
        if not invitation:
            # 打錯、過期、用過、被取消都是同一句話，不透露是哪個家庭或哪一種
            record(CODE_USER_LIMIT[0], key=user_key)
            record(CODE_SITE_LIMIT[0], key=SITE)
            return _code_page(form, WRONG_CODE)
        # 邀請放在 session（有簽章，改不了），網址裡不出現代碼或連結
        session["join_code"] = {"id": invitation.id, "code_hash": invitation.code_hash}
        return redirect(url_for("join.join_code_confirm"))
    return _code_page(form)


@join_bp.route("/join/code/confirm", methods=["GET", "POST"])
@login_required
def join_code_confirm():
    chosen = session.get("join_code") or {}
    invitation = invitation_service.get_by_id(chosen.get("id")) if chosen.get("id") else None
    if not invitation or invitation.code_hash != chosen.get("code_hash") or invitation.code_is_expired:
        session.pop("join_code", None)
        flash(WRONG_CODE, "danger")
        return redirect(url_for("join.join_code"))
    return _join_page(invitation, login_next=url_for("join.join_code"))


def _code_page(form, error=None, status=200):
    response = render_template("join/code.html", form=form, error=error)
    return response, status


def _join_page(invitation, login_next):
    """ 連結和代碼共用的確認頁：稱謂、權限、要帶過去的單據；送出後用掉邀請並加入 """
    has_family = current_user.is_authenticated and family_member_service.blocks_joining(current_user.id)
    solo = current_user.is_authenticated and family_member_service.solo_membership(current_user.id)
    if solo and solo.family_id == invitation.family_id:
        has_family = True                      # 自己家的邀請
    bringing = len(invoice_service.get_family_invoices(solo.family_id)) if solo else 0
    form = JoinForm() if current_user.is_authenticated else RegisterAndJoinForm()
    page = {"login_next": login_next, "family": invitation.family, "has_family": has_family, "form": form,
            "relation": RELATIONS[invitation.relation], "bringing": bringing}

    if form.is_submitted() and not has_family:
        if not current_user.is_authenticated:
            if is_blocked(*REGISTER_LIMIT):
                flash("嘗試太多次了，請一小時後再試", "danger")
                return render_template("join/join.html", **page), 429
            record("register")
        if form.validate_on_submit():
            user = current_user
            if not current_user.is_authenticated:
                user = user_service.register(form.username.data, form.email.data, form.password.data, commit=False)
                if user is None:
                    form.username.errors = ["這個帳號或 Email 剛剛被使用了，請換一個"]
                    return render_template("join/join.html", **page)
            family_name = invitation.family.name
            moved = invitation_service.accept(invitation, user, form.nickname.data)
            session.pop("join_code", None)
            if moved is None:
                return render_template("join/invalid.html"), 404
            if not current_user.is_authenticated:
                login_user(user)
            flash(f"歡迎加入「{family_name}」", "success")
            if moved:
                flash(f"你有 {moved} 張發票家人已經存過，已移到垃圾桶，花費不會重複計算", "info")
            return redirect(url_for("user.user_index"))
    return render_template("join/join.html", **page)
