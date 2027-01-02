# routes/auth.py
from database.services.CRUD.services import family_service
from flask import Blueprint, render_template, redirect, url_for, request, flash
from flask_login import login_user, logout_user, login_required, current_user
from sqlalchemy import func
from werkzeug.security import check_password_hash
from database.models.user import User
from database.services.CRUD.services import user_service
from forms.account_forms import RegisterForm
from utils.rate_limit import is_blocked, record

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

LOGIN_LIMIT = ("login", 20, 900)            # 同一個來源 15 分鐘內最多猜錯 20 次
ACCOUNT_LIMIT = ("login-account", 10, 900)  # 同一個帳號 15 分鐘內最多猜錯 10 次，換很多來源也一樣擋得住
REGISTER_LIMIT = ("register", 20, 3600)     # 同一個來源每小時最多 20 次


def is_local_path(target):
    """ 只接受站內路徑，避免登入後被導去外部網站 """
    # 瀏覽器會把 "//" 與 "/\\" 當成外部網址，並忽略換行與 tab，因此一律拒絕
    return (target.startswith("/") and not target.startswith("//")
            and "\\" not in target and target.isprintable())


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    # 已登入的人直接導去 dashboard，不用再看登入頁
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))

    next_page = request.args.get("next", "")
    if request.method == "POST":
        if is_blocked(*LOGIN_LIMIT):
            flash("嘗試太多次了，請 15 分鐘後再試", "danger")
            return redirect(url_for("auth.login", next=next_page or None))
        identifier = request.form.get("identifier", "").strip()  # username 或 email
        password = request.form.get("password", "")
        account_key = "account:" + identifier.lower()[:120]
        if is_blocked(*ACCOUNT_LIMIT, key=account_key):
            flash("嘗試太多次了，請 15 分鐘後再試", "danger")
            return redirect(url_for("auth.login", next=next_page or None))
        remember = bool(request.form.get("remember"))

        # 帳號不分大小寫：手機鍵盤常把第一個字母自動變大寫（Admin），註冊時也已經不允許只差大小寫的帳號
        user = User.query.filter(
            (func.lower(User.username) == identifier.lower()) | (User.email == identifier.lower()) | (User.email == identifier)
        ).first()

        # google 登入的帳號可能沒有 password_hash，這裡一併防呆
        if not user or not user.password_hash or not check_password_hash(user.password_hash, password):
            record("login")
            record(ACCOUNT_LIMIT[0], key=account_key)
            flash("帳號或密碼錯誤", "danger")
            return redirect(url_for("auth.login", next=next_page or None))

        login_user(user, remember=remember)
        flash(f"歡迎回來，{user.username}！", "success")

        # 支援登入後導回原本想去的頁面（?next=...）
        return redirect(next_page if is_local_path(next_page) else url_for("dashboard.index"))

    return render_template("auth/login.html")


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    """ 任何人都能註冊；註冊後再建立家庭，或等家人邀請 """
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))

    form = RegisterForm()
    if request.method == "POST":
        if is_blocked(*REGISTER_LIMIT):
            flash("嘗試太多次了，請一小時後再試", "danger")
            return render_template("auth/register.html", form=form), 429
        record("register")
        if form.validate_on_submit():
            user = user_service.register(form.username.data, form.email.data, form.password.data)
            if user:
                family_service.ensure_solo(user)          # 每個人一開始就是自己一個人的家庭
                login_user(user)
                flash(f"註冊完成，歡迎你，{user.username}！現在就可以記帳；要和家人一起記，請家人給你家庭代碼或邀請連結", "success")
                next_page = request.args.get("next", "")
                return redirect(next_page if is_local_path(next_page) else url_for("user.user_index"))
            form.username.errors = ["這個帳號或 Email 剛剛被使用了，請換一個"]
    return render_template("auth/register.html", form=form)


@auth_bp.route("/logout")
@login_required
def logout():
    logout_user()
    flash("已成功登出", "info")
    return redirect(url_for("auth.login"))
