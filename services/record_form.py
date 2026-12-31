# services/record_form.py
"""
單據表單：掃描後儲存與編輯共用同一套檢查。
資料來自瀏覽器，一律當成不可信；檢查不過時丟出 RecordError，內容就是要給使用者看的話。
"""
import json
from dataclasses import asdict
from datetime import timedelta

from database.models.invoice import InvoiceRecord
from services import stats_service
from services.document_kinds import DOCUMENT_KINDS
from services.export_service import CATEGORY_LABELS, make_item
from services.invoice_fields import NO_NUMBER, to_document_num, to_iso_date, to_number

MAX_ITEMS = 200
MAX_NAME = 200
MAX_AMOUNT = 9_999_999

# 掃描讀到、使用者不能修改的原文：{JSON 的名稱: 資料庫欄位}
ORIGINALS = {
    "隨機碼": "random_code", "銷售額": "sales_amount", "AES加密": "aes_encode",
    "77個字元後的資料": "after77_data", "營業人使用區": "free_usage", "品項筆數": "item_count",
    "品項總筆數": "total_item_count", "編碼類型": "code_type", "辨識方法": "method",
}


class RecordError(ValueError):
    """填寫的內容不能儲存；訊息是給使用者看的"""


def parse_record(data):
    """檢查表單送來的 JSON，回傳 {資料庫欄位: 值}"""
    if not isinstance(data, dict):
        raise RecordError("沒有收到單據資料，請重新整理頁面後再試")
    kind = data.get("單據種類")
    if not isinstance(kind, str) or kind not in DOCUMENT_KINDS:
        raise RecordError("請選擇單據種類")
    day = _parse_date(data.get("開立日期"))
    total = _parse_total(data.get("推算總金額"))
    items = _parse_items(data.get("品項"))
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
    }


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


def _parse_total(value):
    if not _text(value):
        raise RecordError("請填寫日期和總金額")
    total = to_number(value)
    if total is None:
        raise RecordError("總金額必須是數字，例如 379")
    if not 0 <= total <= MAX_AMOUNT:
        raise RecordError(f"總金額要在 0 到 {MAX_AMOUNT:,} 之間")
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
