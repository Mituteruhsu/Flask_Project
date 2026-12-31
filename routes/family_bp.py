# routes/user_bp.py
from flask import Blueprint, request, render_template, redirect, session, url_for, flash, abort, g
from flask_login import login_required

from forms.member_forms import FamilyMemberForm, InviteForm
from database.models.family.family_member import RELATIONS, FamilyMember, FamilyRole
from utils.decorators import family_manager_required, family_member_required, get_active_membership
from database.services.CRUD.services import family_member_service, invitation_service

family_bp = Blueprint("family", __name__, url_prefix="/family")

# ==========================================================
#  家庭使用者 Dashboard（家庭層：自己的家庭 / 發票紀錄）
# ==========================================================

# ---------- User：Family Members（家庭成員列表）----------
@family_bp.route("/members")
@login_required
@family_member_required
def family_members():
    """ 顯示家庭成員列表 """
    membership: FamilyMember = g.membership
    members = family_member_service.filter_by(family_id=membership.family_id)
    return render_template(
        "dashboard/user/members.html", members=members, membership=membership
    )

# --------- 主人：Invite（產生邀請連結）----------
@family_bp.route("/invite", methods=["GET", "POST"])
@login_required
@family_member_required
@family_manager_required
def family_invite():
    """ 選擇稱謂後產生一次性的連結；連結只顯示這一次 """
    membership: FamilyMember = g.membership
    form = InviteForm()
    pending = invitation_service.pending(membership.family_id)
    if form.validate_on_submit():
        if len(pending) >= invitation_service.MAX_PENDING:
            flash(f"最多同時保留 {invitation_service.MAX_PENDING} 條還沒使用的連結，請先取消不用的", "warning")
        else:
            session["new_invitation"] = {
                "token": invitation_service.invite(membership.family_id, form.relation.data),
                "relation": form.relation.data}
        return redirect(url_for("family.family_invite"))

    created = session.pop("new_invitation", None)
    return render_template(
        "dashboard/user/invite.html", form=form, pending=pending, relations=RELATIONS,
        valid_days=invitation_service.VALID_DAYS,
        link=url_for("join.join", token=created["token"], _external=True) if created else None,
        link_relation=RELATIONS[created["relation"]][0] if created else None,
        only_this_computer=request.host.split(":")[0] in ("localhost", "127.0.0.1"),
    )

# --------- 主人：Cancel Invitation（取消邀請）----------
@family_bp.route("/invite/<int:invitation_id>/cancel", methods=["POST"])
@login_required
@family_member_required
@family_manager_required
def family_cancel_invite(invitation_id):
    invitation = invitation_service.get_by_id(invitation_id)
    if invitation and invitation.family_id != g.membership.family_id:
        abort(403)
    if invitation:
        invitation_service.delete(invitation_id)
    flash("邀請連結已取消", "success")
    return redirect(url_for("family.family_invite"))

# --------- User：Edit Member（編輯家庭成員）----------
@family_bp.route("/members/<int:member_id>/edit", methods=["GET", "POST"])
@login_required
@family_member_required
@family_manager_required
def family_edit_member(member_id):
    """ 編輯家庭成員 """
    membership: FamilyMember = g.membership
    target = family_member_service.get_by_id(member_id)
    if not target or target.family_id != membership.family_id:
        abort(403)        
    form = FamilyMemberForm(obj=target)
    if request.method == "GET":
        form.family_role.data = target.family_role.value
        form.relation.data = target.relation or ""
    if form.validate_on_submit():
        family_role = FamilyRole(form.family_role.data)
        stays_parent = family_role == FamilyRole.PARENT and form.is_active.data
        if not stays_parent and target.is_owner:
            form.family_role.errors = ["主人必須是啟用中的家長，不能改成其他身份或停用"]
        elif not stays_parent and family_member_service.is_last_active_parent(target):
            form.family_role.errors = ["家庭至少要有一位啟用中的家長，請先指定另一位家長"]
        else:
            # 💡 使用 BaseService 的 update 方法，避免在路由直接給屬性賦值與 commit
            family_member_service.update(
                target.id,
                nickname=form.nickname.data,
                relation=form.relation.data or None,
                family_role=family_role,
                is_active=form.is_active.data
            )
            flash("已更新成員資料", "success")
            if get_active_membership() is None:  # 停用了自己，已不能再看成員頁
                return redirect(url_for("dashboard.index"))
            return redirect(url_for("family.family_members"))

    return render_template("dashboard/user/member_form.html", form=form, mode="edit", target=target)

# --------- User：Delete Member（刪除家庭成員）----------
@family_bp.route("/members/<int:member_id>/delete", methods=["POST"])
@login_required
@family_member_required
@family_manager_required
def family_delete_member(member_id):
    """ 移除家庭成員 """
    membership: FamilyMember = g.membership
    target = family_member_service.get_by_id(member_id)
    if not target or target.family_id != membership.family_id:
        abort(403)  # 不能動別的家庭     
    if target.id == membership.id:
        flash("不能移除自己", "warning")
        return redirect(url_for("family.family_members"))
    if target.is_owner:
        flash("不能移除家庭的主人", "warning")
        return redirect(url_for("family.family_members"))
    if family_member_service.is_last_active_parent(target):
        flash("家庭至少要有一位啟用中的家長，不能移除", "warning")
        return redirect(url_for("family.family_members"))
    nickname = target.nickname
    family_member_service.delete(target.id)
    flash(f"已將「{nickname}」移出家庭", "success")
    return redirect(url_for("family.family_members"))
