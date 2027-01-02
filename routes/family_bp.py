# routes/user_bp.py
from flask import Blueprint, request, render_template, redirect, session, url_for, flash, abort, g, make_response
from flask_login import current_user, login_required

from forms.member_forms import FamilyMemberForm, InviteForm
from forms.account_forms import FamilyNameForm, JoinForm
from database.models.family.family_member import RELATIONS, FamilyMember, FamilyRole
from utils.decorators import family_manager_required, family_member_required, get_active_membership
from database.services.CRUD.services import family_member_service, family_service, invitation_service, invoice_service
from database.models.family.family_invitation import format_code
from utils.qr import qr_svg

family_bp = Blueprint("family", __name__, url_prefix="/family")

# ==========================================================
#  家庭使用者 Dashboard（家庭層：自己的家庭 / 單據紀錄）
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
        "dashboard/user/members.html", members=members, membership=membership,
        saved_counts={member.id: invoice_service.count_saved(member.user_id) for member in members},
    )

# --------- 主人：Invite（產生邀請連結）----------
@family_bp.route("/invite", methods=["GET", "POST"])
@login_required
@family_member_required
@family_manager_required
def family_invite():
    """ 選擇稱謂後產生一次性的邀請：連結、QR 碼和家庭代碼，都只顯示這一次 """
    membership: FamilyMember = g.membership
    form = InviteForm()
    pending = invitation_service.pending(membership.family_id)
    if form.validate_on_submit():
        if len(pending) >= invitation_service.MAX_PENDING:
            flash(f"最多同時保留 {invitation_service.MAX_PENDING} 個還沒使用的邀請，請先取消不用的", "warning")
        else:
            token, code = invitation_service.invite(membership.family_id, form.relation.data)
            session["new_invitation"] = {"token": token, "code": code, "relation": form.relation.data}
        return redirect(url_for("family.family_invite"))

    created = session.pop("new_invitation", None)
    invitation = invitation_service.find_valid(created["token"]) if created else None
    link = url_for("join.join", token=created["token"], _external=True) if invitation else None
    code = created.get("code") if invitation and not invitation.code_is_expired else None
    response = make_response(render_template(
        "dashboard/user/invite.html", form=form, pending=pending, relations=RELATIONS,
        valid_days=invitation_service.VALID_DAYS, code_hours=invitation_service.CODE_HOURS, when=when,
        link=link, code=format_code(code) if code else None, invitation=invitation,
        qr=qr_svg(link, "邀請連結的 QR 碼") if link else None,
        link_relation=RELATIONS[created["relation"]][0] if invitation else None,
        only_this_computer=request.host.split(":")[0] in ("localhost", "127.0.0.1"),
    ))
    response.headers["Cache-Control"] = "no-store"     # 頁面上有連結和代碼，不要留在瀏覽器快取
    return response


def when(moment):
    """ 1 月 3 日 14:30 """
    return f"{moment.month} 月 {moment.day} 日 {moment:%H:%M}"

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
    flash("邀請已取消，代碼和連結都不能再用", "success")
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

    return render_template("dashboard/user/member_form.html", form=form, target=target,
                           default_roles={key: role.value for key, (_, role) in RELATIONS.items()})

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
    invoice_service.keep_in_family(target.user_id, target.family_id)      # 已經發生的花費留在家裡
    removed_user = target.user
    family_member_service.delete(target.id)
    family_service.ensure_solo(removed_user)                                # 對方回到自己一個人的家庭
    flash(f"已將「{nickname}」移出家庭。對方存的單據留在家裡的紀錄，對方之後只看得到自己存的，看不到家人的", "success")
    return redirect(url_for("family.family_members"))

# --------- 所有成員：家庭設定（自己的暱稱、離開）；主人另外可以改名稱、交出主人 ----------
@family_bp.route("/settings", methods=["GET", "POST"])
@login_required
@family_member_required
def family_settings():
    membership: FamilyMember = g.membership
    family = membership.family
    chosen = request.args.get("form") if request.method == "POST" else None
    if chosen == "name" and not membership.can_manage_members:
        abort(403)
    nickname = JoinForm(None if chosen != "nickname" else request.form, obj=membership, prefix="nickname")
    name = FamilyNameForm(None if chosen != "name" else request.form, obj=family, prefix="family")

    if chosen == "nickname" and nickname.validate():
        family_member_service.update(membership.id, nickname=nickname.nickname.data)
        flash("暱稱已更新", "success")
        return redirect(url_for("family.family_settings"))
    if chosen == "name" and name.validate():
        family_service.update(family.id, name=name.name.data)
        flash("家庭名稱已更新", "success")
        return redirect(url_for("family.family_settings"))
    return render_template(
        "dashboard/user/family_settings.html", membership=membership, family=family, nickname=nickname, name=name,
        heirs=[member for member in family.members if member.is_active and not member.is_owner],
        saved_count=invoice_service.count_saved(current_user.id),
    )

@family_bp.route("/hand-over", methods=["POST"])
@login_required
@family_member_required
@family_manager_required
def family_hand_over():
    """ 把主人交給另一位啟用中的家人；自己仍是家長 """
    target = family_member_service.get_by_id(request.form.get("member_id", 0, type=int))
    if not target or target.family_id != g.membership.family_id or not target.is_active:
        abort(403)
    family_member_service.hand_over(target)
    flash(f"「{target.nickname}」現在是家庭的主人", "success")
    return redirect(url_for("family.family_settings"))

@family_bp.route("/leave", methods=["POST"])
@login_required
def family_leave():
    """ 離開家庭；被停用的成員也可以離開，才能加入別的家庭 """
    member = next(iter(family_member_service.filter_by(user_id=current_user.id)), None)
    if member is None:
        return redirect(url_for("join.start"))
    refused = family_member_service.leave(member)
    if refused:
        flash(refused, "warning")
        return redirect(url_for("dashboard.index") if not member.is_active else url_for("family.family_settings"))
    flash("你已經離開家庭，回到自己一個人的家庭。你在那個家庭存的單據留在家裡的紀錄，你還是看得到，但不能修改", "success")
    return redirect(url_for("join.start"))
