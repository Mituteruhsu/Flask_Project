"""我的帳號、家庭設定與離開家庭測試。執行方式：python -m pytest tests"""
import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, export, save  # noqa: F401
from test_join import ACCOUNT, count, fresh_limits, invite, member, register  # noqa: F401
from test_admin import admin  # noqa: F401
from database.models.family.family import Family
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.user import User

PASSWORD = ACCOUNT["password"]


def page(response):
    return response.get_data(as_text=True)


def change_profile(client, username="newbie", email="newbie@example.com", current=PASSWORD):
    return client.post("/account?form=profile", follow_redirects=True, data={
        "profile-username": username, "profile-email": email, "profile-current": current})


def change_password(client, new="brand-new-pass", current=PASSWORD, confirm=None):
    return client.post("/account?form=password", follow_redirects=True, data={
        "password-current": current, "password-password": new, "password-confirm": confirm or new})


def can_log_in(identifier, password):
    response = app.test_client().post("/auth/login", data={"identifier": identifier, "password": password})
    return response.location == "/dashboard/"


def member_id(username):
    with app.app_context():
        return FamilyMember.query.join(User).filter(User.username == username).one().id


def owner_name(family="許家"):
    with app.app_context():
        return User.query.join(Family, Family.owner_user_id == User.id).filter(Family.name == family).one().username


# ==================== 我的帳號 ====================
def test_people_change_their_own_password():
    client, _ = register()
    assert "密碼已更新" in page(change_password(client))
    assert can_log_in("newbie", "brand-new-pass") and not can_log_in("newbie", PASSWORD)


@pytest.mark.parametrize("changes, message", [
    ({"current": "wrong"}, "現在的密碼不對"), ({"new": "short"}, "密碼要 8"),
    ({"confirm": "different"}, "兩次輸入的密碼不一樣")])
def test_password_is_not_changed_by_a_mistake(changes, message):
    client, _ = register()
    assert message in page(change_password(client, **changes))
    assert can_log_in("newbie", PASSWORD)


def test_people_change_their_own_name_and_email():
    client, _ = register()
    assert "帳號資料已更新" in page(change_profile(client, "Newbie", "NEW@example.com"))   # 只改大小寫也可以
    assert can_log_in("Newbie", PASSWORD) and can_log_in("new@example.com", PASSWORD)


@pytest.mark.parametrize("changes, message", [
    ({"username": "Taken"}, "已經有人使用"), ({"email": "TAKEN@example.com"}, "已經有人使用"),
    ({"email": "nope"}, "Email 格式不正確"), ({"username": "a@b.com"}, "帳號只能用"),
    ({"username": "other", "current": "wrong"}, "現在的密碼不對")])
def test_profile_is_not_changed_by_a_mistake(changes, message):
    add_user("taken")
    client, _ = register()
    assert message in page(change_profile(client, **changes))
    assert can_log_in("newbie", PASSWORD) and can_log_in("newbie@example.com", PASSWORD)


def test_guessing_the_current_password_is_limited():
    client, _ = register()
    for _ in range(20):
        change_password(client, current="wrong")
    assert "嘗試太多次" in page(change_password(client))
    assert client.get("/account").status_code == 200


def test_account_page_needs_login():
    assert "/auth/login" in app.test_client().get("/account").location


def test_admin_resets_a_password_without_choosing_a_role(admin):  # noqa: F811
    register()
    with app.app_context():
        user_id = User.query.filter_by(username="newbie").one().id
    admin.post(f"/admin/users/{user_id}/edit", data={
        "username": "newbie", "email": "newbie@example.com", "password": "given-by-admin"})
    assert can_log_in("newbie", "given-by-admin")
    client = app.test_client()
    client.post("/auth/login", data={"identifier": "newbie", "password": "given-by-admin"})
    assert client.get("/admin/").status_code == 403


def test_admin_cannot_drop_their_own_admin_role(admin):  # noqa: F811
    with app.app_context():
        user = User.query.filter_by(username="admin").one()
        user_id, email = user.id, user.email
    reply = admin.post(f"/admin/users/{user_id}/edit", data={"username": "admin", "email": email})
    assert "不能取消自己的 admin 角色" in page(reply)
    assert admin.get("/admin/").status_code == 200


# ==================== 家庭設定 ====================
def test_everyone_changes_their_own_nickname():
    add_user("mom", "許家", FamilyRole.PARENT)
    ama = add_user("ama", "許家", FamilyRole.VIEWER)
    ama.post("/family/settings?form=nickname", data={"nickname-nickname": "阿嬤"})
    assert member("ama") == ("許家", None, FamilyRole.VIEWER, "阿嬤")
    assert member("mom")[3] == "mom"


def test_only_the_owner_renames_the_family():
    mom, dad = add_user("mom", "許家", FamilyRole.PARENT), add_user("dad", "許家", FamilyRole.PARENT)
    assert dad.post("/family/settings?form=name", data={"family-name": "爸爸家"}).status_code == 403
    mom.post("/family/settings?form=name", data={"family-name": "幸福之家"})
    assert member("dad")[0] == "幸福之家"


def test_owner_hands_over_and_then_leaves():
    mom, ama = add_user("mom", "許家", FamilyRole.PARENT), add_user("ama", "許家", FamilyRole.VIEWER)
    assert "先把主人交給" in page(mom.post("/family/leave", follow_redirects=True))
    assert member("mom")
    mom.post("/family/hand-over", data={"member_id": member_id("ama")})
    assert owner_name() == "ama" and member("ama")[2] == FamilyRole.PARENT
    assert mom.get("/family/invite").status_code == 403 and ama.get("/family/invite").status_code == 200
    assert mom.post("/family/leave").location == "/start"
    assert member("mom") is None and member("ama")


def test_ownership_cannot_be_taken_or_given_to_strangers():
    mom, dad = add_user("mom", "許家", FamilyRole.PARENT), add_user("dad", "許家", FamilyRole.PARENT)
    add_user("other", "林家", FamilyRole.PARENT)
    assert dad.post("/family/hand-over", data={"member_id": member_id("dad")}).status_code == 403
    for target in (member_id("other"), "", "x"):
        assert mom.post("/family/hand-over", data={"member_id": target}).status_code == 403
    assert owner_name() == "mom"


# ==================== 離開家庭 ====================
def test_a_family_made_by_mistake_can_be_deleted_to_join_the_right_one():
    mom, aunt = add_user("mom", "許家", FamilyRole.PARENT), add_user("aunt", "建錯的家", FamilyRole.PARENT)
    save(aunt)
    link = invite(mom)
    assert "/family/settings" in page(aunt.get(link))
    assert "刪除家庭" in page(aunt.get("/family/settings"))
    aunt.post("/family/leave")
    assert count(Family) == 1
    aunt.post(link, data={"nickname": "姑姑"})
    assert member("aunt")[0] == "許家"
    assert len(export(mom, "invoices")) == 1            # 單據沒有不見，跟著本人加入新的家


def test_leaving_takes_only_your_own_records():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    save(mom)
    save(kid, 發票號碼="CD12345678", 確認不是重複=True)
    assert "你存的 1 張單據" in page(kid.get("/family/settings"))
    kid.post("/family/leave")
    assert [row["記錄人"] for row in export(mom, "invoices")] == ["mom"]
    assert len(export(kid, "invoices")) == 1


def test_suspended_member_can_leave():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    mom.post(f"/family/members/{member_id('kid')}/edit",
             data={"nickname": "kid", "relation": "son", "family_role": "child"})
    assert "離開這個家庭" in page(kid.get("/start"))
    kid.post("/family/leave")
    assert member("kid") is None and "建立我的家庭" in page(kid.get("/start"))


def test_removing_someone_warns_about_their_records():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    save(kid)
    assert "\\u5b58\\u7684 1 \\u5f35" in page(mom.get("/family/members"))        # 存的 1 張
