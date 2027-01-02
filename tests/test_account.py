"""我的帳號、家庭設定與離開家庭測試。執行方式：python -m pytest tests"""
import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, export, save  # noqa: F401
from test_join import ACCOUNT, count, fresh_limits, invite, member, register  # noqa: F401
from test_admin import admin  # noqa: F401
from database.models.family.family import Family
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.invoice import InvoiceRecord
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
    assert member("mom") == ("mom的家", None, FamilyRole.PARENT, "mom")      # 回到自己一個人的家庭
    assert member("ama")[0] == "許家" and owner_name() == "ama"


def test_ownership_cannot_be_taken_or_given_to_strangers():
    mom, dad = add_user("mom", "許家", FamilyRole.PARENT), add_user("dad", "許家", FamilyRole.PARENT)
    add_user("other", "林家", FamilyRole.PARENT)
    assert dad.post("/family/hand-over", data={"member_id": member_id("dad")}).status_code == 403
    for target in (member_id("other"), "", "x"):
        assert mom.post("/family/hand-over", data={"member_id": target}).status_code == 403
    assert owner_name() == "mom"


# ==================== 離開家庭 ====================
def test_a_family_made_by_mistake_does_not_stop_joining_the_right_one():
    """ 只有自己一個人的家庭（例如建錯的）不用先刪除，打開家人的連結就能帶著單據加入 """
    mom, aunt = add_user("mom", "許家", FamilyRole.PARENT), add_user("aunt", "建錯的家", FamilyRole.PARENT)
    save(aunt)
    link = invite(mom)
    invitation = page(aunt.get(link))
    assert "不能再加入別的家庭" not in invitation and "你自己的帳本有 1 張單據" in invitation
    aunt.post(link, data={"nickname": "姑姑"})
    assert member("aunt")[0] == "許家"
    assert count(Family) == 1                           # 建錯的家收起來了
    assert len(export(mom, "invoices")) == 1            # 單據沒有不見，跟著本人加入新的家


def test_leaving_keeps_your_records_in_the_family_and_shows_you_only_your_own():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    save(mom)
    save(kid, 發票號碼="CD12345678", 已確認=True)
    assert "你存的 1 張單據會留在家裡的紀錄" in page(kid.get("/family/settings"))
    kid.post("/family/leave")
    assert sorted(row["記錄人"] for row in export(mom, "invoices")) == ["kid", "mom"]      # 已經發生的花費留在家裡
    assert [row["發票號碼"] for row in export(kid, "invoices")] == ["CD12345678"]       # 只看得到自己的


def test_suspended_member_can_leave():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    mom.post(f"/family/members/{member_id('kid')}/edit",
             data={"nickname": "kid", "relation": "son", "family_role": "child"})
    assert "離開這個家庭" in page(kid.get("/start"))
    kid.post("/family/leave")
    assert member("kid") == ("kid的家", None, FamilyRole.PARENT, "kid")      # 回到自己一個人的家庭，可以記帳
    assert kid.get("/start").location == "/user/" and kid.get("/user/").status_code == 200


def test_removing_someone_warns_about_their_records():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    save(kid)
    assert "\\u5b58\\u7684 1 \\u5f35" in page(mom.get("/family/members"))        # 存的 1 張



# ==================== 移除家人：單據留在家裡，對方只看得到自己的 ====================
def test_removed_member_records_stay_with_the_family_and_the_member_sees_only_their_own():
    from test_stats import add
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    save(mom)
    save(kid, 發票號碼="CD12345678", 已確認=True)
    old = add("kid", "2026-06-01", "300", number="NA")             # 以前的資料沒有記家庭（family_id 是 NULL）
    ids = {row["發票號碼"]: row["發票編號"] for row in export(mom, "invoices")}
    mom.post(f"/family/members/{member_id('kid')}/delete")

    # 家裡：以前的花費不會變少，家長還能修改
    assert sorted(row["記錄人"] for row in export(mom, "invoices")) == ["kid", "kid", "mom"]
    assert "300" in page(mom.get("/user/invoices"))
    assert mom.get(f"/user/invoices/{ids['CD12345678']}/edit").status_code == 200

    # 被移除的人回到自己一個人的家庭：看得到自己存過的（下載、明細），看不到也改不了家人的
    assert member("kid") == ("kid的家", None, FamilyRole.PARENT, "kid")
    assert sorted(row["發票號碼"] for row in export(kid, "invoices")) == ["CD12345678", "NA"]
    assert kid.get(f"/invoice/{ids['CD12345678']}").status_code == 200
    assert kid.get(f"/invoice/{ids['AB12345678']}").status_code == 404
    listing = page(kid.get("/user/invoices"))                           # 全部單據只列自己存過的，以前家裡的不能改
    assert "CD12345678" in listing and "AB12345678" not in listing
    assert "/edit" not in listing and "/delete" not in listing
    assert "NT$ 300" in page(kid.get("/user/?month=2026-06"))
    assert kid.get(f"/user/invoices/{old}/edit").status_code in (403, 404)
    assert kid.get(f"/user/invoices/{ids['CD12345678']}/edit").status_code in (403, 404)

    # 加入別的家庭後，以前的單據不會跟過去，也不能在那裡修改
    dad = add_user("dad", "林家", FamilyRole.PARENT)
    kid.post(invite(dad), data={"nickname": "小明"})
    assert member("kid")[0] == "林家"
    assert "CD12345678" not in page(dad.get("/user/invoices")) and "300" not in page(dad.get("/user/invoices"))
    assert kid.get(f"/user/invoices/{ids['CD12345678']}/edit").status_code in (403, 404)
    assert dad.get(f"/invoice/{ids['CD12345678']}").status_code == 404
    # 新家庭存的照常算新家庭的
    save(kid, 發票號碼="EF12345678", 已確認=True)
    assert [row["發票號碼"] for row in export(dad, "invoices")] == ["EF12345678"]
    assert "CD12345678" in page(mom.get("/user/invoices"))


def test_deleting_a_family_gives_its_records_back_to_the_people_who_saved_them(admin):  # noqa: F811
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    save(kid, 發票號碼="CD12345678", 已確認=True)
    with app.app_context():
        family_id = Family.query.filter_by(name="許家").one().id
    admin.post(f"/admin/families/{family_id}/delete")                  # 管理員刪除整個家庭
    assert member("mom") == ("mom的家", None, FamilyRole.PARENT, "mom")
    assert member("kid") == ("kid的家", None, FamilyRole.PARENT, "kid")
    assert [row["發票號碼"] for row in export(kid, "invoices")] == ["CD12345678"]
    assert export(mom, "invoices") == []
    with app.app_context():
        kid_member = FamilyMember.query.join(User).filter(User.username == "kid").one()
        assert kid_member.can_edit_record(InvoiceRecord.query.one())      # 回到自己身上，可以修改


# ==================== 選單：全部單據和花費總覽不會不見 ====================
def menu(client):
    """ (電腦版選單, 手機常用功能列) 的文字 """
    html = page(client.get("/help/"))
    navbar = html.split('id="mainMenu"', 1)[1].split("</ul>", 1)[0]
    quick = html.split('class="quick-nav"', 1)[1].split("</nav>", 1)[0]
    return navbar, quick


@pytest.mark.parametrize("role", [FamilyRole.PARENT, FamilyRole.CHILD, FamilyRole.VIEWER, None])
def test_every_signed_in_person_sees_all_records_and_monthly_spending(role):
    person = add_user("someone", "許家" if role else None, role)
    for links in menu(person):
        assert "全部單據" in links and "花費總覽" in links
        assert ("新增單據" in links) == (role != FamilyRole.VIEWER)
    assert ("我的家庭" in menu(person)[0]) == (role is None)
    assert person.get("/user/").status_code == 200 and person.get("/user/invoices").status_code == 200
    if role is None:                                       # 以前沒有家庭的帳號：第一次打開就有自己一個人的家庭
        assert member("someone") == ("someone的家", None, FamilyRole.PARENT, "someone")
        assert "家庭成員" in menu(person)[0] and "我的家庭" not in menu(person)[0]


def test_someone_without_a_family_sees_and_edits_the_records_they_saved():
    loner = add_user("loner")
    save(loner)
    listing = page(loner.get("/user/invoices?manage=1"))
    assert "AB12345678" in listing and "/edit" in listing          # 自己一個人的家庭：可以修改自己的
    assert member("loner")[0] == "loner的家"
    assert "還沒有加入家庭" not in page(loner.get("/user/"))
