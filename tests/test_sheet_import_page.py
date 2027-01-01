"""從試算表匯入的頁面。內容皆為虛構。執行方式：python -m pytest tests"""
import io
import json
import re
from datetime import datetime

import pytest
from openpyxl import Workbook

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database  # noqa: F401
from test_records import utc_host  # noqa: F401
from test_stats import text
from test_ledger import edit_invoice
from core.database import db
from database.models.family.family_member import FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.payment_card import PaymentCard
from database.sync import DatabaseSync

HEADER = "Timestamp,日期,發票號碼,分類,分類小項,付費方式,交易內容, 金額 , $ 0.00 ,,"
LINES = [
    '2026/03/09 08:10:36,2026/03/03,NA,住(租金/房貸),管理費,現金,03月虛構社區-管理費," $ 1,000.00 ",,,',
    "2026/02/01 10:00:00,2026/01/31,AB-12345678,飲食,菜錢,刷卡-2447富邦,虛構超市, $ 88.00 ,,,",
    "2026/02/02 10:00:00,2026/02/01,NA,醫藥/衛生,小孩,刷卡-7607,虛構診所, $ 200.00 ,,,",
    "2026/02/02 11:00:00,2026/02/01,NA,生活物品,網購取件-7-11,現金,全家取件, $ 58.00 ,,,",
    '2026/08/01 11:53:10,2026/07/31,NA,教育(學費),小孩,現金,虛構游泳課-退款," $ (6,480.00)",,,',
    "2026/09/17 10:19:08,2029/09/07,NA,醫藥/衛生,父母,現金,虛構醫院, $ 300.00 ,,,",
    "2026/01/02 10:00:00,2026/01/01,NA,行(交通費/油錢),停車費,現金,虛構停車場, $ 30.00 ,,,",
    "2026/01/02 10:00:20,2026/01/01,NA,行(交通費/油錢),停車費,現金,虛構停車場, $ 30.00 ,,,",
]
CSV = ("\n".join([HEADER, *LINES]) + "\n").encode("utf-8-sig")


@pytest.fixture
def mom():
    return add_user("mom", "許家", FamilyRole.PARENT)


def preview(client, content=CSV, name="家庭記帳.csv"):
    return client.post("/account/import", data={"step": "preview", "file": (io.BytesIO(content), name)},
                       content_type="multipart/form-data")


def content_of(page):
    """預覽頁裡要送回來的內容"""
    import html
    return html.unescape(re.search(r'<textarea name="content" hidden>(.*?)</textarea>', page, re.S).group(1))


def confirm(client, page, **decisions):
    data = {"step": "confirm", "content": content_of(page), **{f"row-{row}": value for row, value in decisions.items()}}
    return client.post("/account/import", data=data, content_type="multipart/form-data")


def records():
    with app.app_context():
        return {r.shop_name: r for r in db.session.query(InvoiceRecord).order_by(InvoiceRecord.id)}


def test_preview_writes_nothing_and_confirm_writes_everything(mom):
    page = preview(mom).text
    assert "可以匯入 8 筆" in page and not records()
    assert "年份改成填寫那年（2026）" in page                       # 2029 的日期預設改成填寫那年
    done = text(confirm(mom, page))
    assert "已匯入8筆" in done
    saved = records()
    assert saved["虛構醫院"].invoice_date == "2026-09-07"
    assert saved["虛構診所"].for_whom == "小孩" and saved["虛構診所"].items_json == "[]"
    assert saved["虛構診所"].category == "MEDICAL" and saved["虛構診所"].payment_method == "刷卡-7607"
    assert json.loads(saved["全家取件"].tags) == ["網購取件-全家"]       # 交易內容寫全家，以內容為準
    assert saved["虛構游泳課-退款"].total_amount == "-6480"
    assert saved["03月虛構社區-管理費"].sub_category == "管理費" and saved["03月虛構社區-管理費"].items_json == "[]"
    assert saved["虛構超市"].document_kind == "invoice" and saved["虛構超市"].invoice_num == "AB12345678"
    with app.app_context():
        assert sorted(card.label for card in PaymentCard.query) == ["刷卡-2447富邦", "刷卡-7607"]


def text_of(page):
    return re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", page))


def test_importing_again_or_twice_adds_nothing(mom):
    page = preview(mom).text
    confirm(mom, page)
    again = preview(mom).text
    assert "可以匯入 0 筆" in again and "網站上已經有了，會略過：8筆" in text_of(again)
    confirm(mom, again)
    confirm(mom, page)                                  # 舊的預覽頁再按一次確認
    with app.app_context():
        assert db.session.query(InvoiceRecord).count() == 8


def test_trashed_imports_do_not_come_back(mom):
    confirm(mom, preview(mom).text)
    with app.app_context():
        record = db.session.query(InvoiceRecord).filter_by(shop_name="虛構超市").one()
        record.is_deleted, record.shop_name, record.total_amount = True, "改過的店名", "99"
        db.session.commit()
    assert "可以匯入 0 筆" in preview(mom).text


def test_a_card_without_a_name_uses_the_family_card(mom):
    mom.post("/account/cards", data={"last4": "7607", "name": "國泰"})
    page = preview(mom).text
    assert "刷卡-7607" not in re.search(r"會先加入這些信用卡：([^<]*)", page).group(1)
    confirm(mom, page)
    assert records()["虛構診所"].payment_method == "刷卡-7607國泰"
    assert "可以匯入 0 筆" in preview(mom).text


def test_repeated_rows_and_refunds_can_be_left_out(mom):
    page = preview(mom).text
    assert "第 8、9 列" in page
    confirm(mom, page, **{"9": "skip", "6": "skip"})
    with app.app_context():
        assert db.session.query(InvoiceRecord).count() == 6
        assert db.session.query(InvoiceRecord).filter_by(shop_name="虛構游泳課-退款").count() == 0


def test_excel_files_can_be_imported(mom):
    book = Workbook()
    sheet = book.active
    sheet.title = "家庭記帳"
    sheet.append(["Timestamp", "日期", "發票號碼", "分類", "分類小項", "付費方式", "交易內容", "金額"])
    sheet.append([datetime(2026, 2, 2, 10, 0), datetime(2026, 2, 1), "NA", "飲食", "菜錢", "現金", "虛構市場", 120])
    sheet.append([datetime(2026, 7, 7, 13, 0), datetime(2026, 7, 7), "NA", "生活物品", "父母", "現金", "虛構退貨", -99])
    buffer = io.BytesIO()
    book.save(buffer)
    page = preview(mom, buffer.getvalue(), "家庭記帳.xlsx").text
    assert "可以匯入 2 筆" in page
    confirm(mom, page)
    assert records()["虛構退貨"].total_amount == "-99" and records()["虛構市場"].total_amount == "120"


def test_entry_time_is_kept_in_taiwan_time(mom, utc_host):
    confirm(mom, preview(mom).text)
    record = records()["虛構超市"]
    assert record.created_at == datetime(2026, 2, 1, 2, 0)          # 台灣 10:00 = UTC 02:00
    assert "記錄時間2026-02-0110:00" in text(mom.get(f"/invoice/{record.id}"))


def test_refunds_are_taken_off_their_own_category_and_can_be_edited(mom):
    confirm(mom, preview(mom).text)
    month = text(mom.get("/user/?month=2026-07"))
    assert "教育−NT$6,480" in month and "折扣與差額" not in month
    record = records()["虛構游泳課-退款"]
    response = edit_invoice(mom, record.id, 店名="游泳課退款")
    assert response.status_code == 200, response.get_data(as_text=True)
    assert records()["游泳課退款"].total_amount == "-6480"


def test_search_finds_who_it_was_for(mom):
    confirm(mom, preview(mom).text)
    found = text(mom.get("/user/invoices?number=小孩"))
    assert "虛構診所" in found and "虛構超市" not in found


def test_viewers_cannot_import():
    add_user("mom", "許家", FamilyRole.PARENT)
    grandma = add_user("grandma", "許家", FamilyRole.VIEWER)
    assert grandma.get("/account/import").status_code == 403
    assert preview(grandma).status_code == 403


def test_other_files_are_refused_with_a_reason(mom):
    page = preview(mom, "日期,金額\n2026/01/01,5\n".encode(), "別的.csv")
    assert "找不到這些欄位" in text(mom.get("/account/import")) or page.status_code == 302


def test_new_columns_can_be_added_again_safely():
    with app.app_context():
        DatabaseSync.sync_datatable()
        DatabaseSync.sync_datatable()
        columns = {column.name for column in InvoiceRecord.__table__.columns}
    assert {"for_whom", "tags", "source_ref"} <= columns


def test_for_whom_and_sub_category_can_be_seen_and_edited(mom):
    confirm(mom, preview(mom).text)
    clinic = records()["虛構診所"]
    page = mom.get(f"/user/invoices/{clinic.id}/edit").text
    assert 'data-field="給誰用"' in page and 'data-field="細項"' in page and 'data-for-whom="父母"' in page
    assert '<datalist id="subChoices-HOUSING"><option value="管理費">' in page          # 以前記過的小項當建議
    response = edit_invoice(mom, clinic.id, 給誰用="父母", 細項="掛號費")
    assert response.status_code == 200, response.get_data(as_text=True)
    assert (records()["虛構診所"].for_whom, records()["虛構診所"].sub_category) == ("父母", "掛號費")
    edit_invoice(mom, clinic.id, 給誰用="全家")
    assert records()["虛構診所"].for_whom is None
    detail = text(mom.get(f"/invoice/{clinic.id}"))
    assert "分類小項掛號費" in detail


def test_new_records_can_say_who_they_are_for(mom):
    from test_records import keep
    assert keep(mom, 給誰用="小孩", 細項="疫苗", 整張分類="MEDICAL").status_code == 200
    with app.app_context():
        record = db.session.query(InvoiceRecord).one()
        assert (record.for_whom, record.sub_category, record.category) == ("小孩", "疫苗", "MEDICAL")


def test_first_version_imports_are_moved_to_sub_category():
    from database.data_migrations import imported_sub_items_to_sub_category
    from test_stats import add
    add_user("mom", "許家", FamilyRole.PARENT)
    with app.app_context():
        record_id = add("mom", "2026-01-01", "30", method="試算表匯入", items_json=json.dumps(
            [{"name": "停車費", "quantity": 1, "price": 30, "category": "TRANSPORT"}], ensure_ascii=False))
        kept = add("mom", "2026-01-01", "90", method="試算表匯入", items_json=json.dumps(
            [{"name": "鮮奶", "quantity": 2, "price": 45, "category": "FOOD"}], ensure_ascii=False))
        imported_sub_items_to_sub_category()
        db.session.commit()
        moved, other = db.session.get(InvoiceRecord, record_id), db.session.get(InvoiceRecord, kept)
        assert (moved.sub_category, moved.category, moved.items_json) == ("停車費", "TRANSPORT", "[]")
        assert other.sub_category is None and json.loads(other.items_json)[0]["name"] == "鮮奶"


def test_sub_category_is_kept_when_items_are_added(mom):
    from test_records import MILK, keep
    assert keep(mom, 細項="早餐", items=[MILK], 推算總金額=95, total=95).status_code == 200
    with app.app_context():
        assert db.session.query(InvoiceRecord).one().sub_category == "早餐"
