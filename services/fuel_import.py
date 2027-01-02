# services/fuel_import.py
"""
從 Google 試算表的「車輛油錢」分頁，把里程和公升補到網站上已經有的油錢單據（追蹤項目「車輛加油」）。

流程和 services/sheet_import.py 一樣：先試算（plan，不寫入），使用者按確認後才寫進資料庫（routes/tracker_bp.py）。
- 讀：.xlsx 讀「車輛油錢」分頁，或那個分頁下載的 CSV。標題列不一定在第一列，找有「日期、金額、加油量」的那一列。
  只讀日期、交易內容（加油站）、金額、總行駛（這次跑了幾公里）、加油量；算出來的欄位和右邊的每月彙總不讀。
- 對：每一列找網站上看得到的油錢單據：同一天、同金額的優先，沒有時找前後 3 天內同金額、日期最接近的。
  一張單據只對一列。
- 只新增對得上、而且還沒記過的；沒對上的列、帳上沒有對應列的油錢單據（缺里程）列出來給使用者看。

真實帳目只在執行時上傳，不放進 repo。
"""
import csv
import io
from dataclasses import dataclass, field
from datetime import date

from services.invoice_fields import to_iso_date, to_number
from services.sheet_import import SheetError, _cell_text, read_amount
from services import trackers

SHEET_NAME = "車輛油錢"
MAX_DAYS_APART = 3
HEADER_SEARCH_ROWS = 15
HEADERS = {
    "day": ("日期",),
    "shop": ("交易內容",),
    "amount": ("金額",),
    "trip_km": ("總行駛(KM)", "總行駛（KM）", "總行駛", "這次跑了幾公里"),
    "liters": ("加油量", "加油量(L)", "公升"),
}
REQUIRED = ("day", "amount", "liters")


@dataclass(frozen=True)
class FuelRow:
    row: int                  # 試算表上的列號
    day: str                  # YYYY-MM-DD
    shop: str
    amount: float
    trip_km: float | None
    liters: float


@dataclass
class Match:
    row: FuelRow
    record: object
    status: str               # new：會新增 / already：已經記過 / not_yours：家人記的單據，你不能改

    @property
    def days_apart(self):
        return abs((date.fromisoformat(self.row.day) - date.fromisoformat(to_iso_date(self.record.invoice_date))).days)


@dataclass
class FuelPlan:
    matched: list = field(default_factory=list)       # [Match]
    unmatched: list = field(default_factory=list)     # [FuelRow]：網站上找不到單據
    problems: list = field(default_factory=list)      # [(列號, 原因)]
    missing: list = field(default_factory=list)       # 帳上的油錢單據，試算表沒有、也還沒記過（缺里程）

    @property
    def new(self):
        return [match for match in self.matched if match.status == "new"]


# ==================== 讀檔 ====================
def to_csv_text(content):
    """上傳的檔案 (bytes) → CSV 文字；Excel 檔讀「車輛油錢」分頁"""
    if isinstance(content, str):
        return content.lstrip("\ufeff")
    if content[:2] == b"PK":
        try:
            from openpyxl import load_workbook
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        except Exception:
            raise SheetError("看不懂這個 Excel 檔，請重新下載一次，或改下載 .csv")
        if SHEET_NAME not in book.sheetnames and len(book.sheetnames) > 1:
            book.close()
            raise SheetError(f"這個 Excel 檔裡沒有「{SHEET_NAME}」分頁")
        sheet = book[SHEET_NAME] if SHEET_NAME in book.sheetnames else book.worksheets[0]
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        for values in sheet.iter_rows(values_only=True):
            writer.writerow([_cell_text(value) for value in values])
        book.close()
        return buffer.getvalue()
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SheetError("看不懂這個檔案。請上傳 Google 試算表下載的 .csv 或 .xlsx")


def _columns(header):
    """{欄位: 第幾欄}；同名的欄位用第一個（右邊的每月彙總也有「金額」）"""
    cells = [" ".join(cell.split()) for cell in header]
    where = {}
    for key, names in HEADERS.items():
        for index, cell in enumerate(cells):
            if cell in names or (key == "trip_km" and cell.startswith("總行駛")):
                where[key] = index
                break
    return where


def read_fuel_sheet(content):
    """CSV 文字或上傳的 bytes → ([FuelRow], [(列號, 原因)])"""
    rows = list(csv.reader(io.StringIO(to_csv_text(content))))
    for position, header in enumerate(rows[:HEADER_SEARCH_ROWS]):
        where = _columns(header)
        if all(key in where for key in REQUIRED):
            break
    else:
        raise SheetError(f"找不到「日期、金額、加油量」這幾欄，請下載「{SHEET_NAME}」這個分頁")

    def cell(values, key):
        index = where.get(key)
        return values[index].strip() if index is not None and index < len(values) else ""

    found, problems = [], []
    for number, values in enumerate(rows[position + 1:], start=position + 2):
        texts = {key: cell(values, key) for key in HEADERS}
        if not texts["day"] and not texts["amount"] and not texts["liters"]:
            continue                                   # 空白列，或只有右邊的每月彙總
        try:
            found.append(_to_row(number, texts))
        except ValueError as error:
            problems.append((number, str(error)))
    return found, problems


def _to_row(number, texts):
    day = to_iso_date(texts["day"].split(" ")[0])
    if day is None:
        raise ValueError(f"日期「{texts['day']}」看不懂")
    amount = read_amount(texts["amount"])
    if amount is None or amount <= 0:
        raise ValueError(f"金額「{texts['amount']}」看不懂")
    liters = to_number(texts["liters"])
    if liters is None or not 0 < liters <= 300:
        raise ValueError(f"加油量「{texts['liters']}」看不懂")
    trip = to_number(texts["trip_km"]) if texts["trip_km"] else None
    if trip is not None and not 0 < trip <= 5000:
        raise ValueError(f"總行駛「{texts['trip_km']}」看不懂")
    return FuelRow(number, day, " ".join(texts["shop"].split()), amount, trip, liters)


# ==================== 對照 ====================
def plan(rows, records, recorded, can_edit, problems=()):
    """
    rows：read_fuel_sheet 的列；records：看得到的單據；recorded：已經有紀錄的單據 id；
    can_edit(record)：這個人能不能改這張單據。不碰資料庫
    """
    result = FuelPlan(problems=list(problems))
    fuel = [record for record in records if not record.is_deleted and trackers.record_fits(trackers.FUEL, record)
            and to_iso_date(record.invoice_date) and to_number(record.total_amount) is not None]
    used, pairs = set(), {}

    def days(row, record):
        return abs((date.fromisoformat(row.day) - date.fromisoformat(to_iso_date(record.invoice_date))).days)

    for exact in (True, False):                        # 先配同一天的，再配前後幾天的
        for row in rows:
            if row.row in pairs:
                continue
            options = [(days(row, record), record.id, record) for record in fuel
                       if record.id not in used and to_number(record.total_amount) == row.amount
                       and (days(row, record) == 0 if exact else days(row, record) <= MAX_DAYS_APART)]
            if options:
                record = min(options, key=lambda option: option[:2])[2]
                pairs[row.row] = record
                used.add(record.id)
    for row in rows:
        record = pairs.get(row.row)
        if record is None:
            result.unmatched.append(row)
        else:
            status = "already" if record.id in recorded else ("new" if can_edit(record) else "not_yours")
            result.matched.append(Match(row, record, status))
    result.missing = sorted((record for record in fuel if record.id not in used and record.id not in recorded),
                            key=lambda record: (to_iso_date(record.invoice_date), record.id))
    return result


def entry_values(row):
    """一列 → 紀錄的數字；試算表的記法是每次加滿、trip 歸零"""
    values = {"liters": row.liters, "full_tank": True}
    if row.trip_km is not None:
        values["trip_km"] = row.trip_km
    return trackers.parse_values(trackers.FUEL, values)
