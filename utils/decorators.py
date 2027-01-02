# utils/decorators.py
"""
權限裝飾器：
- admin_required        平台管理者專用（User.role == 'admin'）
- family_member_required 必須屬於某個家庭才能進入 /dashboard/user
- family_role_required   限制家庭內角色（例如只有 parent 能刪除成員）

RBAC / Family 權限裝飾器

系統層：
    admin_required
    role_required
    permission_required

家庭層：
    family_member_required
    family_role_required

RBAC 關係：

User
 └── user_roles
      └── Role
           └── role_permissions
                └── Permission
"""
from functools import wraps
from types import SimpleNamespace
from flask import abort, g, redirect, request, url_for
from flask_login import current_user
from database.models.family.family_member import FamilyMember, FamilyRole

# ============================
# User RBAC Helper
# ============================

def user_has_role(role_name: str) -> bool:
    """
    判斷登入使用者是否擁有指定 Role。
    """
    if not current_user.is_authenticated:
        return False
    
    return any(
        role.name == role_name
        for role in current_user.roles
    )

def user_has_permission(permission_name: str) -> bool:
    """
    判斷目前登入使用者是否擁有指定 Permission。
    """
    if not current_user.is_authenticated:
        return False

    return any(
        permission.name == permission_name
        for role in current_user.roles
        for permission in role.permissions
    )

# ============================
# System Role
# ============================

def role_required(*allowed_roles: str):
    """
    系統角色限制。
    用法：@role_required("admin") 或 @role_required("admin", "support")
    """
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                abort(401)
            if not any(
                user_has_role(role_name)
                for role_name in allowed_roles
            ):
                abort(403)
            return view_func(*args, **kwargs)
        return wrapped
    return decorator

# ============================
# Admin
# ============================

def admin_required(view_func):
    """
    平台管理者權限。
    不使用：current_user.role
    """

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(401)
        if not user_has_role("admin"):
            abort(403)
        return view_func(*args, **kwargs)
    return wrapped

# ============================
# Permission
# ============================

def permission_required(*required_permissions: str):
    """
    Permission-based RBAC。

    例如：
        @permission_required("invoice.view")
    多個 Permission 時採 OR：
        @permission_required(
            "invoice.edit",
            "invoice.delete"
        )
    """
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                abort(401)
            if not any(
                user_has_permission(permission_name)
                for permission_name in required_permissions
            ):
                abort(403)
            return view_func(*args, **kwargs)
        return wrapped
    return decorator

# ============================
# Family Member
# ============================

def get_active_membership():
    """ 目前登入者啟用中的家庭成員資料，尚未加入家庭時回傳 None """
    return FamilyMember.query.filter_by(user_id=current_user.id, is_active=True).first()

def family_member_required(view_func):
    """
    必須是啟用中的家庭成員。
    找到的 FamilyMember 會放入： g.membership
    必須是某個家庭的成員才能進入。
    會把當下使用者在該家庭的 FamilyMember 記錄放到 g.membership，
    方便後續在 view 或 template 裡判斷權限（例如 parent / child / viewer）。

    注意：這裡先取「使用者的第一個家庭」作為 MVP 版本；
    多家庭情境下建議之後改成 session 記錄「目前使用中的 family_id」。
    """
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(401)
        membership = get_active_membership()
        if membership is None:
            from database.services.CRUD.services import family_service
            membership = family_service.ensure_solo(current_user._get_current_object())   # 還沒有家庭：補一個自己的
        if membership is None:
            if request.method == "GET":
                return redirect(url_for("join.start"))  # 尚未加入家庭，帶去建立或加入
            abort(403)
        g.membership = membership
        return view_func(*args, **kwargs)
    return wrapped

class OwnRecords:
    """
    沒有加入家庭時的「我自己」，放在 g.membership 代替 FamilyMember：
    只看得到自己存過的單據（包含離開或被移除前在家庭裡存的），不能在這裡修改或刪除
    """
    class _Role:
        value = "personal"

    family_role = _Role()
    family_id = None
    is_owner = False

    def __init__(self, user):
        self.user = user
        self.user_id = user.id
        self.family = SimpleNamespace(id=None, name="我的單據", nicknames={user.id: user.username})

    def can_edit_record(self, record) -> bool:
        return False


def own_records_allowed(view_func):
    """
    家庭成員看全家的；還沒有家庭（或已經離開、被移除）的人看自己存過的單據，
    讓「全部單據」「每月花費」對每個登入的人都能用
    """
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(401)
        membership = get_active_membership()
        if membership is None:
            from database.services.CRUD.services import family_service
            membership = family_service.ensure_solo(current_user._get_current_object())
        g.membership = membership or OwnRecords(current_user)      # 被停用的家人只看自己的
        return view_func(*args, **kwargs)
    return wrapped

# ============================
# Family Role
# ============================

def family_role_required(*allowed_roles: FamilyRole):
    """
    限制家庭內角色，需搭配 family_member_required 使用（要先有 g.membership）。
    用法：@family_role_required(FamilyRole.PARENT)
    """
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            membership = getattr(g, "membership", None)
            if membership is None:
                abort(403)
            if membership.family_role not in allowed_roles:
                abort(403)
            return view_func(*args, **kwargs)
        return wrapped
    return decorator


def family_manager_required(view_func):
    """
    只有家庭的主人能管理成員，需搭配 family_member_required 使用。
    """
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not g.membership.can_manage_members:
            abort(403)
        return view_func(*args, **kwargs)
    return wrapped
