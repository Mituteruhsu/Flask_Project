# services/export_service.py
"""
匯出服務：把發票整理成表格，再輸出成檔案。

表格 (ExportTable) 與輸出格式分開。之後要直接寫入 Google Sheet，
只需要新增一個接收 ExportTable 的函式，不用改發票資料或表格內容。
"""
import csv
import io
from dataclasses import dataclass

from services.ai_parser_service import AIParserService
from services.invoice_fields import to_iso_date, to_number
from services.qr_service import QRService

CATEGORY_LABELS = {
    "FOOD": "飲食",
    "CLOTHING": "服飾",
    "MEDICAL": "醫療",
    "HOUSING": "居住",
    "HOUSEHOLD_GOODS": "生活用品",
    "TRANSPORT": "交通",
    "EDUCATION": "教育",
    "ENTERTAINMENT": "娛樂",
    "FINANCE": "金融",
    "OTHER": "其他",
}


@dataclass(frozen=True)
class ExportTable:
    header: list
    rows: list


def _invoice_date(invoice):
    """回傳 (日期, 月份)；無法判斷的日期保留原文，月份留空。"""
    iso = to_iso_date(invoice.invoice_date)
    return (iso, iso[:7]) if iso else (invoice.invoice_date, None)


def parse_items(after77):
    """從 QR 的 77 碼後資料取得 [(品名, 數量, 單價, 小計)]"""
    items = []
    for name, quantity, price in QRService.split_items(after77):
        quantity, price = to_number(quantity), to_number(price)
        known = quantity is not None and price is not None
        items.append((name, quantity, price, to_number(round(quantity * price, 2)) if known else None))
    return items


def category_label(name):
    """依品名判斷中文分類"""
    return CATEGORY_LABELS[AIParserService.classify_detail({"品項明細": name})["分類"]]


def full_table(invoices):
    """
    整張表：一個品項一列，沒有品項的發票也有一列。
    整張發票才有的數字只寫在該張的第一列，直接加總就是正確的花費，不會因為品項多而重複計算。
    """
    rows = []
    for invoice in invoices:
        day, month = _invoice_date(invoice)
        items = parse_items(invoice.after77_data)
        totals = [to_number(invoice.total_amount), to_number(invoice.total_item_count), len(items)]
        for position, (name, quantity, price, subtotal) in enumerate(items or [(None,) * 4]):
            rows.append([
                invoice.id, invoice.invoice_num, day, month,
                *(totals if position == 0 else [None] * len(totals)),
                name, quantity, price, subtotal, category_label(name) if name else None,
                invoice.seller_invoice_num, invoice.buyer_invoice_num,
                invoice.owner.username, invoice.method,
            ])
    return ExportTable(
        ["發票編號", "發票號碼", "日期", "月份", "發票總金額", "品項總筆數", "已取得品項數",
         "品項", "數量", "單價", "小計", "分類", "賣方統編", "買方統編", "記錄人", "辨識方法"],
        rows,
    )


def _safe_cell(value):
    """品名來自外部發票，開頭若是公式符號，試算表會當成公式執行，因此加上單引號。"""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def to_csv(table):
    """輸出含 BOM 的 UTF-8 CSV，Excel 與 Google Sheet 都能正確顯示中文。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(table.header)
    writer.writerows([_safe_cell(cell) for cell in row] for row in table.rows)
    return buffer.getvalue().encode("utf-8-sig")
