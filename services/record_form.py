# services/record_form.py
"""
單據表單：掃描頁與編輯頁共用。

- scanned_form、saved_form 準備表單一開始的內容，兩者格式相同，也就是 static/js/record-form.js 的 data
- parse_record、scan_originals 檢查表單送回來的 JSON。資料來自瀏覽器，一律當成不可信；
  檢查不過時丟出 RecordError，內容就是要給使用者看的話
"""
import json
import re
import unicodedata
from dataclasses import asdict
from datetime import timedelta

from database.models.invoice import InvoiceRecord
from services import stats_service
from services.document_kinds import DOCUMENT_KINDS
from services.export_service import CATEGORY_LABELS, items_from_qr, make_item, read_items
from services.invoice_fields import NO_NUMBER, to_document_num, to_iso_date, to_number
from services.invoice_service import InvoiceService, method_label
from services.payment import BILLING_CYCLES, METHODS, NEW_CARD, choose_payment

MAX_ITEMS = 200
MAX_NAME = 200
MAX_CARD_NAME = 20
MAX_AMOUNT = 9_999_999
OLD_AFTER_DAYS = 366        # 日期比這更早時先問使用者，可能是年份打錯

# 掃描讀到、使用者不能修改的原文：{JSON 的名稱: 資料庫欄位}
ORIGINALS = {
    "隨機碼": "random_code", "銷售額": "sales_amount", "AES加密": "aes_encode",
    "77個字元後的資料": "after77_data", "營業人使用區": "free_usage", "品項筆數": "item_count",
    "品項總筆數": "total_item_count", "編碼類型": "code_type", "辨識方法": "method",
}


class RecordError(ValueError):
    """填寫的內容不能儲存；訊息是給使用者看的"""


# ==================== 表單一開始的內容 ====================
METHOD_REMINDERS = {
    "AI-OCR": "沒有讀到 QR Code，以下是文字辨識的結果，金額常會出錯，請對照紙本。",
    "手動輸入": "這張照片讀不到內容，請換一張清楚的照片，或直接自己填寫。",
}


def scanned_form(scan, cards=()):
    """InvoiceService.recognize 的結果，加上表單需要的內容；讀不到的留空。cards 是可以選的信用卡"""
    method = scan.get("辨識方法", "手動輸入")
    number = to_document_num(scan.get("發票號碼"))
    total = to_number(scan.get("推算總金額"))
    items = items_from_qr(scan.get("77個字元後的資料"))
    detail = InvoiceService.describe(items, total, scan.get("銷售額"), scan.get("品項總筆數"), scan.get("已讀右方QR"))
    reminders = [METHOD_REMINDERS[method]] if method in METHOD_REMINDERS else []
    if scan.get("照片中發票數", 1) > 1:
        reminders.append("照片裡不只一張發票，這裡只讀了其中一張，右邊 QR Code 的品項也沒有加入。請一次拍一張。")
    return {
        **scan,
        "辨識方法": method,
        "發票號碼": None if number == NO_NUMBER else number,
        "開立日期": to_iso_date(scan.get("開立日期")),
        "推算總金額": total,
        **(choose_payment(scan["付款線索"], cards) if scan.get("付款線索") else {}),
        "品項": [asdict(item) for item in items],
        "整張分類": scan.get("分類") if scan.get("分類") != "OTHER" else None,
        "提醒": [*reminders, *detail["提醒"]],
        "更多資料": _facts(method, scan.get("隨機碼"), detail),
    }


def saved_form(invoice):
    """已儲存的單據；以前存的日期或金額看不懂時留空，另外附上原文"""
    items = read_items(invoice)
    day, total = to_iso_date(invoice.invoice_date), to_number(invoice.total_amount)
    detail = InvoiceService.describe(items, total, invoice.sales_amount, invoice.total_item_count)
    unreadable = {"開立日期": invoice.invoice_date if day is None else None,
                  "推算總金額": invoice.total_amount if total is None else None}
    return {
        "版本": version(invoice),
        "單據種類": invoice.document_kind,
        "發票號碼": None if invoice.invoice_num == NO_NUMBER else invoice.invoice_num,
        "店名": invoice.shop_name,
        "開立日期": day,
        "推算總金額": total,
        "賣方統編": invoice.seller_invoice_num,
        "付款人": invoice.payer_id,
        "付款方式": invoice.payment_method,
        "買方統編": invoice.buyer_invoice_num,
        "品項": [asdict(item) for item in items],
        "整張分類": invoice.category,
        "細項": invoice.sub_category,
        "給誰用": invoice.for_whom,
        "繳費週期": invoice.billing_cycle if invoice.billing_cycle in BILLING_CYCLES else None,
        "更多資料": _facts(invoice.method, invoice.random_code, detail),
        "看不懂的原文": {name: text for name, text in unreadable.items() if text},
        "以前寫的品項": None if items else invoice.items_detail,
    }


def version(invoice):
    """這張單據最後修改的時間；送回來時不一樣，代表編輯的時候別人也改過"""
    return invoice.updated_at.isoformat() if invoice.updated_at else ""


def _facts(method, random_code, detail):
    """「更多資料」裡只能看的內容；沒有的就不列出來"""
    facts = [("讀取方式", method_label(method)), ("隨機碼", random_code)]
    facts += [(name, f"{detail[key]:,}") for name, key in (("銷售額（未稅）", "銷售額"), ("稅額", "稅額"))
              if detail[key] is not None]
    return [fact for fact in facts if fact[1]]


# ==================== 檢查送回來的內容 ====================
def parse_record(data):
    """檢查表單送來的 JSON，回傳 {資料庫欄位: 值}"""
    if not isinstance(data, dict):
        raise RecordError("沒有收到單據資料，請重新整理頁面後再試")
    kind = data.get("單據種類")
    if not isinstance(kind, str) or kind not in DOCUMENT_KINDS:
        raise RecordError("請選擇單據種類")
    day = _parse_date(data.get("開立日期"))
    items = _parse_items(data.get("品項"))
    total = _parse_total(data.get("推算總金額"), refund_allowed=not items)
    category = _parse_category(data.get("整張分類"))
    return {
        "document_kind": kind,
        "invoice_num": _limited(to_document_num(_text(data.get("發票號碼"))), "號碼", "invoice_num"),
        "invoice_date": day,
        "total_amount": str(total),
        "shop_name": _limited(_text(data.get("店名")), "店名", "shop_name") or None,
        "seller_invoice_num": _limited(_text(data.get("賣方統編")), "賣方統編", "seller_invoice_num") or None,
        "buyer_invoice_num": _limited(_text(data.get("買方統編")), "買方統編", "buyer_invoice_num") or None,
        "items_json": json.dumps([asdict(item) for item in items], ensure_ascii=False),
        "category": None if items else category,
        "sub_category": _limited(_text(data.get("細項")), "分類小項", "sub_category") or None,
        "for_whom": _parse_for_whom(data.get("給誰用")),
        "billing_cycle": _parse_cycle(data.get("繳費週期")),
    }


def _parse_cycle(value):
    """繳費週期：沒有填是「不是固定帳單」（NULL）；只接受 BILLING_CYCLES 的 key"""
    if value in (None, ""):
        return None
    if not isinstance(value, str) or value not in BILLING_CYCLES:
        raise RecordError("繳費週期不正確，請重新選擇")
    return value


WHOLE_FAMILY = "全家"


def _parse_for_whom(value):
    """給誰用；沒有填或填「全家」都記成 NULL"""
    text = _limited(_text(value), "給誰用", "for_whom")
    return None if text in ("", WHOLE_FAMILY) else text


def parse_payer(data, allowed, default):
    """付錢的人的 user_id；沒有填時用 default，只能選 allowed 裡的人"""
    value = data.get("付款人")
    if value in (None, ""):
        return default
    payer = {str(user_id): user_id for user_id in allowed}.get(_text(value))
    if payer is None:
        raise RecordError("付款人不在家庭裡，請重新選擇")
    return payer


def parse_payment(data, allowed):
    """
    回傳 (付款方式的文字, 新的信用卡)；沒有選是 (None, None)。
    allowed 是除了 METHODS 以外可以選的卡片。選「新增信用卡」時文字是 None，信用卡是 (末四碼, 名稱)
    """
    chosen = _text(data.get("付款方式"))
    if chosen == NEW_CARD:
        return None, parse_card(data.get("新卡末四碼"), data.get("新卡名稱"))
    if chosen and chosen not in METHODS and chosen not in allowed:
        raise RecordError("這個付款方式已經不在清單裡，請重新選擇")
    return chosen or None, None


def parse_card(last4, name):
    """檢查信用卡的末四碼與名稱"""
    last4, name = unicodedata.normalize("NFKC", _text(last4)), _text(name)
    if not re.fullmatch(r"[0-9]{4}", last4):
        raise RecordError("請填信用卡的末四碼，是 4 個數字")
    if len(name) > MAX_CARD_NAME:
        raise RecordError(f"信用卡名稱最多 {MAX_CARD_NAME} 個字")
    if len(re.sub(r"\D", "", name)) > 6:
        raise RecordError("信用卡名稱裡的數字太多了。為了安全，請不要填完整卡號")
    return last4, name


def scan_originals(data):
    """掃描原文照存；使用者改不了，所以超過欄位長度時只截短，不要求修改"""
    values = {column: _clean(data.get(name))[:_length(column)] or None for name, column in ORIGINALS.items()}
    return {**values, "method": values["method"] or "手動輸入"}


def _clean(value):
    """只接受文字與數字，並去掉無法存進資料庫的字元；其他型別當作沒有填"""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return str(value).replace("\0", "").encode("utf-8", "ignore").decode()


def _text(value):
    """使用者填的一行字：去掉頭尾空白，中間連續的空白併成一個"""
    return " ".join(_clean(value).split())


def _length(column):
    return InvoiceRecord.__table__.c[column].type.length


def _limited(text, name, column):
    if len(text) > _length(column):
        raise RecordError(f"{name}最多 {_length(column)} 個字")
    return text


def _parse_date(value):
    if not _text(value):
        raise RecordError("請填寫日期和總金額")
    day = to_iso_date(value)
    if day is None:
        raise RecordError("日期看不懂，例如 2026-01-06 或 115/1/6")
    if day > (stats_service.today() + timedelta(days=1)).isoformat():
        raise RecordError("日期還沒到，請再檢查一次")
    return day


def ask_about_date(day):
    """日期很久以前時要問使用者的話，不用問時回傳 None"""
    if day >= (stats_service.today() - timedelta(days=OLD_AFTER_DAYS)).isoformat():
        return None
    year, month, date = day.split("-")
    return f"日期是 {int(year)} 年 {int(month)} 月 {int(date)} 日，超過一年了，請看一下年份有沒有打錯。沒有錯的話，請按「照樣儲存」。"


def _parse_total(value, refund_allowed=False):
    """總金額；沒有品項的單據可以是負數（退款），有品項時負數要記成折扣品項"""
    if not _text(value):
        raise RecordError("請填寫日期和總金額")
    total = to_number(value)
    if total is None:
        raise RecordError("總金額必須是數字，例如 379")
    if abs(total) > MAX_AMOUNT:
        raise RecordError(f"總金額最多 {MAX_AMOUNT:,}")
    if total < 0 and not refund_allowed:
        raise RecordError("有品項的單據總金額不能是負數；退款請刪掉品項，只留總金額和分類")
    return total


def _parse_category(value):
    if value in (None, ""):
        return None
    if not isinstance(value, str) or value not in CATEGORY_LABELS:
        raise RecordError("分類不正確，請重新選擇")
    return value


def _parse_items(rows):
    rows = [] if rows is None else rows
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RecordError("品項資料不正確，請重新整理頁面後再試")
    if len(rows) > MAX_ITEMS:
        raise RecordError(f"品項最多 {MAX_ITEMS} 項")
    return [_parse_item(f"第 {position} 項", row) for position, row in enumerate(rows, 1)]


def _parse_item(which, row):
    name = _text(row.get("name"))
    if not name:
        raise RecordError(f"{which}沒有品名，不需要的話請刪除")
    if len(name) > MAX_NAME:
        raise RecordError(f"{which}的品名最多 {MAX_NAME} 個字")
    quantity, price = (_parse_item_number(f"{which}的{label}", row.get(key))
                       for key, label in (("quantity", "數量"), ("price", "單價")))
    return make_item(name, quantity, price, _parse_category(row.get("category")))


def _parse_item_number(which, value):
    if value in (None, ""):
        return None
    number = to_number(value)
    if number is None:
        raise RecordError(f"{which}必須是數字")
    if abs(number) > MAX_AMOUNT:
        raise RecordError(f"{which}太大，請再檢查一次")
    return number
