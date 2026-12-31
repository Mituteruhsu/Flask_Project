"""單據的種類、核對過的品項與重複檢查。執行方式：python -m pytest tests"""
import json
from datetime import timedelta

import pytest
from sqlalchemy.exc import OperationalError

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, download, save  # noqa: F401
from test_stats import add, text
from core.database import db
from database.models.family.family_member import FamilyRole
from database.models.invoice import InvoiceRecord
from database.services.CRUD.services import invoice_service
from services import stats_service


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
    ({"total": "很多"}, "總金額必須是數字"), ({"total": -1}, "總金額要在 0 到 9,999,999 之間"),
    ({"total": 10_000_000}, "總金額要在 0 到 9,999,999 之間"), ({"number": "1" * 51}, "號碼最多 50 個字"),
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
    assert table(mom) == [("鮮奶", "", "", "", "飲食"), ("折價券", "1", "-10", "-10", "折扣")]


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
    for field in ("店名", "發票號碼", "開立日期", "推算總金額", "賣方統編", "品項", "整張分類", "確認不是重複"):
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
    second = keep(mom, 確認不是重複=True).get_json()["detail_url"]
    assert saved() == [("receipt", "NA", "2026-01-06", "350")] * 2
    # 兩張都能刪除再復原
    for url in (first, second):
        mom.post(f"/user/invoices/{url.rsplit('/', 1)[1]}/delete")
    for url in (first, second):
        mom.post(f"/user/invoices/{url.rsplit('/', 1)[1]}/restore")
    assert len(table(mom)) == 2


@pytest.mark.parametrize("changes", [{"total": 351}, {"day": "2026-01-07"}])
def test_different_date_or_amount_is_not_questioned(mom, changes):
    keep(mom)
    assert keep(mom, **changes).status_code == 200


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
    refused = save(mom, 確認不是重複=True)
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
