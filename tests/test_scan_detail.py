"""掃描明細測試（QR Code 皆為自行產生的虛構內容）。執行方式：python -m pytest tests"""
import base64
import io

import numpy as np
import pytest
from PIL import Image

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, export  # noqa: F401
from core.database import db
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.user import User
from services import qr_service
from services.export_service import Item, items_from_qr
from services.invoice_service import InvoiceService
from services.ocr_service import OCRService
from services.qr_service import QRService

HEAD = "AB12345678" + "1150106" + "1234" + "{sales:08x}" + "{total:08x}" + "00000000" + "12345678" + "A" * 24


def left_qr(items, count=2, total_count=2, code=1, total=379, sales=0):
    return HEAD.format(sales=sales, total=total) + f":**********:{count}:{total_count}:{code}:{items}"


class Barcode:
    def __init__(self, data):
        self.data = data if isinstance(data, bytes) else data.encode()


@pytest.fixture
def scan(monkeypatch):
    """讓照片「讀到」指定的 QR Code，走完整的 /invoice/scan 流程"""
    blank = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(blank, "PNG")
    picture = blank.getvalue()

    def run(client, *codes):
        monkeypatch.setattr(qr_service, "decode", lambda *args, **kwargs: [Barcode(code) for code in codes])
        response = client.post("/invoice/scan", data={"file": (io.BytesIO(picture), "a.png")})
        assert response.status_code == 200, response.get_json()
        return response.get_json()
    return run


def rows(result):
    return [(item.name, item.quantity, item.price, item.subtotal) for item in (Item(**i) for i in result["品項"])]


def reminders(result):
    return "".join(result["提醒"])


def save(client, result):
    response = client.post("/invoice/api/save_invoice", json=result)
    assert response.status_code == 200, response.get_json()
    return response.get_json()["detail_url"]


MILK, TISSUE = ("鮮 奶", 2, 90, 180), ("衛生紙", 1, 199, 199)


# ==================== 左右 QR Code 合併 ====================
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("left, right", [
    ("鮮 奶:2:90", "**衛生紙:1:199"),          # 斷在品項之間，沒有分隔符號
    ("鮮 奶:2:90:", "**衛生紙:1:199:"),
    ("鮮 奶:2:90", "**:衛生紙:1:199"),
    ("鮮 奶:2:90:", "**:衛生紙:1:199"),
    ("鮮 奶:2:90:衛", "**生紙:1:199"),         # 斷在品名中間
    ("鮮 奶:2:90:衛生紙:1:1", "**99"),         # 斷在單價中間
    ("鮮 奶:2:90:衛生紙:1:199:", "**"),        # 右方沒有內容
    ("", "**鮮 奶:2:90:衛生紙:1:199"),
])
def test_items_of_both_qr_codes_are_merged_in_any_order(scan, left, right, reverse):
    codes = [left_qr(left), right]
    result = scan(add_user("amy"), *(reversed(codes) if reverse else codes))
    assert rows(result) == [MILK, TISSUE]
    assert result["提醒"] == []


def test_missing_right_qr_tells_how_many_items_are_missing(scan):
    result = scan(add_user("amy"), left_qr("鮮 奶:2:90", count=5, total_count=5))
    assert rows(result) == [MILK]
    assert "共有 5 項，還有 4 項沒有讀到" in reminders(result) and "右邊的 QR Code" in reminders(result)


def test_items_that_do_not_fit_in_the_qr_codes_do_not_ask_for_a_new_photo(scan):
    result = scan(add_user("amy"), left_qr("鮮 奶:2:90", count=2, total_count=30), "**衛生紙:1:199")
    assert "還有 28 項沒有讀到" in reminders(result) and "放不下" in reminders(result)


def test_long_invoice_is_scanned_saved_and_exported_completely(scan):
    amy = add_user("amy")
    items = [f"有機 商品{n}:{n}.5:10" for n in range(1, 41)]
    total = sum(int((n + .5) * 10) for n in range(1, 41))
    result = scan(amy, "**" + ":".join(items[2:]), left_qr(":".join(items[:2]), 40, 40, total=total))
    assert len(rows(result)) == 40 and rows(result)[39] == ("有機 商品40", 40.5, 10, 405)
    assert result["提醒"] == []

    page = amy.get(save(amy, result)).get_data(as_text=True)
    assert "有機 商品1<" in page and "有機 商品40<" in page
    exported = export(amy, "items")
    assert [r["品項"] for r in exported] == [f"有機 商品{n}" for n in range(1, 41)]
    assert exported[39]["小計"] == "405"
    assert export(amy, "invoices")[0]["已取得品項數"] == "40"


@pytest.mark.parametrize("right", ["**@@@@", "**xx:yy:zz", "**::::", "**https://example.com", b"**\xff\xfe"])
def test_malformed_right_qr_keeps_the_left_items(scan, right):
    result = scan(add_user("amy"), left_qr("鮮 奶:2:90:"), right)
    assert rows(result) == [MILK]
    assert "還有 1 項沒有讀到" in reminders(result)


def test_two_invoices_in_one_photo_are_never_mixed(scan):
    first, second = left_qr("鮮 奶:2:90"), left_qr("毛巾:1:50").replace("AB12345678", "CD12345678")
    result = scan(add_user("amy"), first, second, "**衛生紙:1:199", "**湯匙:1:10")
    assert (result["發票號碼"], rows(result)) == ("AB12345678", [MILK])
    assert "不只一張發票" in reminders(result)


def test_other_qr_codes_are_ignored(scan):
    result = scan(add_user("amy"), "https://example.com", left_qr("鮮 奶:2:90"), "**衛生紙:1:199")
    assert rows(result) == [MILK, TISSUE]


def test_invoice_without_an_item_section_still_shows_its_header(scan):
    result = scan(add_user("amy"), HEAD.format(sales=0, total=379))
    assert (result["發票號碼"], result["推算總金額"], rows(result)) == ("AB12345678", 379, [])


# ==================== 中文編碼（真的產生並解碼 QR Code） ====================
def qr_photo(*codes):
    qrcode = pytest.importorskip("qrcode")
    images = []
    for data in codes:
        qr = qrcode.QRCode(border=5, box_size=4)
        qr.add_data(qrcode.util.QRData(data, mode=qrcode.util.MODE_8BIT_BYTE))
        qr.make()
        images.append(np.array(qr.make_image().convert("L")))
    height = max(image.shape[0] for image in images)
    return Image.fromarray(np.hstack([np.pad(image, ((0, height - image.shape[0]), (10, 10)), constant_values=255)
                                      for image in images])).convert("RGB")


@pytest.mark.parametrize("code, encoding", [(0, "cp950"), (1, "utf-8")])
@pytest.mark.parametrize("name", ["鮮奶茶", "許功蓋便當", "潤髮", "拿鐵咖啡大杯"])
def test_chinese_names_are_readable(code, encoding, name):
    photo = qr_photo(f"**{name}:1:199".encode(encoding), left_qr(f"{name}:2:90:", code=code).encode(encoding))
    result = QRService.decode_qrcode(photo)
    assert QRService.split_items(result["77個字元後的資料"]) == [(name, "2", "90"), (name, "1", "199")]


@pytest.mark.parametrize("cut", [0, 9, 20])
def test_base64_items_are_decoded_across_both_qr_codes(cut):
    body = base64.b64encode("鮮奶茶:2:90:衛生紙:1:199".encode()).decode()
    result = QRService.decode_qrcode(qr_photo(left_qr(body[:cut], code=2).encode(), f"**{body[cut:]}".encode()))
    assert QRService.split_items(result["77個字元後的資料"]) == [("鮮奶茶", "2", "90"), ("衛生紙", "1", "199")]


def test_invoices_saved_before_this_change_become_readable():
    body = base64.b64encode("鮮奶茶:2:90:衛生紙:1:199".encode()).decode()
    assert QRService.split_items(f":**********:2:2:2:{body}")[0] == ("鮮奶茶", "2", "90")
    garbled = "鮮奶茶".encode().decode("shift_jis")
    assert garbled != "鮮奶茶"
    assert QRService.split_items(f":**********:1:1:1:{garbled}:2:90:") == [("鮮奶茶", "2", "90")]


# ==================== 金額 ====================
def describe(total, sales, items="鮮奶:1:105"):
    return InvoiceService.describe(items_from_qr(f":*:1:1:1:{items}"), total, sales, "1")


@pytest.mark.parametrize("total, sales, expected", [
    (105, 100, (100, 5)),
    (105, "0", (None, None)),        # 店家沒有分開列出
    (105, None, (None, None)),
    (105, 105, (105, None)),
    (500, 100, (100, None)),         # 總金額被改過，相減不是稅額
])
def test_tax_is_shown_only_when_it_can_be_derived(total, sales, expected):
    detail = describe(total, sales)
    assert (detail["銷售額"], detail["稅額"]) == expected


def test_difference_between_items_and_total_is_a_reminder_not_an_error():
    [text] = describe(95, 0)["提醒"]
    assert "105 元" in text and "95 元" in text and "不一定是錯誤" in text
    assert describe(105, 0)["提醒"] == []
    assert describe(105, 100, "鮮奶:1:100")["提醒"] == []             # 單價未稅
    assert describe(95, 0, "鮮奶:1:105:折扣:1:-10")["提醒"] == []


def test_unreadable_quantity_is_reported():
    assert "1 項的數量或單價沒有讀到" in describe(105, 0, "鮮奶:?:105")["提醒"][0]


# ==================== 文字辨識 ====================
def test_ocr_result_shows_text_without_inventing_items(scan, monkeypatch):
    monkeypatch.setattr(OCRService, "ocr_process", lambda image: "鮮奶 2 90\n總計 180")
    result = scan(add_user("amy"))
    assert result["OCR文字"] == "鮮奶 2 90\n總計 180"
    assert (rows(result), result["辨識方法"]) == ([], "AI-OCR")


def test_unreadable_photo_can_be_filled_in_by_hand(scan, monkeypatch):
    monkeypatch.setattr(OCRService, "ocr_process", lambda image: None)
    amy = add_user("amy")
    result = scan(amy)
    assert result["辨識方法"] == "手動輸入"
    url = save(amy, {**result, "單據種類": "receipt", "發票號碼": "", "開立日期": "2026-01-06", "推算總金額": "50"})
    page = amy.get(url).get_data(as_text=True)
    assert "手動輸入" in page and "沒有讀到" in page and "這張單據沒有品項" in page


# ==================== 已儲存發票的明細頁 ====================
def test_saved_detail_shows_the_same_information(scan):
    amy = add_user("amy")
    result = scan(amy, left_qr("<b>鮮奶</b>:2:90", total=379, sales=361), "**衛生紙:1:199")
    page = amy.get(save(amy, result)).get_data(as_text=True)
    for text in ("AB12345678", "2026-01-06", "379", "361", "18", "12345678", "一般消費者", "1234",
                 "衛生紙", "生活用品", "amy", "記錄時間"):
        assert text in page, text
    assert "&lt;b&gt;鮮奶&lt;/b&gt;" in page and "<b>鮮奶" not in page
    assert "A" * 24 not in page


def test_detail_access(scan):
    kid = add_user("kid", "許家", FamilyRole.CHILD)
    url = save(kid, scan(kid, left_qr("鮮 奶:2:90"), "**衛生紙:1:199"))
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    viewer = add_user("viewer", "許家", FamilyRole.VIEWER)
    left = add_user("left", "許家", FamilyRole.CHILD)
    other = add_user("other", "林家", FamilyRole.PARENT)
    single = add_user("single")
    with app.app_context():
        member = FamilyMember.query.join(User).filter(User.username == "left").one()
        member.is_active = False
        db.session.commit()

    assert [c.get(url).status_code for c in (kid, mom, viewer)] == [200, 200, 200]
    assert [c.get(url).status_code for c in (left, other, single)] == [404, 404, 404]
    assert "/auth/login" in app.test_client().get(url).location
    assert kid.get("/invoice/999999").status_code == 404

    with app.app_context():
        db.session.query(InvoiceRecord).one().is_deleted = True
        db.session.commit()
    assert kid.get(url).status_code == 404


def test_user_without_a_family_can_open_their_own_invoice(scan):
    amy = add_user("amy")
    assert amy.get(save(amy, scan(amy, left_qr("鮮 奶:2:90")))).status_code == 200


# ==================== 一讀到就說家裡已經存過 ====================
def test_scan_says_at_once_that_the_family_already_saved_this_invoice(scan):
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    dad = add_user("dad", "許家", FamilyRole.PARENT)
    code = left_qr("鮮奶:2:90:吐司:1:199")
    first = scan(mom, code)
    assert "已經存過" not in reminders(first)
    save(mom, first)
    assert "家人已經存過這張發票" in reminders(scan(dad, code))
    assert "這張發票已經存過了" in reminders(scan(mom, code))
