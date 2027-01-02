"""使用者試用後發現的問題。執行方式：python -m pytest tests"""
from collections import defaultdict
from datetime import date

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, download, export, save  # noqa: F401
from test_account import PASSWORD, change_password, page
from test_admin import admin  # noqa: F401
from test_join import fresh_limits, invite, register  # noqa: F401
from test_ledger import edit_invoice, edit_member, form_content, invoice_id
from test_records import keep
from test_stats import add, text
from database.models.family.family_member import FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.user import User
from services import stats_service


@pytest.fixture
def mom():
    return add_user("mom", "許家", FamilyRole.PARENT)


def log_in(password=PASSWORD, name="newbie", **more):
    client = app.test_client()
    client.post("/auth/login", data={"identifier": name, "password": password, **more})
    return client


def is_logged_in(client):
    return client.get("/account").status_code == 200


# ==================== 加入家庭時的重複發票 ====================
def test_invoice_the_family_already_has_is_not_counted_twice_after_joining(mom):
    aunt = add_user("aunt")
    save(mom)
    save(aunt)
    save(aunt, 發票號碼="CD12345678", 已確認=True)
    keep(aunt, total=379, 已確認=True)                      # 沒有號碼的收據不能確定是同一張，要留著
    link = invite(mom)
    assert "移到垃圾桶" in page(aunt.get(link))
    joined = page(aunt.post(link, data={"nickname": "姑姑"}, follow_redirects=True))
    assert "你有 1 張發票家人已經存過" in joined
    assert sorted((row["發票號碼"], row["記錄人"]) for row in export(mom, "invoices")) == [
        ("AB12345678", "mom"), ("CD12345678", "姑姑"), ("NA", "姑姑")]
    assert "AB12345678" in page(aunt.get("/user/invoices/trash"))


# ==================== 改密碼後登出其他裝置 ====================
def test_changing_the_password_logs_out_every_other_device():
    here, _ = register()
    other, remembered = log_in(), log_in(remember="on")
    assert is_logged_in(other)
    change_password(here)
    remembered.delete_cookie("session")                      # 只剩「記住我」
    assert [is_logged_in(client) for client in (here, other, remembered)] == [True, False, False]
    assert is_logged_in(log_in("brand-new-pass"))


def test_remembered_device_stays_remembered_after_changing_its_password():
    register()
    here = log_in(remember="on")
    change_password(here)
    here.delete_cookie("session")
    assert is_logged_in(here)


def test_admin_changing_passwords_logs_out_that_person_but_not_the_admin(admin):  # noqa: F811
    person, _ = register()
    with app.app_context():
        users = {user.username: (user.id, user.email, user.password_hash, [role.id for role in user.roles])
                 for user in User.query.all()}
    try:
        for name in ("newbie", "admin"):
            user_id, email, _, roles = users[name]
            admin.post(f"/admin/users/{user_id}/edit", data={
                "username": name, "email": email, "password": "given-by-admin", "role_ids": roles})
        assert not is_logged_in(person) and is_logged_in(admin)
    finally:
        with app.app_context():
            User.query.filter_by(username="admin").one().password_hash = users["admin"][2]
            User.query.session.commit()


@pytest.mark.parametrize("login_id", ["", "abc", "1.wrong", "999999", "²"])
def test_broken_login_state_just_means_logged_out(login_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = login_id
    assert client.get("/account").status_code == 302


# ==================== CSV 小計等於總金額，分類和花費總覽相同 ====================
@pytest.mark.parametrize("total, items", [
    (400, [("鮮奶", 1, 360)]), (300, [("鮮奶", 1, 360)]), (360.4, [("鮮奶", 1, 100), ("衛生紙", 1, 260)]),
    (360, [("鮮奶", 1, 360)]), (90, [("鮮奶", 1, 100), ("折價券", 1, -10)]), (50, [("鮮奶", None, None)]),
    (0, [("鮮奶", 1, 30)]), (70, [("鮮奶", 1, 100), ("折價券", 1, -10)])])
def test_subtotals_add_up_to_the_total_like_the_month_page(mom, total, items):
    assert keep(mom, total=total, items=[
        {"name": name, "quantity": quantity, "price": price, "category": None} for name, quantity, price in items
    ]).status_code == 200
    rows = download(mom)
    by_category = defaultdict(float)
    for row in rows:
        by_category["折扣與差額" if row["分類"] == "折扣" else row["分類"]] += float(row["小計"] or 0)
    assert sum(by_category.values()) == pytest.approx(total)
    assert sum(float(row["發票總金額"] or 0) for row in rows) == pytest.approx(total)
    with app.app_context():
        [entry] = stats_service.read_invoices(InvoiceRecord.query.all())
        expected = stats_service.split_by_category(entry)
    assert {label: round(amount, 2) for label, amount in by_category.items() if round(amount, 2)} == expected


# ==================== 主人與已停用的家人 ====================
def test_owner_with_only_suspended_relatives_is_told_what_to_do(mom):
    add_user("kid", "許家", FamilyRole.CHILD)
    edit_member(mom, "kid", "child", active=False)
    settings = page(mom.get("/family/settings"))
    assert "其他家人都已停用" in settings and "管理家庭成員" in settings and "請先把主人交給" not in settings
    assert "其他家人都已停用" in page(mom.post("/family/leave", follow_redirects=True))


# ==================== 唯讀家人自己的舊單據 ====================
def test_viewer_corrects_only_their_own_earlier_records(mom):
    gran = add_user("gran")
    save(gran)
    link = invite(mom, "elder")
    assert "你以前存的單據還是可以修改" in page(gran.get(link))
    gran.post(link, data={"nickname": "阿嬤"})
    keep(mom, total=5)
    ids = {row["發票號碼"]: row["發票編號"] for row in export(mom, "invoices")}
    mine, other = ids["AB12345678"], ids["NA"]
    assert edit_invoice(gran, mine, 推算總金額=100).status_code == 200
    assert edit_invoice(gran, other, 推算總金額=100).status_code == 403
    assert gran.post(f"/user/invoices/{other}/delete").status_code == 403
    assert gran.post(f"/user/invoices/{mine}/delete").status_code == 302
    assert gran.post(f"/user/invoices/{mine}/restore").status_code == 302
    assert save(gran, 發票號碼="CD12345678").status_code == 403


# ==================== 兩個人同時編輯 ====================
def test_second_person_is_asked_before_replacing_the_first_change(mom):
    dad = add_user("dad", "許家", FamilyRole.PARENT)
    save(mom)
    url = f"/user/invoices/{invoice_id(mom)}/edit"
    moms, dads = form_content(mom.get(url)), form_content(dad.get(url))
    assert mom.post(url, json={**moms, "店名": "巷口麵店"}).status_code == 200
    asked = dad.post(url, json={**dads, "推算總金額": 100, "已確認": True})
    reply = asked.get_json()
    assert asked.status_code == 409 and reply["needs_confirm"] and "已經被改過" in reply["message"]
    assert form_content(mom.get(url))["店名"] == "巷口麵店"
    assert dad.post(url, json={**dads, "推算總金額": 100, "版本": reply["版本"]}).status_code == 200
    assert form_content(mom.get(url))["推算總金額"] == 100


# ==================== 年份打錯 ====================
def test_old_dates_are_saved_only_after_asking(mom):
    asked = keep(mom, day="2016-01-06").get_json()
    assert asked["needs_confirm"] and "2016 年 1 月 6 日，超過一年" in asked["message"] and asked["detail_url"] is None
    assert keep(mom, day="2025-12-31").status_code == 200
    assert keep(mom, day="2016-01-06", 已確認=True).status_code == 200
    both = keep(mom, day="2016-01-06").get_json()                          # 很久以前，又可能重複：一次問完
    assert "超過一年" in both["message"] and "同一天、同金額" in both["message"]


def test_editing_asks_only_when_the_date_becomes_old(mom):
    record = add("mom", "2016-01-06", "100")
    assert edit_invoice(mom, record, 店名="老店").status_code == 200
    assert "超過一年" in edit_invoice(mom, record, 開立日期="1998-01-06").get_json()["message"]
    assert edit_invoice(mom, record, 開立日期="1998-01-06", 已確認=True).status_code == 200


# ==================== 和上個月比較的天數 ====================
@pytest.mark.parametrize("today, previous, words", [
    (date(2026, 12, 31), "2026-11-30", "上個月 1 日到 30 日"), (date(2026, 3, 30), "2026-02-28", "上個月 1 日到 28 日"),
    (date(2026, 12, 15), "2026-11-15", "上個月 1 日到 15 日")])
def test_comparison_never_names_a_day_that_does_not_exist(mom, monkeypatch, today, previous, words):
    monkeypatch.setattr(stats_service, "today", lambda: today)
    add("mom", previous, "100")
    add("mom", today.isoformat(), "150")
    shown = mom.get("/user/").text
    assert words in shown and "多NT$50" in text(mom.get("/user/"))
