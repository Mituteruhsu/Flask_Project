# services/export_service.py
"""
匯出服務：把發票整理成表格，再輸出成檔案。

表格 (ExportTable) 與輸出格式分開。之後要直接寫入 Google Sheet，
只需要新增一個接收 ExportTable 的函式，不用改發票資料或表格內容。
"""
import csv
import io
import json
from collections import defaultdict
from dataclasses import dataclass

from services.ai_parser_service import AIParserService
from services.document_kinds import DOCUMENT_KINDS
from services.invoice_fields import to_iso_date, to_number
from services.payment import cycle_label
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
UNCATEGORIZED = "未分類"
FORMER_MEMBER = "以前的家人"


@dataclass(frozen=True)
class ExportTable:
    header: list
    rows: list


def _invoice_date(invoice):
    """回傳 (日期, 月份)；無法判斷的日期保留原文，月份留空。"""
    iso = to_iso_date(invoice.invoice_date)
    return (iso, iso[:7]) if iso else (invoice.invoice_date, None)


# ==================== 品項 ====================
@dataclass(frozen=True)
class Item:
    """一個品項；數量或單價是 None 代表沒有讀到。欄位名稱就是 items_json 的格式"""
    name: str
    quantity: float | None
    price: float | None
    category: str | None          # CATEGORY_LABELS 的 key；折扣沒有分類

    @property
    def subtotal(self):
        if self.quantity is None or self.price is None:
            return None
        return to_number(round(self.quantity * self.price, 2))

    @property
    def label(self):
        return CATEGORY_LABELS[self.category] if self.category else "折扣"


def make_item(name, quantity, price, category=None):
    """建立品項：沒有選分類時依品名判斷；單價是負數的是折扣，不分類"""
    if price is not None and price * (1 if quantity is None else quantity) < 0:
        category = None
    elif category is None:
        category = AIParserService.classify_detail({"品項明細": name})["分類"]
    return Item(name, quantity, price, category)


def items_from_qr(after77):
    """從 QR 的 77 碼後資料取得品項"""
    return [make_item(name, to_number(quantity), to_number(price))
            for name, quantity, price in QRService.split_items(after77)]


def read_items(invoice):
    """單據的品項。統計、明細頁與匯出都從這裡讀，看到的才會一致"""
    if invoice.items_json is None:
        return items_from_qr(invoice.after77_data)
    return [Item(**row) for row in json.loads(invoice.items_json)]


def whole_category(invoice):
    """沒有品項時，整張單據算在哪一類"""
    return CATEGORY_LABELS.get(invoice.category, UNCATEGORIZED)


def _difference_row(items, total):
    """品項加起來和總金額不同時多一列，小計加起來才會等於總金額；分類的規則和花費總覽相同，見 stats_service"""
    if total is None or not items:
        return []
    amounts = defaultdict(float)
    for item in items:
        amounts[item.label] += item.subtotal or 0
    difference = to_number(round(total - sum(amounts.values()), 2))
    if not difference:
        return []
    largest = max(amounts, key=amounts.get)
    if abs(difference) < 1 and amounts[largest] > 0:
        label = largest
    else:
        label = UNCATEGORIZED if difference > 0 else "折扣"
    return [("（和總金額的差額）", None, None, difference, label)]


def payer_name(invoice, nicknames):
    """付錢的人；付錢的人已經離開家庭時不寫帳號，因為現在的家人可能不認識"""
    if invoice.payer_id in nicknames:
        return nicknames[invoice.payer_id]
    return invoice.owner.username if invoice.payer_id == invoice.user_id else FORMER_MEMBER


def full_table(invoices, nicknames):
    """
    整張表：一個品項一列，沒有品項的單據也有一列，分類和小計就是整張的分類和總金額。
    整張單據才有的數字只寫在該張的第一列，直接加總就是正確的花費，不會因為品項多而重複計算。
    小計加起來也等於總金額，見 _difference_row。
    nicknames：{user_id: 家庭內暱稱}，不在裡面的記錄人寫帳號。
    """
    rows = []
    for invoice in invoices:
        day, month = _invoice_date(invoice)
        items = read_items(invoice)
        total = to_number(invoice.total_amount)
        totals = [total, to_number(invoice.total_item_count), len(items)]
        details = [(item.name, item.quantity, item.price, item.subtotal, item.label) for item in items]
        details += _difference_row(items, total)
        for position, detail in enumerate(details or [(None, None, None, total, whole_category(invoice))]):
            rows.append([
                invoice.id, invoice.invoice_num, day, month,
                *(totals if position == 0 else [None] * len(totals)),
                *detail,
                invoice.seller_invoice_num, invoice.buyer_invoice_num,
                nicknames.get(invoice.user_id, invoice.owner.username), invoice.method,
                DOCUMENT_KINDS[invoice.document_kind].label, invoice.shop_name,
                payer_name(invoice, nicknames), invoice.payment_method,
                invoice.for_whom, "、".join(tags_of(invoice)) or None, invoice.sub_category,
                cycle_label(invoice.billing_cycle),
            ])
    return ExportTable(
        ["發票編號", "發票號碼", "日期", "月份", "發票總金額", "品項總筆數", "已取得品項數",
         "品項", "數量", "單價", "小計", "分類", "賣方統編", "買方統編", "記錄人", "辨識方法",
         "單據種類", "店名", "付款人", "付款方式", "給誰用", "標籤", "分類小項", "繳費週期"],
        rows,
    )


BUILT_IN_FOR_WHOM = ("全家", "父母", "小孩")     # 全家是空白的意思，一定在第一個、不能拿掉
FOR_WHOM_BUTTONS = 8
SUB_BUTTONS = 6


def form_suggestions(invoices, hidden=()):
    """
    表單的建議選項，用家裡以前記過的，次數多的在前，同樣次數時最近用過的在前：
    - "給誰用" / "細項"（{分類 key: [...]}）：打字時的提示
    - "常用給誰用" / "常用細項"：表單上的按鈕（給誰用最多 8 個，含全家、父母、小孩；小項每類最多 6 個）
    invoices 是看得到的單據；hidden 是拿掉的 [(kind, category, value)]（database/models/form_choice.py），
    拿掉的不會出現在按鈕和提示裡，單據本身不變
    """
    from collections import Counter
    hidden = set(hidden)
    whom, subs, latest = Counter(), defaultdict(Counter), {}

    def seen(key, day):
        if day > latest.get(key, ""):
            latest[key] = day

    for invoice in invoices:
        day = to_iso_date(invoice.invoice_date) or ""
        if invoice.for_whom and ("for_whom", "", invoice.for_whom) not in hidden:
            whom[invoice.for_whom] += 1
            seen(("for_whom", "", invoice.for_whom), day)
        if invoice.sub_category and invoice.category and ("sub", invoice.category, invoice.sub_category) not in hidden:
            subs[invoice.category][invoice.sub_category] += 1
            seen(("sub", invoice.category, invoice.sub_category), day)

    def ranked(counts, kind, category=""):
        return [name for name, _ in sorted(
            counts.items(), key=lambda pair: (-pair[1], _newest_first(latest.get((kind, category, pair[0]), ""))))]

    for_whom = ranked(whom, "for_whom")
    sub_items = {key: ranked(counts, "sub", key) for key, counts in subs.items()}
    built_in = [name for name in BUILT_IN_FOR_WHOM if name == "全家" or ("for_whom", "", name) not in hidden]
    return {"給誰用": for_whom[:20],
            "細項": {key: names[:30] for key, names in sub_items.items()},
            "常用給誰用": list(dict.fromkeys(built_in + for_whom))[:FOR_WHOM_BUTTONS],
            "常用細項": {key: names[:SUB_BUTTONS] for key, names in sub_items.items()}}


def _newest_first(day):
    """ 排序用：日期越新越前面（YYYY-MM-DD 每個字元取反），沒有日期的排最後 """
    return tuple(-ord(char) for char in day) if day else (1,)


def tags_of(invoice):
    """標籤清單（JSON 文字陣列）；看不懂時當作沒有"""
    try:
        tags = json.loads(invoice.tags or "[]")
    except ValueError:
        return []
    return [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else []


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
