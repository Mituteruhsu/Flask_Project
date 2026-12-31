# routes/account_bp.py
from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from werkzeug.security import check_password_hash, generate_password_hash

from core.login import renew_login
from database.services.CRUD.services import user_service
from forms.account_forms import PasswordForm, ProfileForm
from routes.auth_bp import LOGIN_LIMIT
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
    return render_template("account.html", profile=profile, password=password)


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
