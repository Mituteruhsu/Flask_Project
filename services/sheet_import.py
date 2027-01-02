# services/sheet_import.py
"""
從 Google 試算表的「家庭記帳」分頁匯入單據，給一次搬家用。

流程：
1. to_csv_text：Google 試算表下載的 CSV 或 Excel (.xlsx) → CSV 文字（預覽後按確認時原樣送回來）。
2. read_sheet：CSV 文字 → SheetRow。
3. plan：逐列對照成網站的單據欄位，分成「可以匯入」「使用者選了不匯入」「不能匯入（附原因）」，
   並列出要先新增的信用卡和每月合計。這一步不碰資料庫，可以先試算給使用者看。
4. 真正寫進資料庫的是 routes/import_bp.py。

對照規則（見 Claude Doc「Flask_Project 整合 2026 家庭記帳計畫」）：
- 分類：試算表的大類對到網站的 10 類，見 CATEGORIES。小項是菜錢、餐廳、飲料的一律算飲食。
- 分類小項拆成三種：父母、小孩 → 給誰用 (for_whom)；網購取件-xx → 標籤 (tags)；
  其他是真正的細項 → 分類小項 (sub_category)，例如「停車費」，編輯頁可以改。
- 付費方式：「刷卡-末四碼名稱」對到信用卡；其他見 PAYMENTS。
- 發票號碼：NA 是沒有號碼的收據；2 英文 8 數字的是發票，去掉連字號。
- 金額：試算表的會計格式，「$ (579.00)」是負數（退款），「$ -」是 0。
- 要使用者決定的列：退款、日期在未來或超過一年的（可能是年份打錯）。預設見 default_decision。

這個檔案只用標準函式庫與不需要資料庫的共用函式（讀 .xlsx 時才用 openpyxl），沒有網站也能執行。
"""
import csv
import hashlib
import io
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from services.invoice_fields import to_document_num, to_iso_date, to_number
from services.payment import AUTO_DEBIT, CASH, E_PAY, TRANSFER, card_label

IMPORT_METHOD = "試算表匯入"    # 存在 method 欄位，之後認得出是匯入的
OLD_AFTER_DAYS = 366            # 和 record_form 相同：比這更早的日期可能是年份打錯
ENTERED_WITHIN_DAYS = 14        # 年份改成填寫那年後，離填寫時間這幾天內，就當作年份打錯
MAX_AMOUNT = 9_999_999
MAX_SHOP = 100                  # invoice_records.shop_name 的長度
MAX_ITEM_NAME = 200
MAX_CARD_NAME = 20
MAX_FOR_WHOM = 40
MAX_SUB = 40                    # invoice_records.sub_category 的長度
SHEET_NAME = "家庭記帳"

# 試算表的分類 → 網站分類的 key（export_service.CATEGORY_LABELS）
CATEGORIES = {
    "飲食": "FOOD",
    "衣物": "CLOTHING",
    "醫藥/衛生": "MEDICAL",
    "住(租金/房貸)": "HOUSING",
    "生活物品": "HOUSEHOLD_GOODS",
    "行(交通費/油錢)": "TRANSPORT",
    "教育(學費)": "EDUCATION",
    "娛樂(場地門票)": "ENTERTAINMENT",
    "理財": "FINANCE",
    "其它": "OTHER",
    "其他": "OTHER",
}
FOOD_SUBS = {"菜錢", "餐廳(外食)", "飲料"}       # 這些小項放在別的分類是試算表分錯
FOR_WHOM = {"父母", "小孩"}                      # 小項是這些時，代表給誰用
TAG_PREFIX = "網購取件"                          # 小項是取貨方式，當標籤

# 信用卡以外的付費方式 → 網站的付款方式（services/payment.py 的 METHODS）
PAYMENTS = {
    "現金": CASH,
    "悠遊卡": E_PAY,
    "eTag": E_PAY,
    "自動扣款-月繳": AUTO_DEBIT,      # 繳費週期不猜：寫「月繳」的水費其實兩個月一期，讓使用者自己補
}
# 「○○農會代收款轉帳」這類代收轉帳：算自動扣繳還是自己轉帳，等使用者決定
TRANSFER_SUFFIX = "代收款轉帳"
_CARD = re.compile(r"刷卡-(\d{4})\s*(.*)")

HEADERS = {
    "timestamp": "Timestamp", "day": "日期", "number": "發票號碼", "category": "分類",
    "sub": "分類小項", "payment": "付費方式", "shop": "交易內容", "amount": "金額",
}
_INVOICE_NUMBER = re.compile(r"[A-Z]{2}\d{8}")

REFUND, ODD_DATE = "refund", "odd_date"                       # 要使用者決定的兩種列
IMPORT, SKIP, ENTRY_YEAR = "import", "skip", "entry_year"    # 使用者的決定；ENTRY_YEAR 是年份改成填寫那年


class SheetError(ValueError):
    """整個檔案不能用；訊息是給使用者看的"""


@dataclass(frozen=True)
class SheetRow:
    row: int                # 試算表上的列號（標題是第 1 列）
    timestamp: str
    day: str
    number: str
    category: str
    sub: str
    payment: str
    shop: str
    amount: str


@dataclass
class Plan:
    ready: list = field(default_factory=list)         # [(SheetRow, 紀錄 dict)]，紀錄的 key 是資料庫欄位（另有 card）
    problems: list = field(default_factory=list)      # [(SheetRow, 原因)]：不能匯入
    skipped: list = field(default_factory=list)       # [(SheetRow, 原因)]：使用者選了不匯入
    asked: list = field(default_factory=list)         # [(SheetRow, REFUND 或 ODD_DATE, 原因, 決定)]：要使用者決定的列
    cards: list = field(default_factory=list)         # [(末四碼, 名稱)]，匯入前要有的信用卡
    repeated: list = field(default_factory=list)      # [[列號, ...]]：內容完全相同的列，後面幾列可以選不匯入
    decisions: dict = field(default_factory=dict)     # {列號: 決定}，含預設值，預覽頁用來選好選項

    def month_totals(self):
        """可以匯入的紀錄每月合計 {YYYY-MM: 金額}"""
        return totals_by_month(record for _, record in self.ready)

    def category_totals(self):
        totals = defaultdict(float)
        for _, record in self.ready:
            totals[record_category(record)] += to_number(record["total_amount"])
        return {key: _tidy(amount) for key, amount in totals.items()}


# ==================== 讀檔 ====================
def to_csv_text(content):
    """上傳的檔案 (bytes) → CSV 文字。Excel 檔讀「家庭記帳」分頁；都不是時丟出 SheetError"""
    if isinstance(content, str):
        return content.lstrip("\ufeff")
    if content[:2] == b"PK":                           # .xlsx 是 zip 檔
        return _xlsx_to_csv(content)
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SheetError("看不懂這個檔案。請上傳 Google 試算表下載的 .csv 或 .xlsx")


def _xlsx_to_csv(content):
    try:
        from openpyxl import load_workbook
        book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception:
        raise SheetError("看不懂這個 Excel 檔，請重新下載一次，或改下載 .csv")
    sheet = book[SHEET_NAME] if SHEET_NAME in book.sheetnames else book.worksheets[0]
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    for values in sheet.iter_rows(values_only=True):
        writer.writerow([_cell_text(value) for value in values])
    book.close()
    return buffer.getvalue()


def _cell_text(value):
    if value is None:
        return ""
    if isinstance(value, datetime):
        if (value.hour, value.minute, value.second) == (0, 0, 0):
            return f"{value:%Y/%m/%d}"
        return f"{value:%Y/%m/%d %H:%M:%S}"
    if isinstance(value, date):
        return f"{value:%Y/%m/%d}"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def read_sheet(content):
    """CSV 文字（或上傳的 bytes）→ [SheetRow]；空白列略過。標題名稱對不上時丟出 SheetError"""
    rows = list(csv.reader(io.StringIO(to_csv_text(content))))
    if not rows:
        raise SheetError("檔案是空的")
    header = [cell.strip() for cell in rows[0]]
    missing = [name for name in HEADERS.values() if name not in header and name != "Timestamp"]
    if missing:
        raise SheetError(f"找不到這些欄位：{'、'.join(missing)}。請下載「{SHEET_NAME}」這個分頁")
    where = {key: header.index(name) if name in header else None for key, name in HEADERS.items()}

    def cell(values, key):
        index = where[key]
        return values[index].strip() if index is not None and index < len(values) else ""

    result = []
    for number, values in enumerate(rows[1:], start=2):
        row = SheetRow(number, **{key: cell(values, key) for key in HEADERS})
        if any(getattr(row, key) for key in HEADERS if key != "timestamp"):
            result.append(row)
    return result


def read_amount(text):
    """'$ 1,160.00' → 1160，'$ (579.00)' → -579，'$ -' → 0；看不懂時回傳 None"""
    text = re.sub(r"NT\$|[$,\s元]", "", text or "")
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    if text in ("-", "－"):
        return 0
    number = to_number(text)
    if number is None:
        return None
    return -number if negative else number


def read_timestamp(text):
    """'2026/12/16 10:48:54' → datetime（台灣時間）；看不懂時回傳 None"""
    for pattern in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y/%m/%d"):
        try:
            return datetime.strptime(text.strip(), pattern)
        except ValueError:
            continue
    return None


# ==================== 對照 ====================
def read_payment_text(text):
    """回傳 (付款方式的文字, 信用卡 (末四碼, 名稱) 或 None)；對不上時丟出 ValueError"""
    text = " ".join(text.split())
    if not text:
        return None, None
    if text in PAYMENTS:
        return PAYMENTS[text], None
    if text.endswith(TRANSFER_SUFFIX):
        return TRANSFER, None
    match = _CARD.fullmatch(text)
    if match:
        last4, name = match.group(1), match.group(2).strip()
        if len(name) > MAX_CARD_NAME:
            raise ValueError(f"信用卡名稱「{name}」超過 {MAX_CARD_NAME} 個字")
        return card_label(last4, name), (last4, name)
    raise ValueError(f"付費方式「{text}」對不上網站的付款方式")


def split_sub(sub):
    """分類小項 → (細項, 給誰用, 標籤)，沒有的是 None"""
    sub = " ".join(sub.split())
    if sub in FOR_WHOM:
        return None, sub[:MAX_FOR_WHOM], None
    if sub.startswith(TAG_PREFIX):
        return None, None, sub
    return sub[:MAX_ITEM_NAME] or None, None, None


_STORES = ("全家", "7-11", "蝦皮")


def pickup_tag(sub, shop):
    """「網購取件-7-11」但交易內容寫全家取件時，以交易內容為準"""
    named = [store for store in _STORES if store in (shop or "")]
    return f"{TAG_PREFIX}-{named[0]}" if len(named) == 1 else sub


def usual_categories(rows):
    """
    {列號: 分類}：同一個交易內容在試算表其他地方至少出現 2 次、而且都記在同一個分類，
    這一列卻不一樣時，改成那個分類（例如同一家房屋網站 3 筆，2 筆在住、1 筆在生活物品）
    """
    by_shop = defaultdict(list)
    for row in rows:
        by_shop[" ".join(row.shop.split())].append(row)
    result = {}
    for shop, same in by_shop.items():
        for row in same:
            others = {other.category for other in same if other is not row}
            count = sum(1 for other in same if other is not row)
            if shop and count >= 2 and len(others) == 1 and row.category not in others:
                result[row.row] = others.pop()
    return result


def to_record(row, today, decision=None, usual=None):
    """
    一列 → (紀錄 dict, 保留的種類, 原因)。保留的種類是 None 代表可以直接匯入；
    REFUND、ODD_DATE 要看使用者的決定。完全不能匯入時丟出 ValueError，訊息就是原因。
    usual 是 usual_categories 找到的分類
    """
    day = to_iso_date(row.day)
    if day is None:
        raise ValueError(f"日期「{row.day}」看不懂")
    stamp = read_timestamp(row.timestamp)
    if decision == ENTRY_YEAR and stamp:
        day = entry_year_date(day, stamp) or day
    amount = read_amount(row.amount)
    if amount is None:
        raise ValueError(f"金額「{row.amount}」看不懂")
    if abs(amount) > MAX_AMOUNT:
        raise ValueError(f"金額 {amount:,} 太大")
    if row.category not in CATEGORIES:
        raise ValueError(f"分類「{row.category}」對不上網站的分類")
    detail, for_whom, tag = split_sub(row.sub)
    category = "FOOD" if detail in FOOD_SUBS else CATEGORIES[usual if usual in CATEGORIES else row.category]
    tag = tag and pickup_tag(tag, row.shop)
    payment, card = read_payment_text(row.payment)
    shop = " ".join(row.shop.split()) or None
    if shop and len(shop) > MAX_SHOP:
        raise ValueError(f"交易內容超過 {MAX_SHOP} 個字")

    number = to_document_num(row.number)
    kind = "invoice" if _INVOICE_NUMBER.fullmatch(number) else "receipt"
    record = {
        "document_kind": kind,
        "invoice_num": number,
        "invoice_date": day,
        "total_amount": str(amount),
        "shop_name": shop,
        "items_json": "[]",
        "category": category,
        "sub_category": detail[:MAX_SUB] if detail else None,
        "payment_method": payment,
        "for_whom": for_whom,
        "tags": json.dumps([tag], ensure_ascii=False) if tag else None,
        "method": IMPORT_METHOD,
        "card": card,
        **({"created_at": stamp} if stamp else {}),
    }
    if day > (today + timedelta(days=1)).isoformat():
        return record, ODD_DATE, f"日期 {day} 還沒到，可能是年份打錯"
    if day < (today - timedelta(days=OLD_AFTER_DAYS)).isoformat():
        return record, ODD_DATE, f"日期 {day} 超過一年，可能是年份打錯"
    if amount < 0:
        return record, REFUND, f"金額是負數（{amount:,}），看起來是退款"
    return record, None, None


def entry_year_date(day, stamp):
    """日期的年份改成填寫那天的年份；改了還是不合理（例如 2/29）時回傳 None"""
    try:
        return date(stamp.year, int(day[5:7]), int(day[8:10])).isoformat()
    except ValueError:
        return None


def default_decision(row, kind, today, rows):
    """
    使用者還沒選時的預設：
    - 退款：照樣匯入（試算表的合計本來就扣掉了）。
    - 日期在未來：年份改成填寫那年。
    - 超過一年：年份改成填寫那年後，如果和另一列同日同金額，就是重複記的，不匯入；
      如果離填寫時間很近，是年份打錯，改成填寫那年；其他照原本的日期匯入。
    """
    if kind == REFUND:
        return IMPORT
    stamp, day = read_timestamp(row.timestamp), to_iso_date(row.day)
    fixed = entry_year_date(day, stamp) if stamp and day else None
    if day and day > (today + timedelta(days=1)).isoformat():
        return ENTRY_YEAR if fixed else SKIP
    if not fixed:
        return IMPORT
    amount = read_amount(row.amount)
    if any(other.row != row.row and to_iso_date(other.day) == fixed and read_amount(other.amount) == amount
           for other in rows):
        return SKIP
    if abs((stamp.date() - date.fromisoformat(fixed)).days) <= ENTERED_WITHIN_DAYS:
        return ENTRY_YEAR
    return IMPORT


def plan(rows, today=None, decisions=None):
    """
    逐列對照，回傳 Plan。today 是台灣的今天（判斷未來與一年以前的日期）。
    decisions 是 {列號: IMPORT / SKIP / ENTRY_YEAR}，使用者的決定；沒有寫的用 default_decision，
    一般的列預設匯入，內容重複的列也可以選 SKIP
    """
    today = today or date.today()
    decisions = dict(decisions or {})
    result = Plan()
    seen = defaultdict(list)
    usual = usual_categories(rows)
    for row in rows:
        try:
            _, held, reason = to_record(row, today)
        except ValueError as error:
            result.problems.append((row, str(error)))
            continue
        decision = decisions.get(row.row) or (default_decision(row, held, today, rows) if held else IMPORT)
        result.decisions[row.row] = decision
        if held:
            result.asked.append((row, held, reason, decision))
        seen[content_key(row)].append(row.row)
        if decision == SKIP:
            result.skipped.append((row, reason or "你選了不匯入"))
            continue
        record, still_held, still_reason = to_record(row, today, decision, usual.get(row.row))
        if still_held == ODD_DATE and (decision != IMPORT or record["invoice_date"] > today.isoformat()):
            result.problems.append((row, still_reason + ("，改成填寫那年也不合理" if decision == ENTRY_YEAR else "")))
            continue
        result.ready.append((row, record))
        if record["card"] and record["card"] not in result.cards:
            result.cards.append(record["card"])
    result.repeated = [numbers for numbers in seen.values() if len(numbers) > 1]
    return result


# ==================== 匯入編號與合計 ====================
def content_key(row):
    """一列的內容（不含列號與填寫時間），判斷是不是重複記的"""
    return (row.day, row.number, row.category, row.sub, row.payment, row.shop, str(read_amount(row.amount)))


def source_refs(rows):
    """
    每一列的匯入編號 {列號: 編號}。用填寫時間和內容算，不用列號，試算表插入、刪除或排序列也不會變；
    內容和填寫時間都一樣的列，用第幾次出現區分
    """
    times = Counter()
    refs = {}
    for row in rows:
        base = (row.timestamp,) + content_key(row)
        times[base] += 1
        text = "\x1f".join(base + (str(times[base]),))
        refs[row.row] = hashlib.sha256(text.encode()).hexdigest()
    return refs


def scoped_ref(ref, scope):
    """加上是哪個家庭或帳號匯入的，不同家庭匯入同一份試算表不會互相擋住"""
    return hashlib.sha256(f"{scope}\x1f{ref}".encode()).hexdigest()


def record_category(record):
    items = json.loads(record["items_json"] or "[]")
    return items[0]["category"] if items else record["category"]


def totals_by_month(records):
    totals = defaultdict(float)
    for record in records:
        totals[record["invoice_date"][:7]] += to_number(record["total_amount"])
    return {month: _tidy(amount) for month, amount in sorted(totals.items())}


def sheet_totals_by_month(rows):
    """直接從試算表算的每月合計（照試算表寫的日期，不管能不能匯入），給匯入後核對用"""
    totals = defaultdict(float)
    for row in rows:
        day, amount = to_iso_date(row.day), read_amount(row.amount)
        if day and amount is not None:
            totals[day[:7]] += amount
    return {month: _tidy(amount) for month, amount in sorted(totals.items())}


def _tidy(number):
    number = round(number, 2)
    return int(number) if number == int(number) else number
