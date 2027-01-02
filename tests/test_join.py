"""註冊、建立家庭與邀請連結測試。執行方式：python -m pytest tests"""
import re
from datetime import datetime, timedelta

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, save  # noqa: F401
from core.database import db
from database.models.family.family import Family
from database.models.family.family_invitation import FamilyInvitation
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.user import User
from utils import rate_limit

ACCOUNT = {"username": "newbie", "email": "Newbie@Example.com", "password": "long-password", "confirm": "long-password"}


@pytest.fixture(autouse=True)
def fresh_limits():
    rate_limit.reset()
    with app.app_context():
        FamilyInvitation.query.delete()
        db.session.commit()


def register(client=None, **changes):
    client = client or app.test_client()
    return client, client.post("/auth/register", data={**ACCOUNT, **changes})


def invite(owner, relation="son"):
    page = owner.post("/family/invite", data={"relation": relation}, follow_redirects=True).get_data(as_text=True)
    return re.search(r'value="http://localhost(/join/[\w-]+)"', page).group(1)


def member(username):
    with app.app_context():
        row = FamilyMember.query.join(User).filter(User.username == username).first()
        return row and (row.family.name, row.relation, row.family_role, row.nickname)


def count(model):
    with app.app_context():
        return model.query.count()


# ==================== 註冊 ====================
def test_anyone_can_register_start_a_family_and_save_an_invoice():
    client, response = register()
    assert response.location == "/user/"                      # 一註冊就是自己一個人的家庭的主人
    assert member("newbie") == ("newbie的家", None, FamilyRole.PARENT, "newbie")
    assert client.get("/user/").status_code == 200 and client.get("/start").location == "/user/"
    client.post("/family/settings?form=name", data={"family-name": "林家記帳本"})
    client.post("/family/settings?form=nickname", data={"nickname-nickname": "媽媽"})
    assert member("newbie") == ("林家記帳本", None, FamilyRole.PARENT, "媽媽")
    assert client.get("/family/invite").status_code == 200   # 可以邀請家人
    assert save(client).status_code == 200
    assert "379" in client.get("/user/?month=2026-01").get_data(as_text=True)
    # 之後可以用 Email 登入，大小寫都可以
    login = app.test_client().post("/auth/login", data={"identifier": "NEWBIE@example.com", "password": "long-password"})
    assert login.location == "/dashboard/"


def test_new_account_is_never_an_admin():
    client, _ = register(role_ids="1", is_admin="1")
    assert client.get("/admin/").status_code == 403


@pytest.mark.parametrize("changes, message", [
    ({"username": "ADMIN"}, "這個帳號已經有人使用"), ({"email": "TAKEN@example.com"}, "這個 Email 已經註冊過"),
    ({"username": "a@b.com"}, "帳號只能用"), ({"username": "ab"}, "帳號要 3 到 30 個字"),
    ({"email": "nope"}, "Email 格式不正確"), ({"password": "short", "confirm": "short"}, "密碼要 8"),
    ({"confirm": "different"}, "兩次輸入的密碼不一樣")])
def test_registration_explains_what_is_wrong(changes, message):
    add_user("taken")
    before = count(User)
    _, response = register(**changes)
    assert response.status_code == 200 and message in response.get_data(as_text=True)
    assert "long-password" not in response.get_data(as_text=True)
    assert count(User) == before


def test_repeated_attempts_are_blocked():
    for _ in range(20):
        register(username="x")
    assert register()[1].status_code == 429
    for _ in range(20):
        app.test_client().post("/auth/login", data={"identifier": "admin", "password": "wrong"})
    page = app.test_client().post("/auth/login", data={"identifier": "admin", "password": "admin123"}, follow_redirects=True)
    assert "嘗試太多次" in page.get_data(as_text=True)


# ==================== 邀請連結 ====================
@pytest.mark.parametrize("relation, name, role", [
    ("son", "兒子", FamilyRole.CHILD), ("daughter", "女兒", FamilyRole.CHILD),
    ("spouse", "配偶", FamilyRole.PARENT), ("elder", "長輩", FamilyRole.VIEWER)])
def test_family_registers_and_joins_through_the_link(relation, name, role):
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    link, guest = invite(mom, relation), app.test_client()
    page = guest.get(link).get_data(as_text=True)
    assert "許家" in page and name in page
    # 對方不能自己改稱謂或身份
    joined = guest.post(link, data={**ACCOUNT, "nickname": "小明", "relation": "spouse", "family_role": "parent"})
    assert joined.location == "/user/"
    assert member("newbie") == ("許家", relation, role, "小明")
    assert guest.get("/user/").status_code == 200
    assert name in mom.get("/family/members").get_data(as_text=True)


def test_link_works_once():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    link = invite(mom)
    app.test_client().get(link)     # LINE 等軟體會先預覽連結，不可以因此用掉
    assert app.test_client().post(link, data={**ACCOUNT, "nickname": "小明"}).status_code == 302
    second = app.test_client().post(link, data={**ACCOUNT, "username": "thief", "email": "t@example.com", "nickname": "x"})
    assert second.status_code == 404 and "不能使用" in second.get_data(as_text=True)
    assert member("thief") is None
    with app.app_context():
        assert not User.query.filter_by(username="thief").first()


def test_bad_registration_does_not_use_up_the_link():
    link = invite(add_user("mom", "許家", FamilyRole.PARENT))
    guest = app.test_client()
    assert "不一樣" in guest.post(link, data={**ACCOUNT, "confirm": "x", "nickname": "小明"}).get_data(as_text=True)
    assert guest.post(link, data={**ACCOUNT, "nickname": "小明"}).status_code == 302


def test_existing_account_joins_after_logging_in():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid")
    link = invite(mom, "daughter")
    assert f'href="/auth/login?next={link}"' in app.test_client().get(link).get_data(as_text=True)
    assert kid.post(link, data={"nickname": "小美"}).location == "/user/"
    assert member("kid") == ("許家", "daughter", FamilyRole.CHILD, "小美")


def test_wrong_password_keeps_the_way_back_to_the_link():
    response = app.test_client().post("/auth/login?next=/join/abc", data={"identifier": "x", "password": "y"})
    assert response.location == "/auth/login?next=/join/abc"


def test_someone_with_a_family_cannot_use_the_link_up():
    mom, other = add_user("mom", "許家", FamilyRole.PARENT), add_user("other", "林家", FamilyRole.PARENT)
    add_user("sis", "林家", FamilyRole.CHILD)                  # 林家有兩個人，不是自己一個人的家庭
    link = invite(mom)
    for client in (mom, other):                               # 自己家的連結、已經和家人同一個家庭
        assert "不能再加入別的家庭" in client.post(link, data={"nickname": "x"}).get_data(as_text=True)
    assert member("other")[0] == "林家" and member("mom")[0] == "許家"
    assert count(FamilyMember) == 3
    assert app.test_client().get(link).status_code == 200


def test_expired_and_cancelled_links_stop_working():
    mom, other = add_user("mom", "許家", FamilyRole.PARENT), add_user("other", "林家", FamilyRole.PARENT)
    expired = invite(mom)
    with app.app_context():
        FamilyInvitation.query.one().expires_at = datetime.now() - timedelta(minutes=1)
        db.session.commit()
    assert app.test_client().get(expired).status_code == 404
    link = invite(mom)
    with app.app_context():
        [row] = FamilyInvitation.query.all()        # 過期的已順便清掉
        cancel = f"/family/invite/{row.id}/cancel"
    assert other.post(cancel).status_code == 403
    assert app.test_client().get(link).status_code == 200
    mom.post(cancel)
    assert app.test_client().get(link).status_code == 404


def test_link_is_shown_once_and_not_stored():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    token = invite(mom).rsplit("/", 1)[1]
    assert token not in mom.get("/family/invite").get_data(as_text=True)
    with app.app_context():
        assert token not in FamilyInvitation.query.one().token_hash


def test_number_of_open_links_is_limited():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    for _ in range(12):
        mom.post("/family/invite", data={"relation": "son"})
    assert count(FamilyInvitation) == 10


def test_deleting_a_family_removes_its_links():
    link = invite(add_user("mom", "許家", FamilyRole.PARENT))
    with app.app_context():
        db.session.delete(Family.query.filter_by(name="許家").one())
        db.session.commit()
    assert app.test_client().get(link).status_code == 404 and count(FamilyInvitation) == 0


def test_only_the_owner_changes_son_or_daughter():
    mom, dad = add_user("mom", "許家", FamilyRole.PARENT), add_user("dad", "許家", FamilyRole.PARENT)
    kid = add_user("kid")
    kid.post(invite(mom, "son"), data={"nickname": "小明"})
    with app.app_context():
        member_id = FamilyMember.query.filter_by(nickname="小明").one().id
    url = f"/family/members/{member_id}/edit"
    data = {"nickname": "小明", "relation": "daughter", "family_role": "child", "is_active": "y"}
    for client in (dad, kid):
        assert client.post(url, data=data).status_code == 403
    assert member("kid")[1] == "son"
    assert mom.post(url, data=data).status_code == 302
    assert member("kid")[1] == "daughter"


def test_suspended_member_cannot_start_another_family():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    with app.app_context():
        FamilyMember.query.filter_by(nickname="kid").one().is_active = False
        db.session.commit()
    page = kid.post("/start", data={"name": "新家", "nickname": "x"}).get_data(as_text=True)
    assert "已停用" in page and count(Family) == 1
