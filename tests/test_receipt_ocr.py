"""收據 OCR 文字的解析與品項分類。收據內容皆為虛構。執行方式：python -m pytest tests"""
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.ai_parser_service import AIParserService
from services.image_service import ImageService
from services.ocr_service import OCRService

MISSING = "未偵測到"


def field(name, text):
    return AIParserService.parse(text)[name]


def test_whole_receipt():
    result = AIParserService.parse("""幸福超市
電子發票證明聯
115年01-02月
AB-12345678
2026-01-15 18:20:33
鮮奶   1x   92   92
衛生紙   1x   1,199   1,199 T
合計 2項   1.291
現金   2,000
找零   709
0800123456""")
    assert (result["發票號碼"], result["開立日期"], result["推算總金額"]) == ("AB-12345678", "20260115", "1291")
    assert result["辨識方法"] == "AI-OCR"


@pytest.mark.parametrize("text, expected", [
    ("AB12345678", "AB-12345678"),
    ("<GUI>AB12345678", "AB-12345678"),
    ("發票號碼：ＡＢ－１２３４５６７８", "AB-12345678"),
    ("AB-12345678\n存根 AB12345678", "AB-12345678"),
    # 下列都不是發票號碼，或無法判斷是哪一個
    ("TEL 22345678", MISSING),
    ("No 12345678", MISSING),
    ("AB1234567890123456", MISSING),
    ("AB12345678\nCD87654321", MISSING),
    ("統編 12345678", MISSING),
])
def test_invoice_number(text, expected):
    assert field("發票號碼", text) == expected


@pytest.mark.parametrize("text, expected", [
    ("2026/01/06", "20260106"),
    ("01/06/2026", "20260106"),
    ("115/01/06", "20260106"),
    ("115年1月6日", "20260106"),
    ("2026/01/0613:58", "20260106"),
    # 斜線被看成 7 或 1，後面接著時間
    ("0170672026 13:58", "20260106"),
    ("2026101106 13:58", "20260106"),
    # 有時間的日期優先；期限不是消費日期
    ("2025/12/31\n2026/01/06 13:58", "20260106"),
    ("2026/01/06\n有效期限 2026/02/28", "20260106"),
    # 下列無法判斷
    ("0170672026", MISSING),
    ("115年01-02月", MISSING),
    ("115年11-12月", MISSING),
    ("2026/13/45", MISSING),
    ("26/01/06", MISSING),
    ("02-2720-1234", MISSING),
    ("2026/01/06\n2026/01/07", MISSING),
    ("優惠券兌換期限 2026/01/31", MISSING),
])
def test_date(text, expected):
    assert field("開立日期", text) == expected


@pytest.mark.parametrize("text, kind", [
    ("電子發票證明聯\nAB-12345678\n總計 105", "invoice"),
    ("電子發票證明聯\n品名 數量 單價 小計\n總計 105", "invoice"),             # 號碼沒讀到
    ("收銀機統一發票\n二聯式收執聯\n合計 105", "invoice"),
    ("統一發票（三聯式）\n買受人 林府\n統一編號 12345678\n品名 數量 單價\n總計 105", "invoice"),
    ("AB-12345678\nVISA 卡號 1234\n授權碼 012345\n刷卡金額 105", "invoice"),  # 用信用卡付的發票
    ("免用統一發票收據\n買受人 林府\n品名 數量 單價 小計\n合計 500", "receipt"),
    ("免開統一发票收据\n合計 500", "receipt"),                                # 認成簡體字
    ("收據\n品名 數量 單價 小計\n總計 500", "receipt"),
    ("醫療費用收據\n掛號費 150\n實收 350", "receipt"),
    ("水費缴费通知單\n缴費期限 115/12/31", "receipt"),
    ("送貨單\n品名 數量 單價 小計\n第三聯 客戶存查", "triplicate"),
    ("維修單\n工資 1 1000 1000\n總金額 1,500", "triplicate"),
    ("估價單\n品名 數量 單價\n總計 1,500", "triplicate"), ("三聯單\n總計 300", "triplicate"),
    ("持卡人存根\n卡號 1234\n授權碼 012345\n金額 1,280", "other"),
    ("交易明細\n品名 數量 單價 小計\n總計 105", "other"),
    ("訂單編號 A0001\n配送方式 宅配\n總金額 990", "other"),
    ("謝謝光臨\n歡迎再來", None),                                            # 看不出來就讓使用者自己選
    ("統一編號 12345678\n0912345678", None),
])
def test_document_kind(text, kind):
    assert field("單據種類", text) == kind


def test_future_date_is_a_misread():
    future = date.today() + timedelta(days=40)
    assert field("開立日期", future.strftime("%Y/%m/%d 12:00")) == MISSING


@pytest.mark.parametrize("text, expected", [
    ("總金額 (T)     1,234", "1234"),
    # 千分位逗號被看成句點
    ("總金額 (T)     1.234", "1234"),
    ("金额(Amount)： NT$   1. 234", "1234"),
    ("總計 1,234,567", "1234567"),
    ("TOTAL $390.00", "390"),
    ("合 計：＄３９０元", "390"),
    ("總計 TOTAL 390", "390"),
    ("合計 3 項 390", "390"),
    ("合計 390 TX", "390"),
    ("應稅 371 稅額 19 總計 390", "390"),
    ("實付金額 390", "390"),
    # 折扣後的總計優先於合計
    ("合計 400\n折扣 -10\n總計 390", "390"),
    ("Subtotal 400\nTotal 390", "390"),
    # 旁邊拍到另一張收據時，只採用緊跟幣別符號的數字
    ("金額 NT$ 1,234    265", "1234"),
    # 點數折抵後的實付不是消費總額
    ("金額 NT$ 1,234\n實付金額 NT$     109\n抵扣金額 NT$ 1,234", "1234"),
])
def test_amount(text, expected):
    assert field("推算總金額", text) == expected


@pytest.mark.parametrize("text", [
    "合計 400\n折扣 -10\n總計",          # 總計漏讀時，不可改用折扣前的合計
    "合計 400\n折扣 -10\n總計 3 90",
    "鮮奶 92\n109",                      # 沒有標籤的數字
    "總計\n現金 500\n找零 110",          # 總計的數字沒讀到
    "總計 390\n總計 520",                # 互相矛盾
    "合計 3    390",                     # 可能是數量加金額
    "總計 1 234", "總計 NT$1   234", "總計 1,   234", "總計 1 .234",   # 金額被拆開
    "總計 12.34", "總計 1,23",           # 讀壞的數字
    "總計 -390", "總計 0", "總計 39O",
    "折扣合計 50", "商品數小計=12", "合計數量 5", "累計金額 9,999",
    "合計 1,000\n營業稅 50",             # 未稅金額
    "實付金額 109\n本次抵扣金額 NT$ 1,2",
])
def test_doubtful_amount_is_left_blank(text):
    assert field("推算總金額", text) == MISSING


def test_image_without_text_gives_a_falsy_result():
    blank = Image.new("RGB", (200, 200), "white")
    assert not OCRService.ocr_process(blank)


@pytest.mark.parametrize("angle", [0, 4, -4, 180, 184])
def test_label_and_amount_stay_on_one_line_however_the_photo_is_held(angle):
    page = Image.new("RGB", (900, 700), "white")
    draw, font = ImageDraw.Draw(page), ImageFont.load_default(36)
    for y, (left, right) in enumerate([("AB-12345678", "2026/01/15"), ("Milk", "92"), ("Bread", "298"), ("TOTAL", "390")]):
        draw.text((100, 200 + y * 70), left, "black", font)
        draw.text((800, 200 + y * 70), right, "black", font, anchor="ra")
    photo = page.rotate(angle, Image.BICUBIC, fillcolor="white")
    rows = [row.split("\t") for row in OCRService.ocr_process(photo).splitlines()]
    assert rows == [["AB-12345678", "2026/01/15"], ["Milk", "92"], ["Bread", "298"], ["TOTAL", "390"]]


@pytest.mark.parametrize("size", [(1, 1), (1, 4000), (3000, 10)])
def test_a_strip_of_an_image_is_not_blown_up(size):
    assert OCRService.ocr_process(Image.new("RGB", size, (200, 200, 200))) is None


def test_phone_photo_is_turned_upright(tmp_path):
    photo = Image.new("RGB", (60, 40), "white")
    photo.paste("black", (0, 0, 30, 40))        # 左半邊是黑的
    exif = Image.Exif()
    exif[0x0112] = 6                            # 手機直拍：要順時針轉 90 度
    photo.save(tmp_path / "a.jpg", exif=exif)
    upright = ImageService.preprocess_image(tmp_path / "a.jpg")
    assert upright.size == (40, 60)
    assert upright.getpixel((20, 5))[0] < 50 and upright.getpixel((20, 55))[0] > 200


def test_16_bit_scan_keeps_its_contrast(tmp_path):
    Image.fromarray(np.array([[0, 30000, 65535]], dtype=np.uint16)).save(tmp_path / "a.png")
    page = ImageService.preprocess_image(tmp_path / "a.png")
    assert [page.getpixel((x, 0)) for x in range(3)] == [(0, 0, 0), (116, 116, 116), (255, 255, 255)]


@pytest.mark.parametrize("name, category", [
    ("鮮奶", "FOOD"), ("鮮 奶", "FOOD"), ("牛奶", "FOOD"), ("御飯糰", "FOOD"), ("茶葉蛋", "FOOD"),
    ("無糖綠茶", "FOOD"), ("雞胸肉", "FOOD"), ("拿鐵", "FOOD"), ("牛奶糖", "FOOD"),
    ("洗衣精", "HOUSEHOLD_GOODS"), ("洗衣精補充包", "HOUSEHOLD_GOODS"), ("衛生紙", "HOUSEHOLD_GOODS"),
    ("咖啡濾紙", "HOUSEHOLD_GOODS"), ("餐巾紙", "HOUSEHOLD_GOODS"), ("紙尿褲", "HOUSEHOLD_GOODS"),
    ("蜂蜜香皂", "HOUSEHOLD_GOODS"), ("保險套", "HOUSEHOLD_GOODS"), ("酒精", "HOUSEHOLD_GOODS"),
    ("發熱衣", "CLOTHING"), ("運動鞋", "CLOTHING"), ("感冒藥", "MEDICAL"), ("醫療口罩", "MEDICAL"),
    ("95無鉛汽油", "TRANSPORT"), ("停車費", "TRANSPORT"), ("高鐵車票", "TRANSPORT"),
    ("電影票", "ENTERTAINMENT"), ("電費", "HOUSING"), ("旅遊保險", "FINANCE"),
    ("神秘商品", "OTHER"), ("", "OTHER"),
])
def test_item_category(name, category):
    assert AIParserService.classify_detail({"品項明細": name})["分類"] == category


def test_receipt_category_follows_most_items():
    assert field("分類", "衛生紙 199\n蘋果 90\n鮮奶 92") == "FOOD"
    assert field("分類", "幸福銀行\n金額 390") == "OTHER"


# ==================== 店名與沒有品名時的分類 ====================
@pytest.mark.parametrize("text, shop", [
    ("全聯福利中心 中山店\n2026-01-15\n合計 350", "全聯福利中心"),
    ("聯合信用卡處理中心\n特約商店名稱：巷口麵店\n金額 NT$120", "巷口麵店"),
    ("MERCHANT NAME\n幸福超市\nAMOUNT 777", "幸福超市"),
    ("幸福超市\n電子發票證明聯\n合計 92", "幸福超市"),
    ("2027-11-05 12:00\n合計 80", None),                       # 日期裡的 7-11 不是超商
    ("幸福銀行\n金額 390", None),
    ("聯合信用卡處理中心\n商店 小島咖啡館\n金額 55", "小島咖啡館"),      # 「商店」兩個字不算店名
    ("台中油飯專賣店\n合計 120", "台中油飯專賣店"),                   # 不是台灣中油
    ("巷口麵店\n刷富邦好市多聯名卡\n金額 300", "巷口麵店"),           # 卡片上的店名不是在哪裡買的
    ("小島咖啡店\n1\n2\n3\n全聯禮券 可折抵", "小島咖啡店"),
])
def test_shop_name_is_read_only_when_clear(text, shop):
    assert AIParserService.find_shop(text) == shop


@pytest.mark.parametrize("text, category", [
    ("全聯福利中心\n刷卡金額 777", "FOOD"),
    ("台灣中油 加油站\n金額 1,200", "TRANSPORT"),
    ("屈臣氏\n合計 399", "HOUSEHOLD_GOODS"),
    ("大樹藥局\n合計 250", "MEDICAL"),
    ("幸福銀行\n金額 390", "OTHER"),
    ("台中油飯專賣店\n合計 120", "FOOD"),                  # 油飯是吃的，不是加油
    ("刷卡單\n富邦好市多聯名卡\n金額 300", "OTHER"),
])
def test_receipt_without_items_is_classified_by_its_shop(text, category):
    result = AIParserService.parse(text)
    assert result["分類"] == category
