"""誰付的錢。執行方式：python -m pytest tests"""
import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, download  # noqa: F401
from test_admin import admin, usernames  # noqa: F401
from test_ledger import edit_invoice, edit_member, form_content
from test_records import keep
from test_stats import add, report, search, text, user_id
from core.database import db
from database.models.family.family_member import FamilyRole
from database.models.invoice import InvoiceRecord


@pytest.fixture
def mom():
    return add_user("mom", "許家", FamilyRole.PARENT)


@pytest.fixture
def dad(mom):
    return add_user("dad", "許家", FamilyRole.PARENT)


def test_payer_is_shown_everywhere_and_counted_in_the_month(mom, dad):
    url = keep(mom, day="2026-12-01", total=300, 付款人=str(user_id("dad"))).get_json()["detail_url"]
    keep(mom, day="2026-12-02", total=100)                       # 沒有選，就是記錄的人
    assert "付款人dad記錄人mom" in text(mom.get(url))
    page = text(mom.get("/user/?month=2026-12"))
    assert "誰付了多少dadNT$300momNT$100合計NT$400" in page and "dadmom記的" in page
    assert [(row["付款人"], row["記錄人"]) for row in download(mom)] == [("mom", "mom"), ("dad", "mom")]
    assert [row["發票總金額"] for row in download(mom, payer=user_id("dad"))] == ["300"]
    assert "找到1張單據，合計NT$300" in text(mom.get(f"/user/invoices?payer={user_id('dad')}"))
    assert search(payer=str(user_id("dad")), member=str(user_id("dad")))[1] == []


def test_older_records_count_as_paid_by_the_recorder_until_corrected(mom, dad):
    record = add("mom", "2026-12-01", "50")
    assert report("2026-12").payers == [(user_id("mom"), 50)]
    assert form_content(dad.get(f"/user/invoices/{record}/edit"))["付款人"] == user_id("mom")
    assert edit_invoice(dad, record, 店名="麵店").status_code == 200
    assert report("2026-12").payers == [(user_id("mom"), 50)]     # 別人修改其他欄位，付款人不會變成他
    assert edit_invoice(dad, record, 付款人=user_id("dad")).status_code == 200
    assert report("2026-12").payers == [(user_id("dad"), 50)]


def test_payer_must_be_someone_in_the_family(mom, dad):
    add_user("other", "林家", FamilyRole.PARENT)
    for wrong in (user_id("other"), 999999, "x", "²"):
        refused = keep(mom, 付款人=wrong)
        assert refused.status_code == 400 and "付款人不在家庭裡" in refused.get_json()["message"]
    alone = add_user("alone")
    assert keep(alone, 付款人=user_id("mom")).status_code == 400 and keep(alone).status_code == 200


def test_payer_is_asked_only_when_there_is_a_choice(mom):
    field = 'data-field="付款人"'
    assert field not in mom.get("/invoice/upload").text
    add_user("gran", "許家", FamilyRole.VIEWER)
    page = mom.get("/invoice/upload").text
    assert field in page and "mom（你）" in page and ">gran<" in page   # 不能記帳的長輩也可能付錢
    edit_member(mom, "gran", "viewer", active=False)
    assert field not in mom.get("/invoice/upload").text


def test_payer_who_left_stays_recorded_without_showing_the_account(mom, dad):
    record = keep(mom, day="2026-12-01", total=300, 付款人=user_id("dad")).get_json()["detail_url"].rsplit("/", 1)[1]
    dad.post("/family/leave")
    for url in ("/user/?month=2026-12", f"/invoice/{record}", f"/user/invoices?payer={user_id('dad')}"):
        page = text(mom.get(url))
        assert "以前的家人" in page and "dad" not in page, url
    assert download(mom)[0]["付款人"] == "以前的家人"
    assert edit_invoice(mom, record, 店名="麵店").status_code == 200
    with app.app_context():
        assert db.session.get(InvoiceRecord, int(record)).payer_user_id == user_id("dad")


def test_account_named_as_payer_cannot_be_deleted(mom, dad, admin):  # noqa: F811
    keep(mom, 付款人=user_id("dad"))
    dad.post("/family/leave")
    reply = admin.post(f"/admin/users/{user_id('dad')}/delete", follow_redirects=True)
    assert "有單據的付款人是「dad」" in reply.text
    assert "dad" in usernames()
