"""每個人一開始就是自己一個人的家庭；歸附到家人的家庭時才有上下的權限。執行方式：python -m pytest tests"""
import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, export, save  # noqa: F401
from test_join import count, fresh_limits, invite, member, register  # noqa: F401
from test_ledger import edit_invoice
from test_stats import add, report
from test_sheet_import_page import confirm, preview, text_of
from core.database import db
from database.data_migrations import solo_family_for_everyone
from database.models.family.family import Family
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.user import User


def family_of(record_id):
    with app.app_context():
        record = db.session.get(InvoiceRecord, record_id)
        return db.session.get(Family, record.family_id).name if record.family_id else None


def records_of(username):
    """ {發票號碼: (家庭名稱, 是否在垃圾桶)} """
    with app.app_context():
        rows = InvoiceRecord.query.join(User, User.id == InvoiceRecord.user_id).filter(User.username == username)
        return {row.invoice_num: (db.session.get(Family, row.family_id).name if row.family_id else None,
                                  row.is_deleted) for row in rows}


def member_id(username):
    with app.app_context():
        return FamilyMember.query.join(User).filter(User.username == username).one().id


def can_edit(client, record_id):
    return client.get(f"/user/invoices/{record_id}/edit").status_code == 200


def solo_user(name):
    """ 已經有自己一個人的家庭的使用者 """
    client = add_user(name)
    assert client.get("/user/").status_code == 200
    assert member(name) == (f"{name}的家", None, FamilyRole.PARENT, name)
    return client


# ==================== 註冊：自己一個人的家庭 ====================
def test_register_gives_a_family_of_your_own_with_full_rights():
    client, response = register()
    assert response.location == "/user/"
    assert member("newbie") == ("newbie的家", None, FamilyRole.PARENT, "newbie")
    with app.app_context():
        family = Family.query.one()
        assert family.owner_user_id == User.query.filter_by(username="newbie").one().id and family.is_solo
    assert save(client).status_code == 200
    assert records_of("newbie") == {"AB12345678": ("newbie的家", False)}
    with app.app_context():
        record_id = InvoiceRecord.query.one().id
    assert can_edit(client, record_id)
    assert edit_invoice(client, record_id, 推算總金額=500).status_code == 200
    with app.app_context():
        assert db.session.get(InvoiceRecord, record_id).total_amount == "500"
    assert client.get("/user/invoices").status_code == 200 and client.get("/user/?year=2026").status_code == 200


# ==================== 資料搬移 ====================
def test_migration_gives_people_without_a_family_their_own_and_runs_once():
    add_user("loner")
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    add_user("kid", "許家", FamilyRole.CHILD)
    loose = add("loner", "2026-03-01", "120")                 # 以前沒有家庭時存的（family_id 是 NULL）
    with app.app_context():
        xu = Family.query.filter_by(name="許家").one().id
    elsewhere = add("loner", "2026-02-01", "80", family_id=xu)   # 以前在別的家庭存的，留在那裡
    kids = add("kid", "2026-03-02", "50")

    for _ in range(2):                                          # 跑兩次結果一樣
        with app.app_context():
            solo_family_for_everyone()
            db.session.commit()
        assert count(Family) == 3 and count(FamilyMember) == 4   # 許家、loner的家、admin的家
        assert member("admin")[0] == "admin的家"
        assert member("loner") == ("loner的家", None, FamilyRole.PARENT, "loner")
        assert family_of(loose) == "loner的家"
        assert family_of(elsewhere) == "許家"
        assert family_of(kids) is None and member("kid")[0] == "許家"   # 已經有家庭的人不動
    assert sorted(row["發票總金額"] for row in export(mom, "invoices")) == ["50", "80"]   # 許家的不變


# ==================== 歸附：打開家人的邀請連結 ====================
@pytest.mark.parametrize("relation, role", [("son", FamilyRole.CHILD), ("spouse", FamilyRole.PARENT)])
def test_solo_person_joins_a_family_and_brings_their_records(relation, role):
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    add_user("dad", "許家", FamilyRole.PARENT)
    save(mom)                                                   # AB12345678
    newcomer = solo_user("amy")
    save(newcomer)                                              # 同一張發票，加入後放進垃圾桶
    save(newcomer, 發票號碼="CD12345678", 已確認=True)
    with app.app_context():
        mine = {r.invoice_num: r.id for r in InvoiceRecord.query.join(User, User.id == InvoiceRecord.user_id)
                .filter(User.username == "amy")}
        moms = InvoiceRecord.query.join(User, User.id == InvoiceRecord.user_id).filter(User.username == "mom").one().id
    link = invite(mom, relation)
    assert "你自己的帳本有 2 張單據" in newcomer.get(link).text
    joined = newcomer.post(link, data={"nickname": "小美"}, follow_redirects=True)
    assert "1 張發票家人已經存過" in joined.text

    assert member("amy") == ("許家", relation, role, "小美")
    with app.app_context():
        assert not Family.query.filter_by(name="amy的家").first()   # 自己一個人的家庭收起來了
    assert count(Family) == 1
    assert records_of("amy") == {"AB12345678": (None, True), "CD12345678": (None, False)}
    # 帶來的單據算進新家庭，同一張發票不重複
    assert sorted(row["發票號碼"] for row in export(mom, "invoices")) == ["AB12345678", "CD12345678"]
    assert "CD12345678" in mom.get("/user/invoices").text

    # 小孩只能改自己的；配偶（家長）全家的都能改
    assert can_edit(newcomer, mine["CD12345678"])
    assert can_edit(newcomer, moms) is (role == FamilyRole.PARENT)
    assert can_edit(mom, mine["CD12345678"])


def test_member_of_a_two_person_family_cannot_use_a_link():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    dad, sis = add_user("dad", "林家", FamilyRole.PARENT), add_user("sis", "林家", FamilyRole.CHILD)
    link = invite(mom)
    for client in (dad, sis):
        assert "不能再加入別的家庭" in client.get(link).text
        assert "不能再加入別的家庭" in client.post(link, data={"nickname": "x"}).text
    assert member("dad")[0] == member("sis")[0] == "林家" and count(Family) == 2
    assert app.test_client().get(link).status_code == 200      # 連結沒有用掉


def test_own_solo_family_link_cannot_be_used_by_yourself():
    amy = solo_user("amy")
    link = invite(amy)
    assert "不能再加入別的家庭" in amy.post(link, data={"nickname": "x"}).text
    assert member("amy") == ("amy的家", None, FamilyRole.PARENT, "amy")


# ==================== 離開、被移除：回到自己一個人的家庭 ====================
@pytest.mark.parametrize("how", ["leave", "removed"])
def test_leaving_or_removal_gives_a_new_solo_family(how):
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    save(mom)
    save(kid, 發票號碼="CD12345678", 已確認=True, 開立日期="2026-01-06")
    with app.app_context():
        kids = InvoiceRecord.query.filter_by(invoice_num="CD12345678").one().id
    before = report("2026-01").total
    if how == "leave":
        assert kid.post("/family/leave").location == "/start"
    else:
        mom.post(f"/family/members/{member_id('kid')}/delete")
    assert member("kid") == ("kid的家", None, FamilyRole.PARENT, "kid")
    assert count(Family) == 2

    # 舊家庭：花費不變，單據還在
    assert report("2026-01").total == before
    assert sorted(row["記錄人"] for row in export(mom, "invoices")) == ["kid", "mom"]
    assert family_of(kids) == "許家" and can_edit(mom, kids)

    # 自己：看得到以前存的（不能改），看不到家人的；新存的可以改
    listing = kid.get("/user/invoices").text
    assert "CD12345678" in listing and "AB12345678" not in listing
    assert not can_edit(kid, kids)
    assert save(kid, 發票號碼="EF12345678", 已確認=True).status_code == 200
    with app.app_context():
        new = InvoiceRecord.query.filter_by(invoice_num="EF12345678").one()
        new_id, new_family = new.id, new.family_id
    assert can_edit(kid, new_id)
    assert "EF12345678" not in mom.get("/user/invoices").text
    with app.app_context():
        assert db.session.get(Family, new_family).name == "kid的家"


def test_a_solo_family_cannot_be_left():
    amy = solo_user("amy")
    reply = amy.post("/family/leave", follow_redirects=True)
    assert "這是你自己的家庭，不能離開" in reply.text
    assert member("amy") == ("amy的家", None, FamilyRole.PARENT, "amy") and count(Family) == 1


# ==================== 匯入：有自己的家庭前後匯入同一份，不會重複 ====================
def test_importing_the_same_sheet_before_and_after_getting_a_solo_family_does_not_duplicate():
    amy = add_user("amy")                                      # 以前沒有家庭的帳號
    with app.app_context():
        assert not FamilyMember.query.count()
    page = preview(amy).text
    assert "可以匯入 8 筆" in page
    confirm(amy, page)
    with app.app_context():
        assert InvoiceRecord.query.count() == 8
        assert {r.family_id for r in InvoiceRecord.query} == {None}    # 匯入編號記在帳號上
    assert amy.get("/user/").status_code == 200                 # 現在有自己一個人的家庭，單據記進去
    assert member("amy")[0] == "amy的家"
    assert set(family for family, _ in records_of("amy").values()) == {"amy的家"}

    again = preview(amy).text
    assert "可以匯入0筆" in text_of(again) and "網站上已經有了，會略過：8筆" in text_of(again)
    confirm(amy, again)
    with app.app_context():
        assert InvoiceRecord.query.count() == 8
