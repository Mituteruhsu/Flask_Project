"""付款方式與信用卡清單。單據內容皆為虛構。執行方式：python -m pytest tests"""
import re

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, download  # noqa: F401
from test_admin import admin, usernames  # noqa: F401
from test_ledger import edit_invoice, form_content
from test_records import keep
from test_stats import add, report, text, user_id
from test_scan_detail import scan  # noqa: F401
from core.database import db
from database.models.family.family_member import FamilyRole
from database.models.payment_card import PaymentCard
from services.ai_parser_service import AIParserService
from services.payment import NEW_CARD, read_payment

NEW = {"付款方式": NEW_CARD, "新卡末四碼": "2483", "新卡名稱": "中信秀泰"}


@pytest.fixture
def mom():
    return add_user("mom", "許家", FamilyRole.PARENT)


@pytest.fixture
def dad(mom):
    return add_user("dad", "許家", FamilyRole.PARENT)


def add_card(client, last4, name=""):
    return client.post("/account/cards", data={"last4": last4, "name": name}, follow_redirects=True)


def options(client, url="/invoice/upload"):
    """付款方式選單裡的信用卡"""
    group = re.search(r'<optgroup label="信用卡">(.*?)</optgroup>', client.get(url).text, re.S).group(1)
    return re.findall(r"<option>(.*?)</option>", group)


# ==================== 從單據文字判斷 ====================
@pytest.mark.parametrize("line, last4", [
    ("卡號:4311-95XX-XXXX-2483", "2483"),
    ("卡號 ************2483 (C)", "2483"),
    ("CARD NO. 5432 10** **** 2447 S", "2447"),
    ("卡號\n**** **** **** 1505", "1505"),
    ("信用卡末四碼:2483", "2483"),
    ("卡號後4碼 2483", "2483"),
    ("信用卡(2483) 1,285", "2483"),
    ("卡號 ****-****-****-2483 2026/12/01 13:58", "2483"),
    ("卡號 4311952222222483", "2483"),
    ("卡號 4311-95**.****_2483", "2483"),               # 連接線讀錯
    ("卡號 4311-95**-****-****", None),
    ("卡號 ****2483\n卡號 ****2447", None),              # 兩張卡，不猜
])
def test_last_four_digits_on_a_card_slip(line, last4):
    clue = read_payment(f"信用卡簽帳單\n{line}\n授權碼 012345\n金額 1,285", is_card_slip=True)
    assert (clue["方式"], clue["末四碼"]) == ("信用卡", last4)


@pytest.mark.parametrize("content, way", [
    ("總計 390\n現金 500\n找零 110", "現金"),
    ("合計 35\n悠遊卡 35\n悠遊卡餘額 210", "電子支付"),
    ("付款方式:LINE Pay\n總計 120", "電子支付"),
    ("總計 1,285\n信用卡 1,285", "信用卡"),
    ("總計 1,285\n現金 0\n信用卡 1,285", "信用卡"),
    ("總計 1,285\n現金 285\n信用卡 1,000", None),
    ("總計 390", None),
    ("總計 390\n會員 ****2483\n刷卡滿3000元享分期", None),
    ("總計 390\n手機 0912***2483\n信用卡優惠 10元", None),
    ("付款方式 □現金 □信用卡\n總計 390", None),
])
def test_way_of_paying_on_a_receipt(content, way):
    clue = read_payment(content)
    assert (clue["方式"], clue["末四碼"]) == (way, None)


@pytest.mark.parametrize("lines, name", [
    ("台北富邦銀行\nVISA", "富邦"), ("卡別JCB", "JCB"), ("VISA\nMASTER", None),
    ("收單銀行 國泰世華\n發卡銀行 中國信託", "中信"), ("玉山銀行\n台新銀行\nVISA", "VISA"),
])
def test_card_name_suggestion(lines, name):
    assert read_payment(f"{lines}\n卡號 ****2483")["卡名"] == name


def test_terminal_number_does_not_turn_a_slip_into_an_invoice():
    slip = AIParserService.parse("商店 測試館\nTID 12345678\nCARD NO.\n543210******2447 -S\nAUTH CODE 998877\nTOTAL NT$ 360")
    assert (slip["單據種類"], slip["付款線索"]["末四碼"], slip["推算總金額"]) == ("other", "2447", "360")


def test_scanned_slip_picks_the_saved_card_or_prepares_a_new_one(mom, dad, monkeypatch):
    slip = AIParserService.parse("信用卡簽帳單\n中國信託\n卡號 ****-****-****-2483\n授權碼 012345\n2026/12/01 13:58\n總計 1,285")
    monkeypatch.setattr("routes.invoice_bp.InvoiceService.recognize", lambda image: dict(slip))

    def scanned():
        import io
        return mom.post("/invoice/scan", data={"file": (io.BytesIO(b"x"), "a.png")}).get_json()
    first = scanned()
    assert [first[key] for key in NEW] == [NEW_CARD, "2483", "中信"]
    add_card(dad, "2483", "中信秀泰")
    assert scanned()["付款方式"] == "刷卡-2483中信秀泰"            # 家人加的卡也認得
    add_card(mom, "2483", "富邦")
    assert scanned()["付款方式"] == "刷卡-2483中信秀泰"            # 末四碼相同時看銀行
    add_card(mom, "2483", "中信LINE Pay")
    assert scanned()["付款方式"] is None                           # 分不出來就讓使用者選


# ==================== 儲存、查詢、匯出 ====================
def test_payment_is_shown_everywhere_and_counted(mom):
    url = keep(mom, day="2026-12-01", total=300, **NEW).get_json()["detail_url"]
    keep(mom, day="2026-12-02", total=100, 付款方式="現金")
    keep(mom, day="2026-12-03", total=50)
    assert "付款方式刷卡-2483中信秀泰" in text(mom.get(url))
    page = text(mom.get("/user/?month=2026-12"))
    assert "用什麼付的刷卡-2483中信秀泰NT$300現金NT$100沒有記NT$50" in page
    assert [row["付款方式"] for row in download(mom)] == ["", "現金", "刷卡-2483中信秀泰"]
    assert [row["發票總金額"] for row in download(mom, payment="現金")] == ["100"]
    assert "找到1張單據，合計NT$50" in text(mom.get("/user/invoices?payment=沒有記"))


def test_new_card_is_saved_once_and_only_with_the_record(mom, dad):
    assert keep(mom, day="", **NEW).status_code == 400 and options(mom) == []
    assert keep(mom, day="2026-12-01", **NEW).get_json()["付款方式"] == "刷卡-2483中信秀泰"
    keep(dad, day="2026-12-02", **NEW)
    keep(dad, day="2026-12-03", **{**NEW, "新卡名稱": ""})
    assert options(mom) == options(dad) == ["刷卡-2483中信秀泰"]


@pytest.mark.parametrize("change", [
    {"付款方式": "刷卡-9999別人"}, {**NEW, "新卡末四碼": "248"}, {**NEW, "新卡末四碼": "24 83x"},
    {**NEW, "新卡名稱": "4311952222222483"}, {**NEW, "新卡名稱": "長" * 21}])
def test_wrong_payment_is_refused(mom, change):
    assert keep(mom, **change).status_code == 400
    assert options(mom) == []


def test_older_record_can_be_given_a_payment_later(mom):
    record = add("mom", "2026-12-01", "50")
    assert form_content(mom.get(f"/user/invoices/{record}/edit"))["付款方式"] is None
    assert edit_invoice(mom, record, **NEW).status_code == 200
    assert report("2026-12").payments == [("刷卡-2483中信秀泰", 50)]


# ==================== 信用卡清單 ====================
def test_deleting_a_card_keeps_old_records(mom):
    record = keep(mom, day="2026-12-01", **NEW).get_json()["detail_url"].rsplit("/", 1)[1]
    with app.app_context():
        card = PaymentCard.query.one().id
    assert "信用卡已刪除" in mom.post(f"/account/cards/{card}/delete", follow_redirects=True).text
    assert options(mom) == [] and options(mom, f"/user/invoices/{record}/edit") == ["刷卡-2483中信秀泰"]
    assert edit_invoice(mom, record, 店名="麵店").status_code == 200
    assert download(mom)[0]["付款方式"] == "刷卡-2483中信秀泰"


def test_card_labels_and_repeats(mom):
    add_card(mom, "１５０５", "JCB")
    assert "已經在清單裡" in add_card(mom, "1505", "JCB").text
    add_card(mom, "2447", "富邦")
    assert options(mom) == ["刷卡-1505 JCB", "刷卡-2447富邦"]
    assert "4 個數字" in add_card(mom, "12").text


def test_who_can_see_add_and_delete_cards(mom):
    kid, gran = add_user("kid", "許家", FamilyRole.CHILD), add_user("gran", "許家", FamilyRole.VIEWER)
    other, alone = add_user("other", "林家", FamilyRole.PARENT), add_user("alone")
    add_card(mom, "2483")
    add_card(alone, "1111")
    with app.app_context():
        card = PaymentCard.query.filter_by(last4="2483").one().id
    assert gran.post("/account/cards", data={"last4": "1234"}).status_code == 403
    assert options(kid) == ["刷卡-2483"] and options(other) == [] and options(alone) == ["刷卡-1111"]
    for client in (kid, gran, other, alone):
        assert client.post(f"/account/cards/{card}/delete").status_code == 403
    add_card(kid, "5555")
    with app.app_context():
        kids_card = PaymentCard.query.filter_by(last4="5555").one().id
    mom.post(f"/account/cards/{kids_card}/delete")
    assert options(kid) == ["刷卡-2483"]


def test_account_with_cards_can_be_deleted(mom, admin):  # noqa: F811
    add_card(add_user("alone"), "1111")
    admin.post(f"/admin/users/{user_id('alone')}/delete")
    assert "alone" not in usernames()
    with app.app_context():
        assert db.session.query(PaymentCard).count() == 0
