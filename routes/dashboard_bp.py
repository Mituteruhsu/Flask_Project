# routes/dashboard_bp.py
from flask import Blueprint, redirect, url_for
from flask_login import login_required
from utils.decorators import get_active_membership, user_has_role

dashboard_bp = Blueprint("dashboard", __name__, url_prefix="/dashboard")

# ==========================================================
#  進入點：依角色自動導向 admin 或 user dashboard
# ==========================================================
@dashboard_bp.route("/")
@login_required
def index():
    # For admin
    if user_has_role("admin"):
        return redirect(url_for("admin.admin_index"))
    # 尚未加入家庭的使用者，直接進入發票頁
    if get_active_membership() is None:
        return redirect(url_for("invoice.upload_view"))
    # For user
    return redirect(url_for("user.user_index"))
