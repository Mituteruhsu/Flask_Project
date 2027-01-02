# services/trackers.py
"""
追蹤項目（特殊記帳）的範本、檢查、算法。資料表在 database/models/tracker.py。

第一階段只有兩個範本，欄位和算法都寫死在這裡，使用者只取名字（不讓使用者寫公式，避免 eval 的安全問題）：
- fuel 車輛加油：這次跑了幾公里、加油量、有沒有加滿、總里程（可不填）
  km/L＝公里 ÷ 公升（只算加滿的那幾次）、元/公升＝金額 ÷ 公升、元/公里＝金額 ÷ 公里
- utility 水電瓦斯帳單：種類、用量（度）、計費期間、帳單上的去年同期用量（可不填）
  每度單價＝金額 ÷ 用量；今年和去年同期用「期」對齊（雙月帳單看計費期間的最後一個月），
  沒有去年的紀錄時用帳單上的去年同期用量

金額一律取自連到的單據（invoice_records.total_amount），不另外存。
送進來的資料來自瀏覽器，一律當成不可信；檢查不過時丟出 RecordError，訊息是給使用者看的。
"""
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from core.database import db
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.tracker import Tracker, TrackerEntry
from services import stats_service
from services.export_service import read_items
from services.invoice_fields import to_iso_date, to_number
from services.record_form import RecordError

FUEL, UTILITY = "fuel", "utility"
NAME_LIMIT = 40
UNCHANGED = object()                 # 表單沒有送「追蹤」：編輯時不動原本的紀錄


# ==================== 範本 ====================
@dataclass(frozen=True)
class Field:
    key: str
    label: str
    unit: str = ""
    kind: str = "number"             # number | bool | date | choice
    required: bool = False
    positive: bool = False           # 數字一定要大於 0（否則可以是 0）
    high: float | None = None
    choices: tuple = ()
    default: object = None
    hint: str = ""


@dataclass(frozen=True)
class Template:
    key: str
    label: str
    example: str                     # 建立時的名稱範例
    fields: tuple
    category: str                    # 單據分類（export_service.CATEGORY_LABELS 的 key）
    words: tuple                     # 分類小項裡有這些字時，表單直接問要不要記
    description: str


UTILITY_KINDS = ("電", "水", "瓦斯")

TEMPLATES = {
    FUEL: Template(
        FUEL, "車輛加油", "我的車",
        (
            Field("trip_km", "這次跑了幾公里", "公里", positive=True, high=5000,
                  hint="上次加油到這次的公里數（里程表的 trip）"),
            Field("liters", "加油量", "公升", required=True, positive=True, high=300),
            Field("full_tank", "加滿", kind="bool", default=True),
            Field("odometer_km", "總里程", "公里", high=3_000_000, hint="可以不填"),
        ),
        "TRANSPORT", ("油",),
        "每次加油記公里數和公升，算出油耗、每公升和每公里多少錢。"),
    UTILITY: Template(
        UTILITY, "水電瓦斯帳單", "電表一",
        (
            Field("kind", "種類", kind="choice", required=True, choices=UTILITY_KINDS),
            Field("usage", "用量", "度", required=True, high=100_000),
            Field("period_start", "計費期間從", kind="date"),
            Field("period_end", "到", kind="date"),
            Field("last_year_usage", "帳單上的去年同期", "度", high=100_000, hint="帳單有寫就填，可以不填"),
        ),
        "HOUSING", ("水", "電", "瓦斯"),
        "每期帳單記用量，算出每度單價，並和去年同期比較。"),
}
UNIT_NOTE = {"水": "1 度＝1 立方公尺", "瓦斯": "1 度＝1 立方公尺"}


def template_of(tracker):
    return TEMPLATES[tracker.template]


def settings_of(tracker):
    try:
        value = json.loads(tracker.settings or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def values_of(entry):
    try:
        value = json.loads(entry.values or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def record_category(record):
    """單據的分類：整張的分類，有品項時用第一個品項的（和表單一樣）"""
    if record.category:
        return record.category
    items = read_items(record)
    return items[0].category if items else None


def fits(template_key, category, sub_category):
    """分類和分類小項對得上範本時，表單直接問要不要記"""
    template = TEMPLATES[template_key]
    return category == template.category and any(word in (sub_category or "") for word in template.words)


def record_fits(template_key, record):
    return fits(template_key, record_category(record), record.sub_category)


def guess_kind(sub_category):
    """分類小項猜種類：電費 → 電；「水電」兩個都有時猜不出來"""
    found = [kind for kind in UTILITY_KINDS if kind in (sub_category or "")]
    return found[0] if len(found) == 1 else None


# ==================== 哪些家庭看得到 ====================
def _in_family(family_id):
    members = db.select(FamilyMember.user_id).where(FamilyMember.family_id == family_id)
    return (Tracker.family_id == family_id) | (Tracker.family_id.is_(None) & Tracker.owner_user_id.in_(members))


def family_trackers(family_id, include_archived=True):
    """家庭的追蹤項目，先建立的在前；家庭剛被收起來、還沒記到新家庭的，跟著建立的人"""
    if family_id is None:
        return []
    query = Tracker.query.filter(_in_family(family_id))
    if not include_archived:
        query = query.filter(Tracker.is_archived.is_(False))
    return query.order_by(Tracker.id).all()


def get_for(membership, tracker_id):
    """這個家人看得到的追蹤項目；看不到或沒有時回傳 None"""
    family_id = getattr(membership, "family_id", None)
    if family_id is None:
        return None
    return Tracker.query.filter(Tracker.id == tracker_id, _in_family(family_id)).first()


def can_manage(membership):
    """建立、改名、收起來：家長（自己一個人的家庭的主人也是家長）"""
    return getattr(membership, "family_id", None) is not None and (
        membership.family_role == FamilyRole.PARENT or membership.is_owner)


def can_edit_entry(membership, entry):
    """紀錄跟著連到的單據（FamilyMember.can_edit_record）；沒有單據的，家長或記的人能改"""
    if getattr(membership, "family_id", None) is None or membership.family_role == FamilyRole.VIEWER:
        return False
    if entry.record is not None:
        return membership.can_edit_record(entry.record)
    return membership.family_role == FamilyRole.PARENT or entry.created_by == membership.user_id


def release_family(family_id):
    """家庭要被刪除或併到別的家庭前呼叫：追蹤項目先跟著建立的人；由呼叫的人 commit"""
    db.session.execute(db.update(Tracker).where(Tracker.family_id == family_id).values(family_id=None))


def settle(user_id, family_id):
    """release_family 之後，建立的人有了新家庭時呼叫：追蹤項目記到那個家庭；由呼叫的人 commit"""
    if user_id is None or family_id is None:
        return
    db.session.execute(db.update(Tracker).where(
        Tracker.family_id.is_(None), Tracker.owner_user_id == user_id).values(family_id=family_id))


# ==================== 建立、改名 ====================
_PLATE = re.compile(r"[A-Z]{2,4}-?\d{2,4}|\d{2,4}-?[A-Z]{2,4}")
_ADDRESS = re.compile(r"\d+\s*[號巷弄樓]|[路街段]\s*\d")


def check_name(name):
    """追蹤項目的名稱；不要放車牌或地址（家人之外的人也可能看到畫面）"""
    text = " ".join(unicodedata.normalize("NFKC", str(name or "")).split())
    if not text:
        raise RecordError("請幫追蹤項目取個名字，例如「我的車」")
    if len(text) > NAME_LIMIT:
        raise RecordError(f"名字最多 {NAME_LIMIT} 個字")
    if _PLATE.search(text.upper()) or _ADDRESS.search(text):
        raise RecordError("名字看起來像車牌或地址。為了安全，請取一個只有家人懂的名字，例如「我的車」「老家電表」")
    return text


def create(membership, template_key, name, kind=None):
    """家長建立追蹤項目；由呼叫的人 commit"""
    if template_key not in TEMPLATES:
        raise RecordError("請選一種追蹤項目")
    settings = {}
    if template_key == UTILITY:
        if kind not in UTILITY_KINDS:
            raise RecordError("請選是電、水還是瓦斯")
        settings["kind"] = kind
    tracker = Tracker(family_id=membership.family_id, owner_user_id=membership.user_id, template=template_key,
                      name=check_name(name), settings=json.dumps(settings, ensure_ascii=False))
    db.session.add(tracker)
    db.session.flush()
    return tracker


# ==================== 檢查表單送來的數字 ====================
def _number(field_, value):
    if value in (None, ""):
        if field_.required:
            raise RecordError(f"請填{field_.label}")
        return None
    if isinstance(value, bool):
        raise RecordError(f"{field_.label}必須是數字")
    number = to_number(unicodedata.normalize("NFKC", str(value)).strip())
    if number is None:
        raise RecordError(f"{field_.label}必須是數字，例如 35.5")
    if number < 0 or (field_.positive and number == 0):
        raise RecordError(f"{field_.label}要大於 0")
    if field_.high is not None and number > field_.high:
        raise RecordError(f"{field_.label}太大了（最多 {field_.high:,}{field_.unit}），請再檢查一次")
    number = round(float(number), 3)
    return int(number) if number.is_integer() else number


def _date(field_, value):
    if value in (None, ""):
        if field_.required:
            raise RecordError(f"請填{field_.label}")
        return None
    day = to_iso_date(value) if isinstance(value, str) else None
    if day is None:
        raise RecordError(f"{field_.label}的日期看不懂，例如 2026-01-06")
    return day


def parse_values(template_key, raw):
    """送來的 {欄位: 值} → 要存的 {欄位: 值}；只留範本裡有的欄位"""
    if not isinstance(raw, dict):
        raise RecordError("追蹤項目的資料不正確，請重新整理頁面後再試")
    template = TEMPLATES[template_key]
    values = {}
    for field_ in template.fields:
        value = raw.get(field_.key)
        if field_.kind == "number":
            values[field_.key] = _number(field_, value)
        elif field_.kind == "bool":
            values[field_.key] = field_.default if value is None else value in (True, "true", "1", 1, "on")
        elif field_.kind == "date":
            values[field_.key] = _date(field_, value)
        else:
            if value not in field_.choices:
                raise RecordError(f"請選{field_.label}")
            values[field_.key] = value
    if template_key == UTILITY:
        start, end = values.get("period_start"), values.get("period_end")
        if start and end:
            if start > end:
                raise RecordError("計費期間的開始日在結束日後面，請再檢查一次")
            if (date.fromisoformat(end) - date.fromisoformat(start)).days > 400:
                raise RecordError("計費期間超過一年，請再檢查一次")
        latest = (stats_service.today() + timedelta(days=62)).isoformat()
        if any(day and day > latest for day in (start, end)):
            raise RecordError("計費期間還沒到，請再檢查一次")
    return {key: value for key, value in values.items() if value is not None}


def parse_tracking(data, membership, existing=None):
    """
    單據表單的「追蹤」：
    - 沒有送這個欄位 → UNCHANGED（舊的頁面），編輯時不動原本的紀錄
    - null → 不記（編輯時把原本的紀錄拿掉）
    - {"tracker_id": 1, "values": {...}} → (Tracker, values)
    existing 是這張單據原本的紀錄（編輯時）；收起來的追蹤項目只有原本就記在那裡的可以再改
    """
    if not isinstance(data, dict) or "追蹤" not in data:
        return UNCHANGED
    payload = data["追蹤"]
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise RecordError("追蹤項目的資料不正確，請重新整理頁面後再試")
    tracker_id = payload.get("tracker_id")
    if isinstance(tracker_id, bool) or not isinstance(tracker_id, (int, str)) or not str(tracker_id).isdigit():
        raise RecordError("請選要記到哪一個追蹤項目")
    tracker = get_for(membership, int(tracker_id))
    if tracker is None:
        raise RecordError("這個追蹤項目不在你的家庭裡，請重新整理頁面後再試")
    if tracker.is_archived and not (existing is not None and existing.tracker_id == tracker.id):
        raise RecordError("這個追蹤項目已經收起來了，請選別的")
    return tracker, parse_values(tracker.template, payload.get("values"))


def entry_of(record):
    """這張單據的紀錄（包含拿掉的）；沒有時回傳 None"""
    if record is None or record.id is None:
        return None
    return TrackerEntry.query.filter_by(invoice_record_id=record.id).first()


def active_entry(record):
    entry = entry_of(record)
    return entry if entry is not None and not entry.is_deleted else None


def save_entry(record, tracking, user_id):
    """存單據時一起存紀錄，在同一個交易裡；由呼叫的人 commit。回傳紀錄或 None"""
    entry = entry_of(record)
    if tracking is UNCHANGED:
        if entry is not None:
            entry.entry_date = to_iso_date(record.invoice_date)
        return entry
    if tracking is None:
        if entry is not None and not entry.is_deleted:
            entry.is_deleted, entry.deleted_at = True, datetime.now()
        return None
    tracker, values = tracking
    if entry is None:
        entry = TrackerEntry(invoice_record_id=record.id, created_by=user_id)
        db.session.add(entry)
    elif entry.is_deleted:
        entry.created_by = user_id
    entry.tracker_id, entry.is_deleted, entry.deleted_at = tracker.id, False, None
    entry.entry_date = to_iso_date(record.invoice_date)
    entry.values = json.dumps(values, ensure_ascii=False)
    db.session.flush()
    return entry


def form_value(record):
    """編輯頁：這張單據原本記的 {"tracker_id", "values"}；沒有記是 None"""
    entry = active_entry(record)
    return {"tracker_id": entry.tracker_id, "values": values_of(entry)} if entry else None


def form_state(membership, record=None):
    """
    單據表單要的追蹤項目（static/js/record-form.js 的 formTrackers）：沒收起來的，
    加上這張單據原本記的那一個（收起來了也算）。唯讀家人、沒有家庭時是空的
    """
    if getattr(membership, "family_id", None) is None or membership.family_role == FamilyRole.VIEWER:
        trackers = []
    else:
        trackers = family_trackers(membership.family_id, include_archived=False)
        entry = active_entry(record)
        if entry is not None and entry.tracker not in trackers and get_for(membership, entry.tracker_id):
            trackers.append(entry.tracker)
    return {
        "項目": [{"id": tracker.id, "name": tracker.name, "template": tracker.template,
                "kind": settings_of(tracker).get("kind")} for tracker in trackers],
        "範本": {key: {"label": template.label, "category": template.category, "words": list(template.words)}
               for key, template in TEMPLATES.items()},
    }


# ==================== 算法（固定的函式） ====================
def _ratio(top, bottom, digits=2):
    if top is None or not bottom:
        return None
    return round(top / bottom, digits)


def km_per_liter(trip_km, liters, full_tank=True):
    """油耗：只算加滿的那次（沒加滿時，公升數不是這段路真正用掉的）"""
    return _ratio(trip_km, liters) if full_tank else None


def price_per_liter(amount, liters):
    return _ratio(amount, liters)


def price_per_km(amount, trip_km):
    return _ratio(amount, trip_km)


def unit_price(amount, usage):
    """每度單價：用量是 0 時算不出來"""
    return _ratio(amount, usage)


def amount_of(entry):
    record = entry.record
    if record is None or record.is_deleted:
        return None
    return to_number(record.total_amount)


def _visible_entries(tracker):
    """還在的紀錄：拿掉的、單據在垃圾桶的都不算"""
    return [entry for entry in tracker.entries
            if not entry.is_deleted and (entry.record is None or not entry.record.is_deleted)]


def _sort_key(entry):
    return (entry.entry_date or "", entry.id or 0)


@dataclass
class Fill:
    entry: object
    day: str | None
    shop: str | None
    amount: float | None
    trip_km: float | None
    liters: float | None
    full_tank: bool
    odometer_km: float | None
    trip_from_odometer: bool = False     # 公里數是用兩次總里程相減算的
    km_per_liter: float | None = None
    price_per_liter: float | None = None
    price_per_km: float | None = None
    can_edit: bool = False

    @property
    def missing_km(self):
        return self.trip_km is None


@dataclass
class FuelSummary:
    fills: list                          # 新的在前
    avg_km_per_liter: float | None
    full_count: int                      # 算進油耗的次數
    avg_price_per_liter: float | None
    price_per_km: float | None
    total_km: float
    total_amount: float
    months: list                         # [(YYYY-MM, 金額)]，舊的在前
    missing_km: int
    partial: int

    @property
    def last3(self):
        return self.fills[:3]


def fuel_summary(tracker, membership=None):
    entries = sorted(_visible_entries(tracker), key=_sort_key)
    fills, last_odometer = [], None
    for entry in entries:
        values = values_of(entry)
        trip, liters = to_number(values.get("trip_km")), to_number(values.get("liters"))
        odometer, full = to_number(values.get("odometer_km")), values.get("full_tank", True) is not False
        derived = False
        if trip is None and odometer is not None and last_odometer is not None and 0 < odometer - last_odometer <= 5000:
            trip, derived = round(odometer - last_odometer, 1), True
        if odometer is not None:
            last_odometer = odometer
        amount = amount_of(entry)
        fills.append(Fill(entry, entry.entry_date, entry.record.shop_name if entry.record else None, amount,
                          trip, liters, full, odometer, derived,
                          km_per_liter(trip, liters, full), price_per_liter(amount, liters), price_per_km(amount, trip),
                          membership is not None and can_edit_entry(membership, entry)))
    full = [fill for fill in fills if fill.km_per_liter is not None]
    priced = [fill for fill in fills if fill.amount is not None and fill.liters]
    driven = [fill for fill in fills if fill.amount is not None and fill.trip_km]
    months = defaultdict(float)
    for fill in fills:
        if fill.amount is not None and fill.day:
            months[fill.day[:7]] += fill.amount
    return FuelSummary(
        fills=fills[::-1],
        avg_km_per_liter=_ratio(sum(fill.trip_km for fill in full), sum(fill.liters for fill in full)) if full else None,
        full_count=len(full),
        avg_price_per_liter=_ratio(sum(f.amount for f in priced), sum(f.liters for f in priced)) if priced else None,
        price_per_km=_ratio(sum(f.amount for f in driven), sum(f.trip_km for f in driven)) if driven else None,
        total_km=_tidy(sum(fill.trip_km or 0 for fill in fills)),
        total_amount=_tidy(sum(fill.amount or 0 for fill in fills)),
        months=[(month, _tidy(amount)) for month, amount in sorted(months.items())][-12:],
        missing_km=sum(1 for fill in fills if fill.missing_km),
        partial=sum(1 for fill in fills if not fill.full_tank),
    )


def _tidy(number):
    number = round(number, 2)
    return int(number) if float(number).is_integer() else number


@dataclass
class Period:
    entry: object
    kind: str
    start: str | None
    end: str | None
    usage: float | None
    amount: float | None
    bill_last_year: float | None          # 帳單上的去年同期用量
    can_edit: bool = False

    @property
    def month(self):
        """對齊用的月份：計費期間的最後一個月，沒有填時用單據日期"""
        day = self.end or self.entry.entry_date
        return day[:7] if day else None

    @property
    def unit_price(self):
        return unit_price(self.amount, self.usage)

    @property
    def label(self):
        if self.start and self.end:
            return f"{_short(self.start)}–{_short(self.end)}"
        return f"{int(self.month[:4])} 年 {int(self.month[5:])} 月" if self.month else "日期讀不到"


def _short(day):
    return f"{int(day[:4])}/{int(day[5:7])}/{int(day[8:])}"


@dataclass
class YearRow:
    period: Period
    last_usage: float | None
    source: str | None                    # "去年的紀錄" / "帳單上的去年同期" / None（沒有去年的資料）
    last_period: Period | None = None

    @property
    def change(self):
        """比去年多或少幾 %；算不出來是 None"""
        if self.period.usage is None or not self.last_usage:
            return None
        return round((self.period.usage - self.last_usage) / self.last_usage * 100)


@dataclass
class UtilitySummary:
    periods: list                         # 新的在前
    year: int | None
    years: list
    rows: list                            # 這一年每一期和去年同期 [YearRow]，舊的在前
    avg_unit_price: float | None
    highest: float                        # 長條圖的最大值

    @property
    def kinds(self):
        return sorted({period.kind for period in self.periods}, key=UTILITY_KINDS.index)


def _month_gap(a, b):
    return abs((int(a[:4]) * 12 + int(a[5:7])) - (int(b[:4]) * 12 + int(b[5:7])))


def pair_last_year(period, candidates):
    """
    去年同一期：同一種、計費期間最後一個月差 12 個月；雙月帳單前後會差一個月，所以 11–13 個月都算，最接近的優先。
    都沒有時用帳單上的去年同期用量
    """
    if period.month:
        close = [(abs(_month_gap(period.month, other.month) - 12), other) for other in candidates
                 if other.kind == period.kind and other.month and other.usage is not None
                 and other.month < period.month and abs(_month_gap(period.month, other.month) - 12) <= 1]
        if close:
            other = min(close, key=lambda pair: (pair[0], pair[1].month))[1]
            return YearRow(period, other.usage, "去年的紀錄", other)
    if period.bill_last_year is not None:
        return YearRow(period, period.bill_last_year, "帳單上的去年同期")
    return YearRow(period, None, None)


def utility_summary(tracker, membership=None, year=None):
    default_kind = settings_of(tracker).get("kind") or UTILITY_KINDS[0]
    periods = []
    for entry in sorted(_visible_entries(tracker), key=_sort_key):
        values = values_of(entry)
        kind = values.get("kind") if values.get("kind") in UTILITY_KINDS else default_kind
        periods.append(Period(entry, kind, values.get("period_start"), values.get("period_end"),
                              to_number(values.get("usage")), amount_of(entry),
                              to_number(values.get("last_year_usage")),
                              membership is not None and can_edit_entry(membership, entry)))
    periods.sort(key=lambda period: (period.month or "", period.entry.id or 0))
    years = sorted({int(period.month[:4]) for period in periods if period.month}, reverse=True)
    chosen = year if year in years else (years[0] if years else None)
    rows = [pair_last_year(period, periods) for period in periods
            if period.month and int(period.month[:4]) == chosen]
    priced = [period for period in periods if period.amount is not None and period.usage]
    highest = max([row.period.usage or 0 for row in rows] + [row.last_usage or 0 for row in rows] + [0])
    return UtilitySummary(
        periods=periods[::-1], year=chosen, years=years, rows=rows,
        avg_unit_price=_ratio(sum(p.amount for p in priced), sum(p.usage for p in priced)) if priced else None,
        highest=highest,
    )


def short_summary(tracker):
    """列表頁的一行摘要"""
    if tracker.template == FUEL:
        summary = fuel_summary(tracker)
        if not summary.fills:
            return "還沒有紀錄"
        text = f"{len(summary.fills)} 次加油"
        if summary.avg_km_per_liter is not None:
            text += f"・平均 {summary.avg_km_per_liter:g} 公里/公升"
        return text
    summary = utility_summary(tracker)
    if not summary.periods:
        return "還沒有紀錄"
    latest = summary.periods[0]
    usage = f"{latest.usage:g} 度" if latest.usage is not None else "沒有用量"
    return f"{len(summary.periods)} 期・最近一期 {latest.label} {usage}"


def unrecorded_records(tracker, records):
    """帳上對得上這個範本、還沒記到任何追蹤項目的單據（例如還沒記里程的油錢），新的在前"""
    matching = [record for record in records if not record.is_deleted and record_fits(tracker.template, record)]
    if not matching:
        return []
    recorded = set(db.session.scalars(db.select(TrackerEntry.invoice_record_id).where(
        TrackerEntry.invoice_record_id.in_([record.id for record in matching]),
        TrackerEntry.is_deleted.is_(False))))
    found = [record for record in matching if record.id not in recorded]
    return sorted(found, key=lambda record: (to_iso_date(record.invoice_date) or "", record.id), reverse=True)
