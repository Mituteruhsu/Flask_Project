"""家庭帳本測試。執行方式：python -m pytest tests"""
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, export, save  # noqa: F401
from core.database import db
from core.secret_key import load_secret_key
from database.models.family.family import Family
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.user import User

PROJECT = Path(__file__).resolve().parent.parent


# ==================== 資料安全 ====================
OLD_USERS = """CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(100) NOT NULL UNIQUE,
    email VARCHAR(120) NOT NULL UNIQUE, password_hash VARCHAR(200))"""
OLD_INVOICES = """CREATE TABLE invoice_records (id INTEGER PRIMARY KEY, invoice_num VARCHAR(50) NOT NULL,
    invoice_date VARCHAR(20), total_amount VARCHAR(50), user_id INTEGER NOT NULL)"""


def start_app(database, code="import run"):
    """在獨立程序啟動真正的 app，模擬重新啟動"""
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{database}", "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-c", code], cwd=PROJECT, env=env,
                          capture_output=True, text=True, encoding="utf-8")


def query(database, sql):
    connection = sqlite3.connect(database)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def old_database(path, *statements):
    connection = sqlite3.connect(path)
    for statement in statements:
        connection.execute(statement)
    connection.commit()
    connection.close()
    return path


def test_restart_with_an_older_schema_keeps_every_row(tmp_path):
    database = old_database(
        tmp_path / "old.db", OLD_USERS, OLD_INVOICES,
        "INSERT INTO users VALUES (7, 'mom', 'mom@example.com', 'hash')",
        "INSERT INTO users VALUES (8, 'dad', 'dad@example.com', 'hash')",
        "INSERT INTO invoice_records VALUES (1, 'AB12345678', '2026-01-06', '379', 7)",
        "INSERT INTO invoice_records VALUES (2, 'CD12345678', '2026-01-07', '55', 8)")
    # 透過 app 讀取，確認舊資料仍然看得到（is_deleted 不能是空值）；連續啟動兩次結果相同
    code = ("import run\nfrom database.services.CRUD.services import invoice_service\n"
            "with run.app.app_context():\n"
            "    print('FOUND', [i.invoice_num for i in invoice_service.get_visible_invoices(7)])")
    for _ in range(2):
        result = start_app(database, code)
        assert result.returncode == 0, result.stderr
        assert "FOUND ['AB12345678']" in result.stdout

    assert query(database, "SELECT id, invoice_num, total_amount, user_id, is_deleted, method, "
                           "document_kind, items_json, category FROM invoice_records ORDER BY id") == [
        (1, "AB12345678", "379", 7, 0, "QR Code", "invoice", None, None),
        (2, "CD12345678", "55", 8, 0, "QR Code", "invoice", None, None)]
    assert query(database, "SELECT username, password_hash FROM users WHERE id IN (7, 8) ORDER BY id") == [
        ("mom", "hash"), ("dad", "hash")]
    # 缺少的資料表已建立；以前的帳號各有自己一個人的家庭，舊單據記在那裡
    assert query(database, "SELECT f.name, m.user_id, m.family_role FROM families f "
                           "JOIN family_members m ON m.family_id = f.id ORDER BY m.user_id") == [
        ("mom的家", 7, "PARENT"), ("dad的家", 8, "PARENT")]
    assert query(database, "SELECT r.id, f.name FROM invoice_records r JOIN families f ON f.id = r.family_id "
                           "ORDER BY r.id") == [(1, "mom的家"), (2, "dad的家")]
    # 補上的 google_id 仍然不可重複
    connection = sqlite3.connect(database)
    connection.execute("UPDATE users SET google_id = 'same' WHERE id = 7")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE users SET google_id = 'same' WHERE id = 8")
    connection.close()


def test_startup_stops_when_a_column_cannot_be_added_safely(tmp_path):
    # invoice_num 不可為空又沒有預設值，無法替既有發票編造內容
    database = old_database(
        tmp_path / "old.db", OLD_USERS,
        "CREATE TABLE invoice_records (id INTEGER PRIMARY KEY, total_amount VARCHAR(50), user_id INTEGER NOT NULL)",
        "INSERT INTO invoice_records VALUES (1, '379', 7)")
    before = query(database, "SELECT name, sql FROM sqlite_master")
    result = start_app(database)
    assert result.returncode != 0
    assert "資料庫無法安全升級" in result.stderr and "invoice_records.invoice_num" in result.stderr
    assert query(database, "SELECT * FROM invoice_records") == [(1, "379", 7)]
    assert query(database, "SELECT name, sql FROM sqlite_master") == before


def test_failed_upgrade_is_rolled_back_completely(tmp_path):
    # 索引名稱已被占用，升級做到一半才會失敗
    database = old_database(
        tmp_path / "old.db", OLD_USERS, "CREATE INDEX uq_users_google_id ON users (email)",
        "INSERT INTO users VALUES (7, 'mom', 'mom@example.com', 'hash')")
    before = query(database, "SELECT name, sql FROM sqlite_master")
    result = start_app(database)
    assert result.returncode != 0 and "資料庫無法安全升級" in result.stderr
    assert query(database, "SELECT name, sql FROM sqlite_master") == before
    assert query(database, "SELECT * FROM users") == [(7, "mom", "mom@example.com", "hash")]


# ==================== 登入狀態 ====================
def test_login_survives_a_restart(tmp_path):
    login = ("import run\nc = run.app.test_client()\nrun.app.config['WTF_CSRF_ENABLED'] = False\n"
             "c.post('/auth/login', data={'identifier': 'admin', 'password': 'admin123'})\n"
             "print('COOKIE', c.get_cookie('session').value)")
    cookie = start_app(tmp_path / "app.db", login).stdout.split("COOKIE ")[1].strip()
    after = ("import run\nc = run.app.test_client()\n"
             f"c.set_cookie('session', {cookie!r})\nprint('STATUS', c.get('/admin/').status_code)")
    assert "STATUS 200" in start_app(tmp_path / "app.db", after).stdout


def test_secret_key_source(tmp_path, monkeypatch):
    path = str(tmp_path / ".secret_key")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    generated = load_secret_key(path)
    assert len(generated) >= 32 and load_secret_key(path) == generated
    monkeypatch.setenv("SECRET_KEY", "from-environment")
    assert load_secret_key(path) == "from-environment"


def test_secret_key_file_is_ignored_by_git():
    assert subprocess.run(["git", "check-ignore", "-q", ".secret_key"], cwd=PROJECT).returncode == 0


# ==================== 家庭成員 ====================
KEEP_ONE_PARENT = "家庭至少要有一位啟用中的家長"


def login_admin():
    with app.app_context():
        login_id = User.query.filter_by(username="admin").one().get_id()
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = login_id
    return client


def members(family):
    """{暱稱: (身份, 是否啟用)}"""
    with app.app_context():
        rows = FamilyMember.query.join(Family).filter(Family.name == family).all()
        return {row.nickname: (row.family_role, row.is_active) for row in rows}


def member_id(name):
    with app.app_context():
        return FamilyMember.query.join(User).filter(User.username == name).one().id


def edit_member(client, name, role, active=True):
    data = {"nickname": name, "relation": "", "family_role": role, **({"is_active": "y"} if active else {})}
    return client.post(f"/family/members/{member_id(name)}/edit", data=data, follow_redirects=True)


def test_admin_becomes_first_parent_of_a_new_family():
    admin = login_admin()
    admin.post("/admin/families/create", data={"name": "許家", "plan_id": 0})
    assert members("許家") == {"admin": (FamilyRole.PARENT, True)}
    assert admin.get("/family/members").status_code == 200
    assert "我的家庭帳本" in admin.get("/admin/").text


def test_admin_can_create_a_family_for_another_user():
    admin, mom = login_admin(), add_user("mom")
    admin.post("/admin/families/create", data={"name": "許家", "plan_id": 0, "owner_identifier": "mom@example.com"})
    assert members("許家") == {"mom": (FamilyRole.PARENT, True)}
    assert mom.get("/dashboard/").location == "/user/"
    # 只有自己一個人的家庭：改成管理員建立的新家庭，單據跟著過去
    amy = add_user("amy")
    amy.get("/user/")                                                   # 拿到自己一個人的家庭
    assert members("amy的家") == {"amy": (FamilyRole.PARENT, True)}
    admin.post("/admin/families/create", data={"name": "王家", "plan_id": 0, "owner_identifier": "amy"})
    assert members("王家") == {"amy": (FamilyRole.PARENT, True)} and members("amy的家") == {}
    add_user("dad", "許家", FamilyRole.PARENT)                           # 許家有兩個人了
    for owner, message in (("mom", "已屬於其他家庭"), ("nobody", "找不到這位使用者")):
        page = admin.post("/admin/families/create", data={"name": "林家", "plan_id": 0, "owner_identifier": owner})
        assert message in page.text
    assert members("林家") == {}


def test_owner_always_stays_an_active_parent():
    mom, _ = add_user("mom", "許家", FamilyRole.PARENT), add_user("dad", "許家", FamilyRole.PARENT)
    for role, active in (("child", True), ("parent", False)):
        assert "主人必須是啟用中的家長" in edit_member(mom, "mom", role, active).text
    mom.post(f"/family/members/{member_id('mom')}/delete")
    assert members("許家")["mom"] == (FamilyRole.PARENT, True)


def test_parents_manage_a_family_whose_owner_is_not_a_member():
    """管理員以前建立的家庭，主人可能不在成員裡；不能讓這種家庭沒有人能管理"""
    dad = add_user("dad", "許家", FamilyRole.PARENT)
    with app.app_context():
        Family.query.filter_by(name="許家").one().owner_user_id = User.query.filter_by(username="admin").one().id
        db.session.commit()
    assert dad.get("/family/invite").status_code == 200
    assert KEEP_ONE_PARENT in edit_member(dad, "dad", "child").text


def test_owner_edits_and_removes_a_member():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    page = mom.get("/family/members").text
    url = f"/family/members/{member_id('kid')}"
    assert "/family/invite" in page and f"{url}/edit" in page
    assert 'value="child" selected' in mom.get(f"{url}/edit").text.replace('selected value="child"', 'value="child" selected')
    edit_member(mom, "kid", "viewer")
    assert members("許家")["kid"] == (FamilyRole.VIEWER, True)
    assert "移出家庭" in mom.post(f"{url}/delete", follow_redirects=True).text
    assert list(members("許家")) == ["mom"]
    assert kid.get("/user/").status_code == 200                        # 回到自己一個人的家庭
    assert members("kid的家") == {"kid": (FamilyRole.PARENT, True)}


@pytest.mark.parametrize("family, role", [
    ("許家", FamilyRole.PARENT), ("許家", FamilyRole.CHILD), ("許家", FamilyRole.VIEWER), ("林家", FamilyRole.PARENT)])
def test_only_the_owner_manages_members(family, role):
    add_user("mom", "許家", FamilyRole.PARENT)
    add_user("kid", "許家", FamilyRole.CHILD)
    actor = add_user("actor", family, role)
    url = f"/family/members/{member_id('kid')}"
    assert actor.get(f"{url}/edit").status_code == 403
    assert edit_member(actor, "kid", "parent").status_code == 403
    assert actor.post(f"{url}/delete").status_code == 403
    if family == "許家":
        assert actor.get("/family/invite").status_code == 403
        assert actor.post("/family/invite", data={"relation": "son"}).status_code == 403
        assert "/family/invite" not in actor.get("/family/members").text
    assert members("許家")["kid"] == (FamilyRole.CHILD, True)


# ==================== 編輯發票 ====================
def invoice_id(client):
    return export(client, "invoices")[0]["發票編號"]


def form_content(page):
    """編輯頁交給表單的內容"""
    return json.loads(re.search(r'id="recordData">(.*?)</script>', page.text, re.S).group(1))


def edit_invoice(client, record_id, next_page="", **changes):
    """打開編輯頁、改幾個欄位再送出；打不開的人直接送出"""
    url = f"/user/invoices/{record_id}/edit"
    page = client.get(url)
    content = form_content(page) if page.status_code == 200 else {
        "單據種類": "invoice", "發票號碼": "AB12345678", "開立日期": "2026-01-06", "推算總金額": 379}
    return client.post(url, query_string={"next": next_page}, json={**content, **changes})


def test_invoice_edit_uses_the_same_format_as_saving():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    save(mom)
    record = invoice_id(mom)
    assert f"/user/invoices/{record}/edit" in mom.get("/user/invoices?manage=1").text     # 按「整理」才放編輯
    assert form_content(mom.get(f"/user/invoices/{record}/edit"))["發票號碼"] == "AB12345678"
    reply = edit_invoice(mom, record, 發票號碼="cd-87654321", 開立日期="115/2/3", 推算總金額="NT$ 1,250").get_json()
    assert "單據已更新" in mom.get(reply["redirect"]).text
    [row] = export(mom, "invoices")
    assert (row["發票號碼"], row["日期"], row["發票總金額"]) == ("CD87654321", "2026-02-03", "1250")
    assert len(export(mom, "items")) == 2       # 品項資料不受影響


@pytest.mark.parametrize("field, value, message", [
    ("單據種類", None, "請選擇單據種類"), ("發票號碼", "A" * 51, "最多 50 個字"),
    ("開立日期", "", "請填寫日期和總金額"), ("開立日期", "2026-13-40", "日期看不懂"),
    ("推算總金額", None, "請填寫日期和總金額"), ("推算總金額", "很多", "總金額必須是數字")])
def test_invalid_invoice_edit_changes_nothing(field, value, message):
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    save(mom)
    before = export(mom, "invoices")
    refused = edit_invoice(mom, invoice_id(mom), **{field: value})
    assert refused.status_code == 400 and message in refused.get_json()["message"]
    assert export(mom, "invoices") == before


def test_invoice_cannot_be_edited_into_a_duplicate_of_its_owner():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    save(kid)
    save(kid, 發票號碼="CD12345678")
    record = next(row["發票編號"] for row in export(kid, "invoices") if row["發票號碼"] == "CD12345678")
    refused = edit_invoice(mom, record, 發票號碼="AB12345678")
    assert refused.status_code == 409 and "號碼與日期相同" in refused.get_json()["message"]
    assert sorted(row["發票號碼"] for row in export(kid, "invoices")) == ["AB12345678", "CD12345678"]


@pytest.mark.parametrize("family, role, status", [
    ("許家", FamilyRole.PARENT, 200), ("許家", FamilyRole.CHILD, 403),
    ("許家", FamilyRole.VIEWER, 403), ("林家", FamilyRole.PARENT, 403)])
def test_who_can_change_an_invoice(family, role, status):
    kid, actor = add_user("kid", "許家", FamilyRole.CHILD), add_user("actor", family, role)
    save(kid)
    record = invoice_id(kid)
    assert actor.get(f"/user/invoices/{record}/edit").status_code == status
    assert (f"/user/invoices/{record}/edit" in actor.get("/user/invoices?manage=1").text) is (status == 200)
    assert edit_invoice(actor, record, 推算總金額=1).status_code == status
    assert export(kid, "invoices")[0]["發票總金額"] == ("1" if status == 200 else "379")
    assert edit_invoice(kid, record, 推算總金額=2).status_code == 200
    if status == 403:
        assert actor.post(f"/user/invoices/{record}/delete").status_code == 403
        kid.post(f"/user/invoices/{record}/delete")
        assert actor.post(f"/user/invoices/{record}/restore").status_code == 403
        assert export(kid, "invoices") == []


def test_deleted_invoice_must_be_restored_before_editing():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    save(mom)
    record = invoice_id(mom)
    mom.post(f"/user/invoices/{record}/delete")
    assert edit_invoice(mom, record, 推算總金額=1).status_code == 404


def test_old_history_endpoint_is_gone():
    assert app.test_client().get("/invoice/history").status_code == 404


# ==================== 登入後導向 ====================
def login_with_next(target):
    return app.test_client().post("/auth/login", query_string={"next": target},
                                  data={"identifier": "admin", "password": "admin123"}).location


@pytest.mark.parametrize("target", ["/user/invoices/trash", "/admin/?table=users"])
def test_login_returns_to_a_local_page(target):
    assert login_with_next(target) == target


@pytest.mark.parametrize("target", [
    "https://evil.example/", "//evil.example/", "/\\evil.example/", "\\\\evil.example/", "/\t/evil.example/",
    "/\n/evil.example/", " //evil.example/", "javascript:alert(1)", "evil.example", ""])
def test_login_never_redirects_to_another_site(target):
    assert login_with_next(target) == "/dashboard/"


def test_login_form_returns_to_the_page_that_required_login():
    page = app.test_client().get("/auth/login?next=/invoice/upload").get_data(as_text=True)
    assert 'action="/auth/login?next=/invoice/upload"' in page or 'action="/auth/login?next=%2Finvoice%2Fupload"' in page


def test_the_same_invoice_is_counted_once_per_family():
    mom, dad = add_user("mom", "王家", FamilyRole.PARENT), add_user("dad", "王家", FamilyRole.PARENT)
    neighbour, solo = add_user("neighbour", "李家", FamilyRole.PARENT), add_user("solo")
    assert save(mom).status_code == 200
    refused = save(dad)
    assert refused.status_code == 409 and "家人已經存過" in refused.get_json()["message"]
    assert "這張發票已經存過了" in save(mom).get_json()["message"]
    # 別的家庭、沒有家庭的人不受影響
    assert save(neighbour).status_code == 200 and save(solo).status_code == 200


def test_restoring_from_trash_does_not_create_a_second_copy():
    mom, dad = add_user("mom", "王家", FamilyRole.PARENT), add_user("dad", "王家", FamilyRole.PARENT)
    deleted = save(mom).get_json()["detail_url"].rsplit("/", 1)[1]
    mom.post(f"/user/invoices/{deleted}/delete")
    kept = save(dad).get_json()["detail_url"].rsplit("/", 1)[1]
    page = mom.post(f"/user/invoices/{deleted}/restore", follow_redirects=True).get_data(as_text=True)
    assert "不能再復原" in page and len(export(mom, "invoices")) == 1
    mom.post(f"/user/invoices/{kept}/delete")
    assert "單據已復原" in mom.post(f"/user/invoices/{deleted}/restore", follow_redirects=True).get_data(as_text=True)


def test_invoice_list_links_to_the_detail_page():
    mom = add_user("mom", "王家", FamilyRole.PARENT)
    url = save(mom).get_json()["detail_url"]
    for page in ("/user/", "/user/invoices"):
        assert f'href="{url}?next={page}?"' in mom.get(page).get_data(as_text=True)      # 看完可以回到同一頁
    assert mom.get(url).status_code == 200
