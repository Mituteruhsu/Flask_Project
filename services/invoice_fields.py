# services/invoice_fields.py
"""發票欄位的共用轉換：把 QR / OCR / 使用者輸入的文字，轉成可以計算的日期與數字。"""
import re
import unicodedata
from datetime import date

_COMPACT_DATE = re.compile(r"(\d{3,4})(\d{2})(\d{2})")
_SEPARATED_DATE = re.compile(r"(\d{2,4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?")


def to_iso_date(value):
    """民國 (1150106、115/1/6) 或西元 (20260106、2026-01-06) 轉成 YYYY-MM-DD，無法判斷時回傳 None。"""
    text = str(value or "").strip()
    match = _COMPACT_DATE.fullmatch(text) or _SEPARATED_DATE.fullmatch(text)
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups())
    if year < 1000:
        year += 1911
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def to_number(value):
    """'NT$ 3,346'、'90.0' 轉成數字，無法判斷時回傳 None。"""
    text = re.sub(r"NT\$|[$,\s元]", "", str(value if value is not None else ""), flags=re.I)
    if not re.fullmatch(r"-?\d+(\.\d+)?", text):
        return None
    number = float(text)
    return int(number) if number.is_integer() else number


NO_NUMBER = "NA"
_NO_NUMBER_WORDS = {"", "NA", "N/A", "N.A.", "N.A", "無", "沒有", "無號碼", "未偵測到", "NONE", "NULL"}


def normalize_invoice_num(value):
    """'ab-12345678' 轉成 'AB12345678'；查詢時用，空的代表沒有這個條件"""
    return str(value or "").strip().upper().replace("-", "")


def to_document_num(value):
    """要存進資料庫的號碼；沒有號碼的單據一律記成 NA"""
    text = re.sub(r"[\s-]", "", unicodedata.normalize("NFKC", str(value or ""))).upper()
    return NO_NUMBER if text in _NO_NUMBER_WORDS else text
