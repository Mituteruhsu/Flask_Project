# routes/help_bp.py
from flask import Blueprint, render_template
from flask_login import login_required

from utils.decorators import get_active_membership, user_has_role

help_bp = Blueprint("help", __name__, url_prefix="/help")

# ---------- 使用說明：依登入者的身份顯示能做的事 ----------
@help_bp.route("/")
@login_required
def index():
    membership = get_active_membership()
    return render_template(
        "help.html",
        role=membership.family_role.value if membership else None,  # parent / child / viewer / None
        family=membership.family if membership else None,
        is_admin=user_has_role("admin"),
        can_manage=membership is not None and membership.can_manage_members,   # 家庭的主人
    )
