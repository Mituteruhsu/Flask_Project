# services/invoice_fields.py
"""發票欄位的共用轉換：把 QR / OCR / 使用者輸入的文字，轉成可以計算的日期與數字。"""
import re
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
