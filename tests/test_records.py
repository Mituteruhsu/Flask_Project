"""單據的種類、核對過的品項與重複檢查。執行方式：python -m pytest tests"""
import json
import re
import time
from datetime import datetime, timedelta

import pytest
from sqlalchemy.exc import OperationalError

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, download, save  # noqa: F401
from test_ledger import edit_invoice, form_content
from test_scan_detail import left_qr, scan  # noqa: F401
from test_stats import add, text
from core.database import db
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.user import User
from database.services.CRUD.services import invoice_service
from services import stats_service
from services.ocr_service import OCRService


def table(client, **conditions):
    """匯出檔的 [(品項, 數量, 單價, 小計, 分類)]"""
    return [tuple(row[key] for key in ("品項", "數量", "單價", "小計", "分類")) for row in download(client, **conditions)]


# ==================== 核對過的品項 ====================
def test_confirmed_items_replace_the_original_everywhere():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    record = add("mom", "2026-01-06", "105", "鮮奶:1:105")
    with app.app_context():
        db.session.get(InvoiceRecord, record).items_json = json.dumps([
            {"name": "貓草玩具", "quantity": 2, "price": 60, "category": "ENTERTAINMENT"},
            {"name": "會員折抵", "quantity": 1, "price": -15, "category": None}])
        db.session.commit()
    assert table(mom) == [("貓草玩具", "2", "60", "120", "娛樂"), ("會員折抵", "1", "-15", "-15", "折扣")]
    detail = text(mom.get(f"/invoice/{record}"))
    assert "貓草玩具娛樂260120" in detail and "會員折抵折扣" in detail and "鮮奶" not in detail
    assert "娛樂NT$120折扣與差額−NT$15合計NT$105" in text(mom.get("/user/?month=2026-01"))
    assert "貓草玩具1次2NT$120" in text(mom.get("/user/?month=2026-01&view=items"))


def test_document_without_items_counts_in_its_own_category():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    record = add("mom", "2026-01-06", "350")
    with app.app_context():
        invoice = db.session.get(InvoiceRecord, record)
        invoice.items_json, invoice.category = "[]", "MEDICAL"
        db.session.commit()
    assert table(mom) == [("", "", "", "350", "醫療")]
    assert "分類醫療" in text(mom.get(f"/invoice/{record}"))
    assert "醫療NT$350合計NT$350" in text(mom.get("/user/?month=2026-01"))
    assert table(mom, category="醫療") and table(mom, category="未分類") == []


# ==================== 儲存前核對 ====================
MILK = {"name": "鮮奶", "quantity": 1, "price": 95, "category": None}


@pytest.fixture
def mom():
    return add_user("mom", "許家", FamilyRole.PARENT)


def keep(client, kind="receipt", number="", day="2026-01-06", total=350, items=(), **more):
    """自己填一張單據並儲存"""
    return client.post("/invoice/api/save_invoice", json={
        "單據種類": kind, "發票號碼": number, "開立日期": day, "推算總金額": total, "品項": list(items), **more})


def saved():
    """資料庫裡的單據 [(種類, 號碼, 日期, 總金額)]"""
    with app.app_context():
        return [(r.document_kind, r.invoice_num, r.invoice_date, r.total_amount)
                for r in db.session.query(InvoiceRecord).order_by(InvoiceRecord.id)]


def test_corrections_made_before_saving_are_what_gets_counted(mom):
    toy = {"name": "貓草玩具", "quantity": 2, "price": 90, "category": "ENTERTAINMENT"}
    url = save(mom, 品項=[toy, {**MILK, "price": 199}]).get_json()["detail_url"]
    assert table(mom) == [("貓草玩具", "2", "90", "180", "娛樂"), ("鮮奶", "1", "199", "199", "飲食")]
    detail = text(mom.get(url))
    assert "貓草玩具娛樂290180" in detail and "衛生紙" not in detail
    assert "飲食NT$199娛樂NT$180合計NT$379" in text(mom.get("/user/?month=2026-01"))


def test_kind_must_be_chosen(mom):
    for kind in (None, "", "發票", "unknown", ["invoice"], {"a": 1}, 1):
        response = keep(mom, kind=kind)
        assert response.status_code == 400 and response.get_json()["message"] == "請選擇單據種類", kind
    assert saved() == []


@pytest.mark.parametrize("typed, stored", [
    *((word, "NA") for word in ("", " ", None, "na", "Ｎ／Ａ", "N.A.", "n.a", " - ", "無", "沒有", "無號碼", "未偵測到", "none", "null")),
    ("NA-12345678", "NA12345678"), ("ab－1234 5678", "AB12345678"), ("無123", "無123")])
def test_document_without_a_number_is_stored_as_na(mom, typed, stored):
    assert keep(mom, number=typed).status_code == 200
    assert saved()[0][1] == stored


@pytest.mark.parametrize("changes, message", [
    ({"day": ""}, "請填寫日期和總金額"), ({"total": None}, "請填寫日期和總金額"),
    ({"day": "2026-13-40"}, "日期看不懂"), ({"day": "9999-01-01"}, "日期還沒到，請再檢查一次"),
    ({"total": "很多"}, "總金額必須是數字"), ({"total": -1, "items": [MILK]}, "有品項的單據總金額不能是負數"),
    ({"total": 10_000_000}, "總金額最多 9,999,999"), ({"total": -10_000_000}, "總金額最多 9,999,999"), ({"number": "1" * 51}, "號碼最多 50 個字"),
    ({"店名": "店" * 101}, "店名最多 100 個字"), ({"賣方統編": "1" * 21}, "賣方統編最多 20 個字"), ({"整張分類": "飲食"}, "分類不正確"),
    ({"items": [{**MILK, "name": " "}]}, "第 1 項沒有品名"), ({"items": [MILK, {**MILK, "name": "長" * 201}]}, "第 2 項的品名最多 200 個字"),
    ({"items": [{**MILK, "price": "貴"}]}, "第 1 項的單價必須是數字"), ({"items": [{**MILK, "quantity": 1e9}]}, "第 1 項的數量太大"),
    ({"items": [{**MILK, "category": "food"}]}, "分類不正確"), ({"items": [MILK] * 201}, "品項最多 200 項"),
    ({"items": ["鮮奶"]}, "品項資料不正確")])
def test_invalid_document_is_refused_with_a_plain_reason(mom, changes, message):
    response = keep(mom, **changes)
    assert response.status_code == 400 and message in response.get_json()["message"]
    assert saved() == []


def test_date_may_be_tomorrow_but_not_later(mom):
    today = stats_service.today()
    assert keep(mom, day=(today + timedelta(days=1)).isoformat()).status_code == 200
    assert "日期還沒到" in keep(mom, day=(today + timedelta(days=2)).isoformat()).get_json()["message"]


def test_missing_numbers_and_discounts_are_kept(mom):
    keep(mom, total=80, items=[{**MILK, "quantity": None, "price": ""},
                               {"name": "折價券", "quantity": 1, "price": -10, "category": "FOOD"}], 整張分類="MEDICAL")
    assert table(mom) == [("鮮奶", "", "", "", "飲食"), ("折價券", "1", "-10", "-10", "折扣"),
                          ("（和總金額的差額）", "", "", "90", "未分類")]


@pytest.mark.parametrize("odd", [{"a": [1]}, ["x"], True, 10**400, 1.5, "\ud800\x00壞", "9" * 5000])
def test_odd_scan_values_are_never_an_error(mom, odd):
    fields = ("隨機碼", "銷售額", "AES加密", "77個字元後的資料", "營業人使用區", "品項筆數", "品項總筆數", "編碼類型", "辨識方法")
    response = keep(mom, **dict.fromkeys(fields, odd))
    assert response.status_code == 200, response.get_json()
    with app.app_context():
        [record] = db.session.query(InvoiceRecord)
        for column in ("random_code", "after77_data", "method", "code_type"):
            assert len(getattr(record, column) or "") <= InvoiceRecord.__table__.c[column].type.length
    assert mom.get(response.get_json()["detail_url"]).status_code == 200
    # 使用者填的欄位放進奇怪的型別時，不是存成功就是說明原因
    for field in ("店名", "發票號碼", "開立日期", "推算總金額", "賣方統編", "品項", "整張分類", "付款人", "已確認"):
        assert keep(mom, **{field: odd}).status_code in (200, 400, 409), field


@pytest.mark.parametrize("body", [b"", b"[1]", b"null", b"{", b'"text"', b"9" * 5000])
def test_malformed_request_is_refused(mom, body):
    response = mom.post("/invoice/api/save_invoice", data=body, content_type="application/json")
    assert response.status_code == 400 and response.get_json()["success"] is False


def test_database_errors_are_not_shown_to_the_user(mom, monkeypatch):
    def broken(**_):
        raise OperationalError("INSERT INTO invoice_records", {}, Exception("disk full"))
    monkeypatch.setattr(invoice_service, "create", broken)
    response = keep(mom)
    assert response.status_code == 500
    assert response.get_json()["message"] == "沒有存成功，請稍後再試一次"


# ==================== 重複的單據 ====================
def test_two_equal_receipts_on_one_day_are_saved_after_asking(mom):
    first = keep(mom).get_json()["detail_url"]
    asked = keep(mom)
    reply = asked.get_json()
    assert asked.status_code == 409 and reply["needs_confirm"] is True and reply["detail_url"] == first
    assert "家裡已經有一張同一天、同金額的單據（收據，你存的）" in reply["message"]
    assert len(saved()) == 1
    second = keep(mom, 已確認=True).get_json()["detail_url"]
    assert saved() == [("receipt", "NA", "2026-01-06", "350")] * 2
    # 兩張都能刪除再復原
    for url in (first, second):
        mom.post(f"/user/invoices/{url.rsplit('/', 1)[1]}/delete")
    for url in (first, second):
        mom.post(f"/user/invoices/{url.rsplit('/', 1)[1]}/restore")
    assert len(table(mom)) == 2
    # 也都能編輯，不會互相當成重複
    for url in (first, second):
        assert edit_invoice(mom, url.rsplit("/", 1)[1], 店名="巷口麵店").status_code == 200


@pytest.mark.parametrize("changes", [{"total": 351}, {"day": "2026-01-08"}])
def test_different_date_or_amount_is_not_questioned(mom, changes):
    keep(mom)
    assert keep(mom, **changes).status_code == 200


def test_the_same_kind_on_the_next_day_is_not_questioned(mom):
    # 每天買一樣的早餐：兩張收據差一天、同金額，是兩次花費
    keep(mom)
    assert keep(mom, day="2026-01-07").status_code == 200


def test_a_card_slip_dated_the_next_day_is_questioned(mom):
    # 刷卡單的日期常是請款日，比發票晚一天，同一筆花費不能直接存成兩筆
    keep(mom, "invoice", "AB12345678")
    asked = keep(mom, "other", "", day="2026-01-07")
    assert asked.status_code == 409 and "日期只差一天、同金額" in asked.get_json()["message"]


@pytest.mark.parametrize("before, after, status", [
    (("invoice", "AB12345678"), ("other", ""), 409),                  # 刷卡單和它的發票
    (("invoice", "AB12345678"), ("invoice", ""), 409),
    (("invoice", "AB12345678"), ("invoice", "CD12345678"), 200),      # 兩張不同的發票
    (("receipt", "A01"), ("receipt", "A02"), 409),                    # 收據的號碼不是全國唯一
])
def test_which_pairs_are_questioned(mom, before, after, status):
    dad = add_user("dad", "許家", FamilyRole.PARENT)
    keep(mom, *before)
    response = keep(dad, *after)
    assert response.status_code == status
    if status == 409:
        assert f"{'發票' if before[0] == 'invoice' else '收據'}，mom存的" in response.get_json()["message"]


def test_other_families_are_never_mentioned(mom):
    keep(mom)
    assert keep(add_user("neighbour", "林家", FamilyRole.PARENT)).status_code == 200
    amy = add_user("amy")
    assert keep(amy).status_code == 200
    assert keep(amy).get_json()["message"].startswith("你已經有一張同一天、同金額的單據（收據，你存的）")


def test_the_same_invoice_is_refused_even_when_confirmed(mom):
    url = save(mom).get_json()["detail_url"]
    refused = save(mom, 已確認=True)
    assert refused.status_code == 409 and "needs_confirm" not in refused.get_json()
    assert refused.get_json()["detail_url"] == url
    # 其他種類的號碼只是剛好相同，不是同一張
    assert keep(mom, number="AB12345678", total=1).status_code == 200


def test_searching_na_finds_only_documents_without_a_number(mom):
    keep(mom, total=1)
    keep(mom, number="NA12345678", total=2)
    totals = lambda number: [row["發票總金額"] for row in download(mom, number=number)]
    assert totals("na") == ["1"]
    assert totals("NA1") == ["2"] and totals("a") == ["2"]
    assert len(totals("")) == 2


# ==================== 編輯 ====================
def original(record):
    """掃描讀到的原文，編輯後不可以改變"""
    with app.app_context():
        invoice = db.session.get(InvoiceRecord, record)
        return invoice.after77_data, invoice.random_code, invoice.sales_amount, invoice.items_detail, invoice.method


def test_editing_changes_the_report_the_detail_page_and_the_export(mom):
    record = add("mom", "2026-01-06", "379", "鮮奶:2:90:衛生紙:1:199")       # 以前存的，還沒有核對過的品項
    before = original(record)
    items = form_content(mom.get(f"/user/invoices/{record}/edit"))["品項"]
    assert [(item["name"], item["category"]) for item in items] == [("鮮奶", "FOOD"), ("衛生紙", "HOUSEHOLD_GOODS")]

    items[0].update(name="貓罐頭", quantity=3, price=60, category="ENTERTAINMENT")
    assert edit_invoice(mom, record, 品項=items).status_code == 200
    assert table(mom) == [("貓罐頭", "3", "60", "180", "娛樂"), ("衛生紙", "1", "199", "199", "生活用品")]
    detail = text(mom.get(f"/invoice/{record}"))
    assert "貓罐頭娛樂360180" in detail and "鮮奶" not in detail
    assert "生活用品NT$199娛樂NT$180合計NT$379" in text(mom.get("/user/?month=2026-01"))
    assert "貓罐頭1次3NT$180" in text(mom.get("/user/?month=2026-01&view=items"))
    assert original(record) == before


def test_removing_every_item_uses_the_whole_category(mom):
    record = add("mom", "2026-01-06", "379", "鮮奶:2:90:衛生紙:1:199")
    assert edit_invoice(mom, record, 品項=[], 整張分類="EDUCATION").status_code == 200
    assert table(mom) == [("", "", "", "379", "教育")]
    assert "教育NT$379合計NT$379" in text(mom.get("/user/?month=2026-01"))
    # 又加了品項之後，整張的分類就不再算
    edit_invoice(mom, record, 品項=[MILK])
    assert "未分類NT$284飲食NT$95合計NT$379" in text(mom.get("/user/?month=2026-01"))


def test_unreadable_old_values_are_shown_but_not_filled_in(mom):
    record = add("mom", "未偵測到", "看不清楚")
    with app.app_context():
        db.session.get(InvoiceRecord, record).items_detail = "牛奶 一瓶"
        db.session.commit()
    content = form_content(mom.get(f"/user/invoices/{record}/edit"))
    assert content["開立日期"] is None and content["推算總金額"] is None
    assert content["看不懂的原文"] == {"開立日期": "未偵測到", "推算總金額": "看不清楚"}
    assert content["以前寫的品項"] == "牛奶 一瓶"
    assert edit_invoice(mom, record, 開立日期="2026-01-06", 推算總金額=30).status_code == 200
    content = form_content(mom.get(f"/user/invoices/{record}/edit"))
    assert content["看不懂的原文"] == {} and content["推算總金額"] == 30


def test_item_names_cannot_break_out_of_the_edit_page(mom):
    record = add("mom", "2026-01-06", "1")
    evil = "</script><script>alert(1)</script>"
    edit_invoice(mom, record, 店名=evil, 品項=[{**MILK, "name": evil}])
    page = mom.get(f"/user/invoices/{record}/edit")
    assert evil not in page.text and form_content(page)["品項"][0]["name"] == evil


def test_failed_edit_keeps_the_old_values(mom, monkeypatch):
    record = add("mom", "2026-01-06", "100")

    def broken(*_, **__):
        raise OperationalError("UPDATE invoice_records", {}, Exception("disk full"))
    monkeypatch.setattr(invoice_service, "update", broken)
    response = edit_invoice(mom, record, 推算總金額=5)
    assert response.status_code == 500 and response.get_json()["message"] == "沒有存成功，請稍後再試一次"
    assert saved()[0][3] == "100"


# ==================== 掃描結果放進表單 ====================
def test_text_reading_fills_the_form_without_guessing(mom, scan, monkeypatch):
    monkeypatch.setattr(OCRService, "ocr_process", lambda image: "安心診所 醫療費用收據\n就診日期 115/01/06\n總計 350")
    form = scan(mom)
    assert (form["單據種類"], form["發票號碼"], form["開立日期"], form["推算總金額"], form["整張分類"]) == (
        "receipt", None, "2026-01-06", 350, "MEDICAL")
    assert form["品項"] == [] and not form.get("店名")
    assert "金額常會出錯" in form["提醒"][0] and ["讀取方式", "文字辨識"] in form["更多資料"]
    url = mom.post("/invoice/api/save_invoice", json=form).get_json()["detail_url"]
    assert "分類醫療" in text(mom.get(url)) and table(mom) == [("", "", "", "350", "醫療")]


def test_unreadable_photo_leaves_everything_to_the_user(mom, scan, monkeypatch):
    monkeypatch.setattr(OCRService, "ocr_process", lambda image: None)
    form = scan(mom)
    assert [form.get(key) for key in ("單據種類", "發票號碼", "開立日期", "推算總金額", "整張分類")] == [None] * 5
    assert "讀不到內容" in form["提醒"][0]


def test_scan_leaves_the_sum_check_to_the_form(mom, scan):
    form = scan(mom, left_qr("鮮 奶:2:90:毛巾:?:5", count=2, total_count=3), "**湯匙:1:10")
    assert [text for text in form["提醒"] if "小計" in text or "單價" in text] == []
    assert dict(form["更多資料"])["隨機碼"] == "1234"
    page = text(mom.get(mom.post("/invoice/api/save_invoice", json=form).get_json()["detail_url"]))
    assert "品項小計加起來是190元" in page and "1項的數量或單價沒有讀到" in page


def test_a_page_left_open_for_hours_can_still_save(mom, monkeypatch):
    """慢慢核對多張單據時，安全碼要和登入一樣久；沒有安全碼的請求仍然拒絕"""
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    token = re.search(r'data-csrf-token="(.+?)"', mom.get("/invoice/upload").text).group(1)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 5 * 3600)
    paper = {"單據種類": "receipt", "開立日期": "2026-01-06", "推算總金額": 350}
    assert mom.post("/invoice/api/save_invoice", json=paper).status_code == 400
    assert mom.post("/invoice/api/save_invoice", json=paper, headers={"X-CSRFToken": token}).status_code == 200


# ==================== 找單據、匯出 ====================
@pytest.fixture
def papers(mom):
    """四種單據各一張；金額就是它的代號"""
    keep(mom, "invoice", "AB12345678", total=1, items=[{**MILK, "name": "７-Select 鮮奶"}])
    keep(mom, "receipt", total=2, 店名="7-ELEVEN 門市")
    keep(mom, "triplicate", total=3, items=[{**MILK, "name": "修理水龍頭"}, {**MILK, "name": "NAIL 釘子"}])
    keep(mom, "other", "NA-1234", total=4, 店名="巷口麵店")
    return mom


@pytest.mark.parametrize("conditions, totals", [
    ({"kind": "receipt"}, [2]), ({"kind": "other"}, [4]), ({"kind": "發票"}, [1, 2, 3, 4]), ({"kind": ""}, [1, 2, 3, 4]),
    ({"kind": "triplicate", "number": "麵"}, []),
    ({"number": "ab-1234"}, [1]), ({"number": "麵店"}, [4]), ({"number": "修理"}, [3]),
    ({"number": "7-select"}, [1]), ({"number": "7 eleven"}, [2]), ({"number": "1234"}, [1, 4]),      # 不管全形、大小寫、連字號
    ({"number": "NA"}, [2, 3]), ({"number": " na "}, [2, 3]), ({"number": "nai"}, [3]), ({"number": "NA12"}, [4]),
    ({"number": "-"}, [1, 2, 3, 4]), ({"number": "找不到"}, []),
])
def test_list_and_export_find_the_same_papers(papers, conditions, totals):
    assert sorted(int(row["發票總金額"]) for row in download(papers, **conditions) if row["發票總金額"]) == totals
    page = text(papers.get("/user/invoices", query_string=conditions))
    assert (f"找到{len(totals)}張單據" if totals else "沒有符合條件的單據") in page


def test_list_tells_papers_without_a_number_apart(papers):
    keep(papers, "receipt", total=350, 整張分類="MEDICAL")
    for record in [row["發票編號"] for row in download(papers, kind="other")]:
        papers.post(f"/user/invoices/{record}/delete")
    page = text(papers.get("/user/invoices"))
    # 先寫店名或買了什麼，種類和號碼放在下面；沒有號碼就只寫種類
    for cell in ("發票AB12345678mom", "7-ELEVEN門市收據mom", "修理水龍頭等2項三聯單mom", "醫療收據mom"):
        assert cell in page
    trash = papers.get("/user/invoices/trash")
    assert "巷口麵店其他單據NA1234mom" in text(trash)
    assert not re.search(r'href="/invoice/\d', trash.text)        # 垃圾桶裡的打不開明細


def test_paging_keeps_the_kind_and_the_search_text(mom):
    for number in range(21):
        add("mom", "2026-06-01", "1", number=f"R{number}", shop_name="7-11", document_kind="receipt")
    page = mom.get("/user/invoices?kind=receipt&number=7-11").text
    assert "page=2&amp;kind=receipt&amp;number=7-11" in page and 'value="7-11"' in page


def test_month_page_opens_the_papers_of_one_kind(papers):
    page = papers.get("/user/?month=2026-01").text
    assert "其他單據1張NT$4三聯單1張NT$3收據1張NT$2發票1張NT$1合計NT$10" in text(papers.get("/user/?month=2026-01"))
    link = re.search(r'href="([^"]+kind=triplicate[^"]*)"', page).group(1).replace("&amp;", "&")
    assert "找到1張單據，合計NT$3。" in text(papers.get(link))


OLD_HEADERS = ["發票編號", "發票號碼", "日期", "月份", "發票總金額", "品項總筆數", "已取得品項數", "品項", "數量", "單價",
               "小計", "分類", "賣方統編", "買方統編", "記錄人", "辨識方法"]


def test_new_columns_are_added_after_the_old_ones(papers):
    rows = download(papers)
    assert list(rows[0]) == [*OLD_HEADERS, "單據種類", "店名", "付款人", "付款方式", "給誰用", "標籤", "分類小項", "繳費週期"]
    assert {(row["單據種類"], row["店名"]) for row in rows} == {
        ("發票", ""), ("收據", "7-ELEVEN 門市"), ("三聯單", ""), ("其他單據", "巷口麵店")}


def test_recorder_is_shown_by_the_name_the_family_uses(mom):
    kid, alone = add_user("kid", "許家", FamilyRole.CHILD), add_user("alone")
    with app.app_context():
        FamilyMember.query.join(User).filter(User.username == "kid").one().nickname = "小寶"
        db.session.commit()
    urls = {client: keep(client).get_json()["detail_url"] for client in (kid, alone)}
    assert "記錄人小寶" in text(mom.get(urls[kid])) and download(mom)[0]["記錄人"] == "小寶"
    assert "記錄人alone" in text(alone.get(urls[alone])) and download(alone)[0]["記錄人"] == "alone"


# ==================== 明細頁 ====================
def test_saved_paper_can_be_corrected_or_deleted_from_its_own_page(mom):
    url = keep(mom, 店名="巷口麵店").get_json()["detail_url"]
    record = url.rsplit("/", 1)[1]
    page = mom.get(url)
    assert "單據種類收據單據號碼NA店名巷口麵店" in text(page) and "可以按「編輯」自己加" in text(page)
    edit = re.search(r'href="(/user/invoices/\d+/edit[^"]*)"', page.text).group(1)
    reply = mom.post(edit, json={**form_content(mom.get(edit)), "推算總金額": 80}).get_json()
    assert reply["redirect"].split("?")[0] == url and "單據已更新" in mom.get(reply["redirect"]).text

    # 從篩選過的列表打開，返回與刪除後都回到那個列表
    back = "/user/invoices?kind=receipt"
    page = mom.get(url, query_string={"next": back}).text
    assert f'href="{back}"' in page and f'name="next" value="{back}"' in page
    assert mom.get(url, query_string={"next": "//evil.example/"}).text.count("evil.example") == 1        # 只在編輯連結的 next 裡
    assert mom.post(f"/user/invoices/{record}/delete", data={"next": back}).location == back
    assert mom.get(url).status_code == 404


@pytest.mark.parametrize("name, family, role, may_edit", [
    ("dad", "許家", FamilyRole.PARENT, True), ("sis", "許家", FamilyRole.CHILD, False),
    ("gran", "許家", FamilyRole.VIEWER, False), ("kid", None, None, True)])
def test_only_those_who_may_edit_see_the_buttons(mom, name, family, role, may_edit):
    kid = add_user("kid", "許家", FamilyRole.CHILD)
    url = keep(kid).get_json()["detail_url"]
    page = (add_user(name, family, role) if family else kid).get(url).text
    assert ("/edit?" in page, "/delete" in page, "可以按「編輯」" in page) == (may_edit,) * 3
    assert ">返回</a>" in page


def test_person_without_a_family_gets_a_way_back_but_no_edit_button():
    alone = add_user("alone")
    page = alone.get(keep(alone).get_json()["detail_url"]).text
    assert 'href="/start" class="btn btn-outline-dark btn-sm">返回' in page and "/edit" not in page and "/delete" not in page


@pytest.fixture
def utc_host(monkeypatch):
    """雲端主機的時鐘是 UTC"""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_times_are_shown_in_taiwan_time(mom, utc_host):
    record = add("mom", "2026-01-06", "1", created_at=datetime(2026, 1, 6, 20, 30))
    assert "記錄時間2026-01-0704:30" in text(mom.get(f"/invoice/{record}"))
    with app.app_context():
        invoice = db.session.get(InvoiceRecord, record)
        invoice.is_deleted, invoice.deleted_at = True, datetime(2026, 1, 31, 16, 5)
        db.session.commit()
    assert "2026-02-0100:05" in text(mom.get("/user/invoices/trash"))


# ==================== 沒有照片，自己填寫 ====================
def test_paper_can_be_recorded_without_a_photo(mom):
    page = mom.get("/invoice/upload").text
    assert "沒有照片，自己填寫" in page and f'const TODAY = "{stats_service.today().isoformat()}"' in page
    url = keep(mom, day="2026-12-31", total=60, 整張分類="FOOD").get_json()["detail_url"]
    assert "讀取方式手動輸入" in text(mom.get(url))
    assert "飲食NT$60合計NT$60" in text(mom.get("/user/?month=2026-12"))


def test_children_are_told_that_parents_see_the_trash():
    kid = add_user("kid", "許家", FamilyRole.CHILD)
    keep(kid)
    page = kid.get("/user/invoices?manage=1").text
    assert json.dumps("家長看得到，也可以復原")[1:-1] in page or "家長看得到，也可以復原" in page



def test_chosen_drafts_can_be_deleted_before_saving(mom):
    page = mom.get("/invoice/upload").text
    assert 'id="deleteChosen"' in page and "刪除打勾的" in page
