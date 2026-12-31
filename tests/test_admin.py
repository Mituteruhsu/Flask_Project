"""管理後台帳號測試。執行方式：python -m pytest tests"""
import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, save  # noqa: F401
from database.models.RBAC.role import Role
from database.models.user import User
from database.services.CRUD.services import family_service, user_service


@pytest.fixture
def admin():
    client = app.test_client()
    response = client.post("/auth/login", data={"identifier": "admin", "password": "admin123"})
    assert response.headers["Location"].endswith("/dashboard/")
    return client


def user_form(**changes):
    with app.app_context():
        role = Role.query.filter_by(name="child").one().id
    return {"username": "newbie", "email": "newbie@example.com", "password": "pw123456",
            "role_ids": [role], **changes}


def usernames():
    with app.app_context():
        return [user.username for user in User.query.all()]


def test_new_user_needs_a_password(admin):
    page = admin.post("/admin/users/create", data=user_form(password="")).get_data(as_text=True)
    assert "請設定密碼" in page
    assert "newbie" not in usernames()


def test_new_user_can_log_in_with_the_given_password(admin):
    assert admin.post("/admin/users/create", data=user_form()).status_code == 302
    login = app.test_client().post("/auth/login", data={"identifier": "newbie", "password": "pw123456"})
    assert login.status_code == 302


@pytest.mark.parametrize("changes, message", [
    ({"username": "admin"}, "這個帳號已經有人使用"),
    ({"email": "taken@example.com"}, "這個Email已經有人使用")])
def test_duplicate_account_is_explained(admin, changes, message):
    admin.post("/admin/users/create", data=user_form(username="first", email="taken@example.com"))
    response = admin.post("/admin/users/create", data=user_form(**changes))
    assert response.status_code == 200
    assert message in response.get_data(as_text=True)
    assert "newbie" not in usernames()


def test_editing_a_user_can_keep_its_own_name_but_not_take_another(admin):
    admin.post("/admin/users/create", data=user_form())
    with app.app_context():
        user_id = User.query.filter_by(username="newbie").one().id
    url = f"/admin/users/{user_id}/edit"
    assert admin.post(url, data=user_form(password="")).status_code == 302
    assert "這個帳號已經有人使用" in admin.post(url, data=user_form(username="admin")).get_data(as_text=True)


def test_deleting_a_user_never_loses_family_records(admin):
    for name in ("unused", "parent"):
        admin.post("/admin/users/create", data=user_form(username=name, email=f"{name}@example.com"))
    with app.app_context():
        ids = {user.username: user.id for user in User.query.all()}
        family_service.create_with_owner("測試家庭", user_service.get_by_id(ids["parent"]))

    page = admin.post(f"/admin/users/{ids['parent']}/delete", follow_redirects=True)
    assert "請先移出家庭或刪除家庭" in page.get_data(as_text=True)
    page = admin.post(f"/admin/users/{ids['unused']}/delete", follow_redirects=True)
    assert "已刪除使用者「unused」" in page.get_data(as_text=True)
    assert "parent" in usernames() and "unused" not in usernames()


def test_user_with_invoices_cannot_be_deleted(admin):
    admin.post("/admin/users/create", data=user_form())
    client = app.test_client()
    client.post("/auth/login", data={"identifier": "newbie", "password": "pw123456"})
    saved = client.post("/invoice/api/save_invoice", json={
        "單據種類": "invoice", "發票號碼": "AB12345678", "開立日期": "2026-01-06", "推算總金額": "100"})
    assert saved.get_json()["success"]
    with app.app_context():
        user_id = User.query.filter_by(username="newbie").one().id
    page = admin.post(f"/admin/users/{user_id}/delete", follow_redirects=True)
    assert "存過單據，不能刪除" in page.get_data(as_text=True)
    assert "newbie" in usernames()


def test_database_viewer_hides_password_hashes(admin):
    page = admin.get("/admin/?table=users").get_data(as_text=True)
    assert "admin@" in page
    assert "password_hash" not in page and "google_credentials" not in page
    with app.app_context():
        assert User.query.filter_by(username="admin").one().password_hash not in page


def test_menu_names_the_admin_area(admin):
    assert "管理後台" in admin.get("/admin/").get_data(as_text=True)
