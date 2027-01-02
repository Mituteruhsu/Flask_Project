# services/fuel_import.py
"""
從 Google 試算表的「車輛油錢」分頁，把主帳沒有的車上電腦油耗補到網站上已經有的油錢單據。

主帳的交易內容已經寫了里程、公升、單價（services/trackers.parse_fuel_text），這裡只補：
- 「TM公里/公升」→ 車上電腦這一段的油耗（每次加油歸零）
- 「每公里/公升」→ 車上電腦的累計油耗
儲存格可能是公式 =100/8.8（車上顯示 L/100km，換算成 km/L），也可能直接是 km/L 的數字。
公升、里程只有交易內容讀不到時才用試算表的；兩邊寫的不一樣時列出來給使用者看，不改主帳的文字。

流程和 services/sheet_import.py 一樣：先試算（plan，不寫入），使用者按確認後才寫進資料庫（routes/tracker_bp.py）。
對：同一天、同金額的優先，沒有時找前後 3 天內同金額、日期最接近的；一張單據只對一列。可以重複匯入：數字一樣的略過。
真實帳目只在執行時上傳，不放進 repo。
"""
import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date

from services import trackers
from services.invoice_fields import to_iso_date, to_number
from services.sheet_import import SheetError, _cell_text, read_amount

SHEET_NAME = "車輛油錢"
MAX_DAYS_APART = 3
HEADER_SEARCH_ROWS = 15
HEADERS = {
    "day": ("日期",),
    "shop": ("交易內容",),
    "amount": ("金額",),
    "trip_km": ("總行駛(KM)", "總行駛（KM）", "總行駛", "這次里程"),
    "liters": ("加油量", "加油量(L)", "公升"),
    "tm": ("TM公里/公升", "TM 公里/公升", "TM公里/升", "車上電腦油耗"),
    "cum": ("每公里/公升", "累計油耗"),
}
REQUIRED = ("day", "amount")
_PER_100 = re.compile(r"^=\s*100\s*/\s*(\d+(?:\.\d+)?)\s*$")


@dataclass(frozen=True)
class FuelRow:
    row: int                  # 試算表上的列號
    day: str                  # YYYY-MM-DD
    shop: str
    amount: float
    trip_km: float | None
    liters: float | None
    tm: float | None          # km/L
    cum: float | None         # km/L

    def values(self):
        return {key: value for key, value in (("tm_kml", self.tm), ("cum_kml", self.cum)) if value is not None}


@dataclass
class Match:
    row: FuelRow
    record: object
    status: str               # new：會補上 / already：已經一樣 / kept：你自己填過不一樣的，保留 / not_yours：家人記的單據
    notes: list = field(default_factory=list)      # 試算表和交易內容寫的不一樣

    @property
    def days_apart(self):
        return abs((date.fromisoformat(self.row.day) - date.fromisoformat(to_iso_date(self.record.invoice_date))).days)


@dataclass
class FuelPlan:
    matched: list = field(default_factory=list)       # [Match]
    unmatched: list = field(default_factory=list)     # [FuelRow]：網站上找不到單據
    problems: list = field(default_factory=list)      # [(列號, 原因)]
    missing: list = field(default_factory=list)       # 帳上的油錢單據，試算表沒有

    def having(self, status):
        return [match for match in self.matched if match.status == status]

    @property
    def new(self):
        return self.having("new")


# ==================== 讀檔 ====================
def _resolve(formula_cell, value_cell):
    """=100/8.8 → 11.3636（km/L）；別的公式用試算表存的值；不是公式就用原本的值"""
    if isinstance(formula_cell, str) and formula_cell.startswith("="):
        match = _PER_100.match(formula_cell)
        if match and float(match.group(1)) > 0:
            return round(100 / float(match.group(1)), 4)
        return value_cell
    return formula_cell


def to_csv_text(content):
    """上傳的檔案 (bytes) → CSV 文字；Excel 檔讀「車輛油錢」分頁"""
    if isinstance(content, str):
        return content.lstrip("\ufeff")
    if content[:2] == b"PK":
        try:
            from openpyxl import load_workbook
            formulas = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
            values = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        except Exception:
            raise SheetError("看不懂這個 Excel 檔，請重新下載一次，或改下載 .csv")
        try:
            if SHEET_NAME not in formulas.sheetnames and len(formulas.sheetnames) > 1:
                raise SheetError(f"這個 Excel 檔裡沒有「{SHEET_NAME}」分頁")
            name = SHEET_NAME if SHEET_NAME in formulas.sheetnames else formulas.sheetnames[0]
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            for formula_row, value_row in zip(formulas[name].iter_rows(values_only=True),
                                              values[name].iter_rows(values_only=True)):
                cells = [_resolve(cell, value_row[index] if index < len(value_row) else None)
                         for index, cell in enumerate(formula_row)]
                writer.writerow([_cell_text(cell) for cell in cells])
            return buffer.getvalue()
        finally:
            formulas.close()
            values.close()
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SheetError("看不懂這個檔案。請上傳 Google 試算表下載的 .csv 或 .xlsx")


def _columns(header):
    """{欄位: 第幾欄}；同名的欄位用第一個（右邊的每月彙總也有「金額」）"""
    cells = [" ".join(str(cell).split()) for cell in header]
    where = {}
    for key, names in HEADERS.items():
        for index, cell in enumerate(cells):
            if cell in names or (key == "trip_km" and cell.startswith("總行駛")) \
                    or (key == "tm" and cell.upper().startswith("TM")):
                where[key] = index
                break
    return where


def read_fuel_sheet(content):
    """CSV 文字或上傳的 bytes → ([FuelRow], [(列號, 原因)])；沒有車上電腦數字的列略過"""
    rows = list(csv.reader(io.StringIO(to_csv_text(content))))
    for position, header in enumerate(rows[:HEADER_SEARCH_ROWS]):
        where = _columns(header)
        if all(key in where for key in REQUIRED) and ("tm" in where or "cum" in where):
            break
    else:
        raise SheetError(f"找不到「日期、金額、TM公里/公升」這幾欄，請下載「{SHEET_NAME}」這個分頁")

    def cell(values, key):
        index = where.get(key)
        return values[index].strip() if index is not None and index < len(values) else ""

    found, problems = [], []
    for number, values in enumerate(rows[position + 1:], start=position + 2):
        texts = {key: cell(values, key) for key in HEADERS}
        if not texts["day"] and not texts["amount"]:
            continue                                   # 空白列，或只有右邊的每月彙總
        try:
            row = _to_row(number, texts)
        except ValueError as error:
            problems.append((number, str(error)))
            continue
        if row.tm is not None or row.cum is not None:
            found.append(row)
    return found, problems


def _optional(texts, key, label, high):
    if not texts[key]:
        return None
    number = to_number(texts[key])
    if number is None or not 0 < number <= high:
        raise ValueError(f"{label}「{texts[key]}」看不懂")
    return round(float(number), 2) if key in ("tm", "cum") else number


def _to_row(number, texts):
    day = to_iso_date(texts["day"].split(" ")[0])
    if day is None:
        raise ValueError(f"日期「{texts['day']}」看不懂")
    amount = read_amount(texts["amount"])
    if amount is None or amount <= 0:
        raise ValueError(f"金額「{texts['amount']}」看不懂")
    return FuelRow(number, day, " ".join(texts["shop"].split()), amount,
                   _optional(texts, "trip_km", "總行駛", 5000), _optional(texts, "liters", "加油量", 300),
                   _optional(texts, "tm", "TM公里/公升", 100), _optional(texts, "cum", "每公里/公升", 100))


# ==================== 對照 ====================
def _status(row, record, entry, can_edit):
    if not can_edit(record):
        return "not_yours"
    stored = trackers.values_of(entry)
    wanted = row.values()
    if all(stored.get(key) == value for key, value in wanted.items()):
        return "already"
    if entry is not None and entry.source == trackers.USER and any(
            stored.get(key) not in (None, value) for key, value in wanted.items()):
        return "kept"
    return "new"


def _notes(row, record):
    text = trackers.parse_fuel_text(record.shop_name)
    notes = []
    for label, sheet, ledger in (("公升", row.liters, text.liters), ("里程", row.trip_km, text.trip_km)):
        if sheet is not None and ledger is not None and abs(sheet - ledger) > 0.001:
            notes.append(f"{label}：試算表 {sheet:g}，交易內容 {ledger:g}")
    return notes


def plan(rows, records, entries, can_edit, problems=()):
    """
    rows：read_fuel_sheet 的列；records：看得到的單據；entries：{單據 id: 明細}；
    can_edit(record)：這個人能不能改這張單據。不碰資料庫
    """
    result = FuelPlan(problems=list(problems))
    fuel = [record for record in records if not record.is_deleted and trackers.record_kind(record) == trackers.FUEL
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
            result.matched.append(Match(row, record, _status(row, record, entries.get(record.id), can_edit),
                                        _notes(row, record)))
    result.missing = sorted((record for record in fuel if record.id not in used),
                            key=lambda record: (to_iso_date(record.invoice_date), record.id))
    return result


def new_values(match, entry):
    """確認時要寫進明細的數字：車上電腦的兩個；交易內容讀不到的公升、里程才用試算表的"""
    text = trackers.parse_fuel_text(match.record.shop_name)
    values = dict(trackers.values_of(entry))
    values.update(match.row.values())
    if text.liters is None and match.row.liters is not None and "liters" not in values:
        values["liters"] = match.row.liters
    if text.trip_km is None and match.row.trip_km is not None and "trip_km" not in values:
        values["trip_km"] = match.row.trip_km
    return trackers.parse_values(trackers.FUEL, values)
