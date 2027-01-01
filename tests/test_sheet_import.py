"""試算表匯入的對照規則（不需要資料庫）。內容皆為虛構。執行方式：python -m pytest tests"""
import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import sheet_import as si

TODAY = date(2027, 1, 1)
HEADER = "Timestamp,日期,發票號碼,分類,分類小項,付費方式,交易內容, 金額 , $ 0.00 ,,\n"


def sheet(*lines):
    return si.read_sheet((HEADER + "\n".join(lines) + "\n").encode("utf-8-sig"))


def one(line, **decisions):
    plan = si.plan(sheet(line), TODAY, {2: decisions["decision"]} if decisions else None)
    return plan


@pytest.mark.parametrize("text, number", [
    (" $ 45.00 ", 45), (" $ 2,073.00 ", 2073), (" $ (579.00)", -579), (" $ (6,480.00)", -6480),
    (" $ -   ", 0), ("1160", 1160), ("abc", None),
])
def test_amounts_in_accounting_format(text, number):
    assert si.read_amount(text) == number


def test_a_plain_row_becomes_a_receipt_with_the_sub_item():
    plan = one('2026/03/09 08:10:36,2026/03/03,NA,住(租金/房貸),管理費,現金,03月虛構社區-管理費," $ 1,000.00 ",,,')
    [(row, record)] = plan.ready
    assert record["document_kind"] == "receipt" and record["invoice_num"] == "NA"
    assert record["invoice_date"] == "2026-03-03" and record["total_amount"] == "1000"
    assert record["shop_name"] == "03月虛構社區-管理費" and record["payment_method"] == "現金"
    assert json.loads(record["items_json"]) == [{"name": "管理費", "quantity": 1, "price": 1000, "category": "HOUSING"}]
    assert record["category"] is None and record["method"] == si.IMPORT_METHOD
    assert record["created_at"].year == 2026 and row.row == 2


def test_invoice_numbers_and_cards():
    plan = one("2026/02/01 10:00:00,2026/01/31,AB-12345678,飲食,菜錢,刷卡-2447富邦,虛構超市, $ 88.00 ,,,")
    [(_, record)] = plan.ready
    assert (record["document_kind"], record["invoice_num"]) == ("invoice", "AB12345678")
    assert record["payment_method"] == "刷卡-2447富邦" and plan.cards == [("2447", "富邦")]


@pytest.mark.parametrize("text, expected", [
    ("悠遊卡", "電子支付"), ("eTag", "電子支付"), ("自動扣款-月繳", "轉帳"), ("樹林農會代收款轉帳", "轉帳"),
    ("刷卡-1505 JCB", "刷卡-1505 JCB"), ("刷卡-7607", "刷卡-7607"),
])
def test_payment_methods(text, expected):
    assert si.read_payment_text(text)[0] == expected


def test_unknown_payment_or_category_cannot_be_imported():
    plan = si.plan(sheet("2026/02/01 10:00:00,2026/01/31,NA,飲食,菜錢,支票,虛構店, $ 5.00 ,,,",
                         "2026/02/01 10:00:00,2026/01/31,NA,寵物,飼料,現金,虛構店, $ 5.00 ,,,"), TODAY)
    assert [reason for _, reason in plan.problems] == ["付費方式「支票」對不上網站的付款方式", "分類「寵物」對不上網站的分類"]


def test_every_category_maps_to_a_site_category():
    labels = ("FOOD", "CLOTHING", "MEDICAL", "HOUSING", "HOUSEHOLD_GOODS", "TRANSPORT", "EDUCATION",
              "ENTERTAINMENT", "FINANCE", "OTHER")        # export_service.CATEGORY_LABELS 的 key
    assert set(si.CATEGORIES.values()) <= set(labels)


def test_refunds_are_imported_unless_left_out():
    line = '2026/08/01 11:53:10,2026/07/31,NA,教育(學費),小孩,現金,虛構游泳課-退款," $ (6,480.00)",,,'
    plan = one(line)
    [(_, record)] = plan.ready
    assert record["total_amount"] == "-6480" and record["items_json"] == "[]" and record["category"] == "EDUCATION"
    assert record["for_whom"] == "小孩" and plan.asked[0][1] == si.REFUND and plan.asked[0][3] == si.IMPORT
    plan = one(line, decision=si.SKIP)
    assert not plan.ready and plan.skipped and plan.asked            # 選了不匯入仍然列出來，可以改


def test_a_wrong_year_can_take_the_year_it_was_entered():
    line = "2026/09/17 10:19:08,2029/09/07,NA,醫藥/衛生,小孩,現金,虛構診所, $ 200.00 ,,,"
    plan = one(line)
    assert plan.asked[0][1:4:2] == (si.ODD_DATE, si.ENTRY_YEAR)      # 未來的日期預設改成填寫那年
    assert plan.ready[0][1]["invoice_date"] == "2026-09-07"
    assert one(line, decision=si.IMPORT).problems                 # 未來的日期不能照樣匯入


def test_old_dates_default_by_how_they_look():
    rows = sheet("2026/01/07 13:59:27,2025/01/04,NA,飲食,飲料,現金,虛構休息站, $ 45.00 ,,,",      # 填寫時間很近：年份打錯
                 "2026/01/26 09:33:25,2025/01/23,NA,飲食,菜錢,現金,虛構麵包店, $ 36.00 ,,,",      # 改了年份和下一列重複
                 "2026/03/09 19:00:00,2026/01/23,NA,飲食,餐廳(外食),刷卡-2447富邦,虛構麵包, $ 36.00 ,,,",
                 "2026/05/05 14:31:21,2025/04/14,NA,其它,父母,現金,虛構捐款證明, $ 300.00 ,,,")    # 隔太久：照原本日期
    plan = si.plan(rows, TODAY)
    assert {row.row: decision for row, _, _, decision in plan.asked} == {2: si.ENTRY_YEAR, 3: si.SKIP, 5: si.IMPORT}
    assert {row.row: record["invoice_date"] for row, record in plan.ready} == {2: "2026-01-04", 4: "2026-01-23", 5: "2025-04-14"}


def test_sub_items_split_into_detail_for_whom_and_tags():
    assert si.split_sub("停車費") == ("停車費", None, None)
    assert si.split_sub("父母") == (None, "父母", None)
    assert si.split_sub("網購取件-蝦皮") == (None, None, "網購取件-蝦皮")
    assert si.pickup_tag("網購取件-7-11", "全家取件") == "網購取件-全家"


def test_food_sub_items_and_usual_categories_fix_misfiled_rows():
    rows = sheet("2026/01/02 10:00:00,2026/01/01,NA,生活物品,菜錢,現金,虛構市場, $ 28.00 ,,,",
                 "2026/01/02 10:00:00,2026/01/01,NA,住(租金/房貸),父母,現金,虛構房屋網, $ 400.00 ,,,",
                 "2026/02/02 10:00:00,2026/02/01,NA,住(租金/房貸),父母,現金,虛構房屋網, $ 400.00 ,,,",
                 "2026/03/02 10:00:00,2026/03/01,NA,生活物品,父母,現金,虛構房屋網, $ 400.00 ,,,")
    plan = si.plan(rows, TODAY)
    assert [si.record_category(record) for _, record in plan.ready] == ["FOOD", "HOUSING", "HOUSING", "HOUSING"]


def test_source_refs_do_not_depend_on_row_numbers():
    rows = sheet("2026/01/02 10:00:00,2026/01/01,NA,飲食,菜錢,現金,虛構市場, $ 28.00 ,,,",
                 "2026/01/02 10:00:00,2026/01/01,NA,飲食,菜錢,現金,虛構市場, $ 28.00 ,,,")
    moved = sheet("2026/01/05 10:00:00,2026/01/04,NA,飲食,菜錢,現金,新的一列, $ 5.00 ,,,", *[
        "2026/01/02 10:00:00,2026/01/01,NA,飲食,菜錢,現金,虛構市場, $ 28.00 ,,,"] * 2)
    refs, moved_refs = si.source_refs(rows), si.source_refs(moved)
    assert len(set(refs.values())) == 2 and set(refs.values()) <= set(moved_refs.values())
    assert si.scoped_ref(refs[2], "family:1") != si.scoped_ref(refs[2], "family:2")


def test_old_dates_can_be_imported_as_written():  # noqa: F811
    line = "2026/05/05 14:31:21,2025/04/14,NA,其它,父母,現金,虛構捐款證明, $ 300.00 ,,,"
    [(_, record)] = one(line, decision=si.IMPORT).ready
    assert record["invoice_date"] == "2025-04-14"


def test_totals_and_repeated_rows():
    rows = sheet("2026/01/02 10:00:00,2026/01/01,NA,行(交通費/油錢),停車費,現金,虛構停車場, $ 30.00 ,,,",
                 "2026/01/02 10:00:20,2026/01/01,NA,行(交通費/油錢),停車費,現金,虛構停車場, $ 30.00 ,,,",
                 "2026/02/02 10:00:00,2026/02/01,NA,飲食,餐廳(外食),現金,虛構餐廳, $ 100.00 ,,,",
                 "2026/02/02 10:00:00,2026/02/01,NA,生活物品,父母,現金,虛構退貨, $ (40.00),,,")
    plan = si.plan(rows, TODAY)
    assert plan.month_totals() == {"2026-01": 60, "2026-02": 60} == si.sheet_totals_by_month(rows)
    assert plan.category_totals() == {"TRANSPORT": 60, "FOOD": 100, "HOUSEHOLD_GOODS": -40}
    assert plan.repeated == [[2, 3]]


def test_wrong_file_is_refused():
    with pytest.raises(si.SheetError):
        si.read_sheet("日期,金額\n2026/01/01,5\n")
    with pytest.raises(si.SheetError):
        si.read_sheet("內容".encode("big5"))
    with pytest.raises(si.SheetError):
        si.read_sheet(b"PK not really a zip")
