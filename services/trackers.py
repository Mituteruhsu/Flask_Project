# services/trackers.py
"""
車輛、水電瓦斯：從主帳單據衍生，只補主帳沒有的數字。資料表在 database/models/tracker.py，畫面的計算在 services/tracker_views.py。

哪些單據算（一律排除垃圾桶裡的、分別看每個家庭）：
- 加油＝分類「交通」、小項「油錢」；保養＝「交通」、小項「維修保養」（洗車、套票也在這裡）
- 水電瓦斯帳單＝分類「居住」、小項「水電」「瓦斯」（電視網路不算）

交易內容（shop_name）本身就寫了很多數字，每次重新讀，不改主帳的文字：
- 加油：「廠商:油品{里程}KM/{公升}L/${單價}/{車輛代號}」，缺哪一段都可以
- 保養：「廠商-項目」，項目裡的「30000公里保養」是里程
- 帳單：「公司(表名)-起日-迄日」，沒有括號時接在同公司、起日是上一期迄日隔天的那一期

tracker_entries.values 只存交易內容沒有、或使用者改過的數字（車上電腦油耗、度數、去年同期度……）。
送進來的資料來自瀏覽器，一律當成不可信；檢查不過時丟出 RecordError，訊息是給使用者看的。
"""
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from core.database import db
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.tracker import Tracker, TrackerEntry, VehiclePass, VehiclePassUse
from services import stats_service
from services.export_service import read_items
from services.invoice_fields import to_iso_date, to_number
from services.record_form import RecordError

FUEL, MAINT, BILL = "fuel", "maint", "bill"
VEHICLE, PLACE = "vehicle", "place"
TEXT, SHEET, USER = "text", "sheet", "user"

TRANSPORT, HOUSING = "TRANSPORT", "HOUSING"
FUEL_SUBS = ("油錢",)
MAINT_SUBS = ("維修保養", "保養", "洗車", "維修")
BILL_SUBS = ("水電", "瓦斯", "電費", "水費", "瓦斯費")       # 小項要完全一樣；「電視網路」不算
RULES = {FUEL: (TRANSPORT, FUEL_SUBS), MAINT: (TRANSPORT, MAINT_SUBS), BILL: (HOUSING, BILL_SUBS)}
UTILITY_KINDS = ("電", "水", "瓦斯")
UNIT_NOTE = {"水": "1 度＝1 立方公尺", "瓦斯": "1 度＝1 立方公尺"}
DEFAULT_VEHICLE = "我的車"
NAME_LIMIT = 40
PRICE_TOLERANCE = 0.01               # 實付單價和寫的單價差超過 1% 就標「待確認」
UNCHANGED = object()                 # 表單沒有送「明細」：編輯時不動原本的數字


# ==================== 欄位 ====================
@dataclass(frozen=True)
class Field:
    key: str
    label: str
    unit: str = ""
    kind: str = "number"             # number | date | choice | text | flag（勾選，存 true 或不存）
    high: float | None = None
    positive: bool = False
    choices: tuple = ()
    hint: str = ""


FIELDS = {
    FUEL: (
        Field("liters", "公升", "L", high=300, positive=True),
        Field("trip_km", "這次里程", "km", high=5000, positive=True, hint="這次加油前 trip 的公里數（每次加油歸零）"),
        Field("posted_price", "單價", "元/L", high=500, positive=True, hint="空白時用 金額 ÷ 公升"),
        Field("tm_kml", "車上電腦油耗", "km/L", high=100, positive=True, hint="車上電腦這一段（加油歸零）的油耗"),
        Field("cum_kml", "累計油耗", "km/L", high=100, positive=True, hint="車上電腦從頭到現在的平均，可以不填"),
        Field("discount", "有折扣", kind="flag", hint="實付比牌價便宜（折扣、點數），單價對不上時不用再確認"),
    ),
    MAINT: (
        Field("item", "項目", kind="text"),
        Field("odometer", "里程", "km", high=3_000_000, positive=True),
    ),
    BILL: (
        Field("kind", "種類", kind="choice", choices=UTILITY_KINDS),
        Field("period_start", "計費期間從", kind="date"),
        Field("period_end", "到", kind="date"),
        Field("usage", "本期計費度數", "度", high=100_000),
        Field("shared_usage", "分攤度數", "度", high=100_000, hint="社區公共用電分到你家的度數，帳單上有"),
        Field("last_year_usage", "去年同期度數", "度", high=100_000, hint="帳單上印的去年同期，可以不填"),
    ),
}


def field_keys(kind):
    return [field_.key for field_ in FIELDS[kind]]


# ==================== 哪些單據算 ====================
def record_category(record):
    """單據的分類：整張的分類，有品項時用第一個品項的（和表單一樣）"""
    if record.category:
        return record.category
    items = read_items(record)
    return items[0].category if items else None


def kind_of(category, sub_category):
    sub = (sub_category or "").strip()
    for kind, (rule_category, subs) in RULES.items():
        if category == rule_category and sub in subs:
            return kind
    return None


def record_kind(record):
    """fuel / maint / bill；都不是時 None"""
    if record is None:
        return None
    return kind_of(record_category(record), record.sub_category)


def template_for(kind):
    return PLACE if kind == BILL else VEHICLE


# ==================== 讀交易內容 ====================
_NUM = r"(\d+(?:\.\d+)?)"
_KM = re.compile(_NUM + r"\s*(?:KM|公里)", re.I)
_LITERS = re.compile(_NUM + r"\s*(?:L|公升)(?![A-Z])", re.I)
_PRICE = re.compile(r"\$\s*" + _NUM + r"|" + _NUM + r"\s*元\s*/\s*(?:L|公升)", re.I)
_ODOMETER = re.compile(r"(\d{3,7})\s*(?:公里|KM)", re.I)
_PASS_COUNT = re.compile(r"洗車\D{0,4}?(\d{1,3})(?!\d)")
_DATE = re.compile(r"\d{4}[/.]\d{1,2}[/.]\d{1,2}|\d{3}[/.]\d{1,2}[/.]\d{1,2}|\d{8}")
_BILL_HEAD = re.compile(r"^\s*(?P<company>[^(（\-－]*?)\s*(?:[(（](?P<label>[^)）]*)[)）])?\s*(?:[-－]|$)")


def _clean(text):
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).split())


def _float(text):
    number = to_number(text)
    return None if number is None else number


@dataclass
class FuelText:
    vendor: str | None = None
    product: str | None = None
    trip_km: float | None = None
    liters: float | None = None
    posted_price: float | None = None
    alias: str | None = None          # 交易內容最後一段的車輛代號，只比對不顯示

    def values(self):
        return {key: value for key, value in (("trip_km", self.trip_km), ("liters", self.liters),
                                              ("posted_price", self.posted_price)) if value is not None}

    @property
    def complete(self):
        return self.trip_km is not None and self.liters is not None


def parse_fuel_text(text):
    """「廠商:油品300KM/30L/$30/代號」→ FuelText；讀不到的部分是 None"""
    raw = str(text or "").strip()
    if not raw:
        return FuelText()
    text = unicodedata.normalize("NFKC", raw)
    vendor, colon, rest = text.partition(":")
    if not colon:
        vendor, rest = "", text
    km, liters, price = _KM.search(rest), _LITERS.search(rest), _PRICE.search(rest)
    found = [match for match in (km, liters, price) if match]
    result = FuelText()
    if km:
        result.trip_km = _float(km.group(1))
    if liters:
        result.liters = _float(liters.group(1))
    if price:
        result.posted_price = _float(price.group(1) or price.group(2))
    first = min((match.start() for match in found), default=len(rest))
    result.product = rest[:first].strip(" /") or None
    if not colon:
        vendor, result.product = result.product or "", None
    result.vendor = vendor.strip() or None
    segments = [segment.strip() for segment in rest.split("/")]
    last = segments[-1] if len(segments) > 1 else ""
    if last and not any(pattern.fullmatch(last) for pattern in (_KM, _LITERS)) and not last.startswith("$") \
            and not _PRICE.fullmatch(last) and re.search(r"\w", last):
        result.alias = last.upper()[:20]
    return result


@dataclass
class MaintText:
    vendor: str | None = None
    item: str | None = None
    odometer: int | None = None
    pass_total: int | None = None     # 「洗車13」這類看起來是買套票

    def values(self):
        return {key: value for key, value in (("item", self.item), ("odometer", self.odometer)) if value is not None}


def parse_maint_text(text):
    """「廠商-項目」→ MaintText"""
    text = _clean(text)
    if not text:
        return MaintText()
    parts = re.split(r"[-－]", text, maxsplit=1)
    vendor, item = (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else (None, text)
    result = MaintText(vendor or None, item or None)
    if item and (match := _ODOMETER.search(item)):
        result.odometer = int(match.group(1))
    if item and (match := _PASS_COUNT.search(item)):
        result.pass_total = int(match.group(1))
    return result


def is_wash(text, amount=None):
    """
    洗車（用套票的那一次），不是買套票：項目（交易內容「廠商-項目」的項目）有「洗車」、沒有「套票」，
    而且不是「洗車13」這種有付錢的（那是買 13 次的套票）。「洗車12」金額 0 是第 12 次用套票，算洗車。
    和 static/js/record-form.js 的 isWash 一樣的規則
    """
    item = parse_maint_text(text).item or ""
    if "洗車" not in item or "套票" in item:
        return False
    return not (_PASS_COUNT.search(item) and (amount or 0) > 0)


@dataclass
class BillText:
    company: str | None = None
    label: str | None = None          # 括號裡的表名或地點
    kind: str | None = None
    period_start: str | None = None
    period_end: str | None = None

    def values(self):
        return {key: value for key, value in (("kind", self.kind), ("period_start", self.period_start),
                                              ("period_end", self.period_end)) if value is not None}


def utility_kind(company, sub_category=None):
    """公司名猜種類：有「瓦斯」→ 瓦斯、有「電」→ 電、有「水」→ 水；猜不到時看小項"""
    for text in (company or "", sub_category or ""):
        if "瓦斯" in text:
            return "瓦斯"
        if "電" in text and "水電" not in text:
            return "電"
        if "水" in text and "水電" not in text:
            return "水"
    return None


def parse_bill_text(text, sub_category=None):
    """「公司(表名)-2026/01/01-2026/02/28」→ BillText"""
    text = _clean(text)
    result = BillText()
    if text and (match := _BILL_HEAD.match(text)):
        result.company = match.group("company").strip() or None
        result.label = (match.group("label") or "").strip()[:40] or None
    dates = [to_iso_date(value) for value in _DATE.findall(text)]
    dates = [value for value in dates if value]
    if len(dates) >= 2 and dates[0] <= dates[1]:
        result.period_start, result.period_end = dates[0], dates[1]
    result.kind = utility_kind(result.company, sub_category)
    return result


def parsed_values(record, kind=None):
    """單據的交易內容讀得到的明細數字"""
    kind = kind or record_kind(record)
    if kind == FUEL:
        return parse_fuel_text(record.shop_name).values()
    if kind == MAINT:
        return parse_maint_text(record.shop_name).values()
    if kind == BILL:
        return parse_bill_text(record.shop_name, record.sub_category).values()
    return {}


# ==================== 家裡的車、地點 ====================
def settings_of(tracker):
    try:
        value = json.loads(tracker.settings or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _set_settings(tracker, settings):
    tracker.settings = json.dumps(settings, ensure_ascii=False)


def values_of(entry):
    if entry is None:
        return {}
    try:
        value = json.loads(entry.values or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _in_family(family_id):
    members = db.select(FamilyMember.user_id).where(FamilyMember.family_id == family_id)
    return (Tracker.family_id == family_id) | (Tracker.family_id.is_(None) & Tracker.owner_user_id.in_(members))


def family_trackers(family_id, template=None, include_archived=True):
    """家庭的車或地點，先建立的在前；家庭剛被收起來、還沒記到新家庭的，跟著建立的人"""
    if family_id is None:
        return []
    query = Tracker.query.filter(_in_family(family_id))
    if template:
        query = query.filter(Tracker.template == template)
    if not include_archived:
        query = query.filter(Tracker.is_archived.is_(False))
    return query.order_by(Tracker.id).all()


def get_for(membership, tracker_id, template=None):
    """這個家人看得到的車或地點；看不到或沒有時回傳 None"""
    family_id = getattr(membership, "family_id", None)
    if family_id is None:
        return None
    query = Tracker.query.filter(Tracker.id == tracker_id, _in_family(family_id))
    if template:
        query = query.filter(Tracker.template == template)
    return query.first()


def can_manage(membership):
    """新增、改名車子和地點，管理套票、車貸：家長（自己一個人的家庭的主人也是家長）"""
    return getattr(membership, "family_id", None) is not None and (
        membership.family_role == FamilyRole.PARENT or membership.is_owner)


def can_record(membership):
    """可以記一次洗車之類的（唯讀家人不行）"""
    return getattr(membership, "family_id", None) is not None and membership.family_role != FamilyRole.VIEWER


can_see_loan = can_manage           # 車貸只給家長看（小孩看不到這一塊）


def release_family(family_id):
    """家庭要被刪除或併到別的家庭前呼叫：車和地點先跟著建立的人；由呼叫的人 commit"""
    db.session.execute(db.update(Tracker).where(Tracker.family_id == family_id).values(family_id=None))


def settle(user_id, family_id):
    """release_family 之後，建立的人有了新家庭時呼叫：車和地點記到那個家庭；由呼叫的人 commit"""
    if user_id is None or family_id is None:
        return
    db.session.execute(db.update(Tracker).where(
        Tracker.family_id.is_(None), Tracker.owner_user_id == user_id).values(family_id=family_id))


_PLATE = re.compile(r"[A-Z]{2,4}-?\d{2,4}|\d{2,4}-?[A-Z]{2,4}")
_ADDRESS = re.compile(r"\d+\s*[號巷弄樓]|[路街段]\s*\d")


def looks_private(text):
    """看起來像車牌或地址"""
    text = unicodedata.normalize("NFKC", str(text or ""))
    return bool(_PLATE.search(text.upper()) or _ADDRESS.search(text))


def check_name(name, example="我的車"):
    """車或地點的名字；不要放車牌或地址（家人之外的人也可能看到畫面）"""
    text = _clean(name)
    if not text:
        raise RecordError(f"請取個名字，例如「{example}」")
    if len(text) > NAME_LIMIT:
        raise RecordError(f"名字最多 {NAME_LIMIT} 個字")
    if looks_private(text):
        raise RecordError(f"名字看起來像車牌或地址。為了安全，請取一個只有家人懂的名字，例如「{example}」")
    return text


_CHINESE = "一二三四五六七八九十"


def _numbered(base, count, chinese=False):
    if chinese:
        return f"{base}{_CHINESE[count - 1]}" if count <= len(_CHINESE) else f"{base}{count}"
    return base if count == 1 else f"{base}{count}"


def _unused_name(base, existing, chinese=False):
    names = {tracker.name for tracker in existing}
    count = 1
    while _numbered(base, count, chinese) in names:
        count += 1
    return _numbered(base, count, chinese)


def add_tracker(family_id, owner_user_id, template, name=None, settings=None):
    """新增一台車或一個地點；沒有給名字時取「我的車」「地點一」；由呼叫的人 commit"""
    existing = family_trackers(family_id, template)
    if name is None:
        name = _unused_name(DEFAULT_VEHICLE, existing) if template == VEHICLE else _unused_name("地點", existing, True)
    tracker = Tracker(family_id=family_id, owner_user_id=owner_user_id, template=template, name=name)
    _set_settings(tracker, settings or {})
    db.session.add(tracker)
    db.session.flush()
    return tracker


def place_name_for(label, existing):
    """帳單括號裡的字當地點名；看起來像地址（有數字）時改用「地點一」，使用者可以再改"""
    if label and not re.search(r"\d", label) and not looks_private(label) and len(label) <= NAME_LIMIT:
        if label not in {tracker.name for tracker in existing}:
            return label
    return _unused_name("地點", existing, True)


# ==================== 把單據分到車、地點（衍生，不用先建立） ====================
def _owner_of(family_id):
    from database.models.family.family import Family
    family = db.session.get(Family, family_id)
    return family.owner_user_id if family else None


def _entries_of(records):
    ids = [record.id for record in records]
    found = {}
    for start in range(0, len(ids), 500):
        for entry in TrackerEntry.query.filter(TrackerEntry.invoice_record_id.in_(ids[start:start + 500])):
            found[entry.invoice_record_id] = entry
    return found


def _belongs(record, family_id):
    """記在別的家庭的單據（例如以前待過的家庭）不分到這個家庭的車"""
    return record.family_id is None or record.family_id == family_id


def _next_day(day):
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat()


class _Assigner:
    """同一次整理裡，記得已經分好的車和地點"""

    def __init__(self, family_id, owner_user_id):
        self.family_id, self.owner = family_id, owner_user_id
        self.vehicles = family_trackers(family_id, VEHICLE)
        self.places = family_trackers(family_id, PLACE)
        self.bills = []           # [(place_id, company, kind, start, end)]

    def default_vehicle(self, user_id=None):
        """這個人上次選的車；沒有時是家裡第一台（沒有車時建立「我的車」）"""
        active = [vehicle for vehicle in self.vehicles if not vehicle.is_archived]
        last = last_vehicle_id(user_id, self.family_id) if user_id and len(active) > 1 else None
        chosen = next((vehicle for vehicle in active if vehicle.id == last), None)
        if chosen:
            return chosen
        if active:
            return active[0]
        vehicle = add_tracker(self.family_id, self.owner, VEHICLE)
        self.vehicles.append(vehicle)
        return vehicle

    def vehicle_for(self, record, kind, user_id=None):
        alias = parse_fuel_text(record.shop_name).alias if kind == FUEL else None
        if not alias:
            return self.default_vehicle(user_id)
        for vehicle in self.vehicles:
            if alias in settings_of(vehicle).get("aliases", []):
                return vehicle
        unclaimed = [vehicle for vehicle in self.vehicles if not vehicle.is_archived
                     and not settings_of(vehicle).get("aliases")]
        vehicle = unclaimed[0] if unclaimed else add_tracker(self.family_id, self.owner, VEHICLE)
        if not unclaimed:
            self.vehicles.append(vehicle)
        settings = settings_of(vehicle)
        settings["aliases"] = settings.get("aliases", []) + [alias]
        _set_settings(vehicle, settings)
        return vehicle

    def remember_bill(self, place_id, record):
        text = parse_bill_text(record.shop_name, record.sub_category)
        self.bills.append((place_id, text.company, text.kind, text.period_start, text.period_end))

    def place_for(self, record, chain=True):
        """
        chain=False（表單存的時候）：沒有括號就是家裡第一個地點，不接同公司日期相連的那一期，
        和表單選單下面寫的「會存到：…」一樣（static/js/record-form.js 的 autoPlace）
        """
        text = parse_bill_text(record.shop_name, record.sub_category)
        if text.label:
            for place in self.places:
                if text.label in settings_of(place).get("labels", []):
                    return place
            for place in self.places:                    # 使用者把地點取成和括號一樣的名字
                if not place.is_archived and place.name == text.label:
                    _set_settings(place, {**settings_of(place),
                                          "labels": settings_of(place).get("labels", []) + [text.label]})
                    return place
            place = add_tracker(self.family_id, self.owner, PLACE, place_name_for(text.label, self.places),
                                {"labels": [text.label]})
            self.places.append(place)
            return place
        if chain and (text.period_start or text.period_end):   # 沒有括號：接在同公司、日期相連的那一期
            for place_id, company, kind, start, end in self.bills:
                if company == text.company and kind == text.kind and (
                        (end and text.period_start and _next_day(end) == text.period_start)
                        or (start and text.period_end and _next_day(text.period_end) == start)):
                    return next(place for place in self.places if place.id == place_id)
        active = [place for place in self.places if not place.is_archived]
        if active:
            return active[0]
        place = add_tracker(self.family_id, self.owner, PLACE)
        self.places.append(place)
        return place


def place_in_use(place):
    """這個地點有沒有帳單（垃圾桶裡的也算）"""
    return db.session.scalar(db.select(TrackerEntry.id).where(TrackerEntry.tracker_id == place.id).limit(1)) is not None


def delete_empty_place(place):
    """刪掉沒有任何帳單的地點（例如店名打錯字多出來的）；有帳單時丟出 RecordError。由呼叫的人 commit"""
    if place.template != PLACE:
        raise RecordError("只能刪除地點")
    if place_in_use(place):
        raise RecordError(f"「{place.name}」還有帳單（垃圾桶裡的也算），不能刪除。要搬到別的地點，請改帳單的地點。")
    db.session.delete(place)


def place_has_label(place, label):
    """這個地點是不是店名括號裡寫的那個（記過的括號，或名字一樣）"""
    return label in settings_of(place).get("labels", []) or place.name == label


def last_vehicle_id(user_id, family_id):
    """這個人最近一次存油錢、保養明細時選的車（家裡的、還在用的）；沒有時 None"""
    if not user_id or family_id is None:
        return None
    return db.session.scalar(
        db.select(TrackerEntry.tracker_id).join(Tracker, Tracker.id == TrackerEntry.tracker_id)
        .where(TrackerEntry.created_by == user_id, TrackerEntry.is_deleted.is_(False),
               TrackerEntry.kind.in_((FUEL, MAINT)), Tracker.template == VEHICLE,
               Tracker.is_archived.is_(False), _in_family(family_id))
        .order_by(TrackerEntry.updated_at.desc(), TrackerEntry.id.desc()).limit(1))


def sync_family(family_id, records=None, owner_user_id=None):
    """
    家裡的油錢、保養、水電瓦斯單據都分到車或地點（還沒有時自動建立「我的車」「地點一」），回傳新分好的筆數。
    已經分好的不動；由呼叫的人 commit。可以重複執行
    """
    if family_id is None:
        return 0
    if records is None:
        from database.services.CRUD.services import invoice_service
        records = invoice_service.get_family_invoices(family_id)
    tracked = [(record, record_kind(record)) for record in records
               if not record.is_deleted and _belongs(record, family_id)]
    tracked = [(record, kind) for record, kind in tracked if kind]
    if not tracked:
        return 0
    owner = owner_user_id or _owner_of(family_id)
    assigner = _Assigner(family_id, owner)
    entries = _entries_of([record for record, _ in tracked])
    family_ids = {tracker.id for tracker in assigner.vehicles + assigner.places}
    todo = []
    for record, kind in tracked:
        entry = entries.get(record.id)
        if entry is not None and entry.tracker_id in family_ids and entry.tracker.template == template_for(kind):
            entry.kind, entry.entry_date = kind, to_iso_date(record.invoice_date)
            entry.is_deleted, entry.deleted_at = False, None
            if kind == BILL:
                assigner.remember_bill(entry.tracker_id, record)
        else:
            todo.append((record, kind, entry))
    # 有括號（地點）的帳單先分，沒有括號的才接得上同公司、日期相連的那一期
    todo.sort(key=lambda item: (item[1] == BILL and not parse_bill_text(item[0].shop_name).label,
                                to_iso_date(item[0].invoice_date) or "", item[0].id))
    for record, kind, entry in todo:
        tracker = assigner.place_for(record) if kind == BILL else assigner.vehicle_for(record, kind)
        if kind == BILL:
            assigner.remember_bill(tracker.id, record)
        if entry is None:
            entry = TrackerEntry(invoice_record_id=record.id, source=TEXT, values="{}")
            db.session.add(entry)
        entry.tracker_id, entry.kind = tracker.id, kind
        entry.entry_date = to_iso_date(record.invoice_date)
        entry.is_deleted, entry.deleted_at = False, None
    db.session.flush()
    return len(todo)


def sync_safely(family_id, records=None):
    """頁面打開時整理一次；兩個人同時打開撞到時，第二個人不整理也看得到（下次會整理）"""
    try:
        count = sync_family(family_id, records)
        db.session.commit()
        return count
    except IntegrityError:
        db.session.rollback()
        return 0


# ==================== 明細（交易內容讀到的＋另外填的） ====================
def details(record, entry=None, kind=None):
    """這張單據的明細：另外填的數字優先，沒有時用交易內容讀到的"""
    kind = kind or record_kind(record)
    if kind is None:
        return {}
    parsed, stored = parsed_values(record, kind), values_of(entry)
    merged = {}
    for key in field_keys(kind):
        value = stored.get(key)
        merged[key] = value if value not in (None, "") else parsed.get(key)
    return {key: value for key, value in merged.items() if value is not None}


def entry_of(record):
    """這張單據的明細（包含拿掉的）；沒有時回傳 None"""
    if record is None or record.id is None:
        return None
    return TrackerEntry.query.filter_by(invoice_record_id=record.id).first()


def _number(field_, value):
    if value in (None, ""):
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
        return None
    day = to_iso_date(value) if isinstance(value, str) else None
    if day is None:
        raise RecordError(f"{field_.label}的日期看不懂，例如 2026-01-06")
    return day


def parse_values(kind, raw):
    """送來的 {欄位: 值} → 要存的 {欄位: 值}；只留這種明細有的欄位"""
    if kind not in FIELDS:
        raise RecordError("明細的種類不正確，請重新整理頁面後再試")
    if not isinstance(raw, dict):
        raise RecordError("明細的資料不正確，請重新整理頁面後再試")
    values = {}
    for field_ in FIELDS[kind]:
        value = raw.get(field_.key)
        if field_.kind == "number":
            values[field_.key] = _number(field_, value)
        elif field_.kind == "date":
            values[field_.key] = _date(field_, value)
        elif field_.kind == "flag":
            values[field_.key] = True if value is True or value in ("true", "1", "on") else None
        elif field_.kind == "choice":
            if value in (None, ""):
                values[field_.key] = None
            elif value not in field_.choices:
                raise RecordError(f"請選{field_.label}")
            else:
                values[field_.key] = value
        else:
            values[field_.key] = (_clean(value)[:40] or None) if isinstance(value, str) else None
    if kind == BILL:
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


@dataclass
class DetailForm:
    kind: str
    tracker: object | None            # 選的車或地點；None 是用預設的
    values: dict
    use_pass: object = UNCHANGED      # 洗車：用哪一張套票（VehiclePass）；None 是不用；UNCHANGED 是表單沒有這一格


# ==================== 洗車套票 ====================
def pass_used(item):
    """用掉幾次：連著單據的，單據在垃圾桶裡時不算"""
    return sum(use.count for use in item.uses if use.counts)


def pass_remaining(item):
    return item.total - pass_used(item)


def pass_last_used(item):
    """最後一次用的日期（不算調整）"""
    days = [use.used_on for use in item.uses if use.counts and not use.is_adjustment and use.count > 0]
    return max(days) if days else None


def family_passes(family_id):
    vehicle_ids = [tracker.id for tracker in family_trackers(family_id, VEHICLE, False)]
    if not vehicle_ids:
        return []
    return VehiclePass.query.filter(VehiclePass.tracker_id.in_(vehicle_ids), VehiclePass.is_archived.is_(False)) \
        .order_by(VehiclePass.id).all()


def linked_uses(record):
    if record is None or record.id is None:
        return []
    return VehiclePassUse.query.filter_by(invoice_record_id=record.id, from_record=True).order_by(VehiclePassUse.id).all()


def _parse_use_pass(payload, kind, tracker, membership):
    if kind != MAINT or "use_pass" not in payload:
        return UNCHANGED
    raw = payload["use_pass"]
    if raw in (None, False, ""):
        return None
    if isinstance(raw, bool) or not str(raw).isdigit():
        raise RecordError("請重新勾選洗車套票")
    item = db.session.get(VehiclePass, int(raw))
    vehicle = get_for(membership, item.tracker_id, VEHICLE) if item is not None else None
    if vehicle is None or item.is_archived:
        raise RecordError("找不到這張洗車套票，請重新整理頁面後再試")
    if tracker is not None and tracker.id != vehicle.id:
        raise RecordError("這張洗車套票不是選的這台車的，請重新勾選")
    return item


def uses_pass_for_free(form, amount):
    """0 元、勾了用套票的單據（例如套票洗車）"""
    return isinstance(form, DetailForm) and form.use_pass not in (None, UNCHANGED) and to_number(amount) == 0


def _apply_pass_use(record, form, kind, user_id):
    """洗車單據勾了「用洗車套票」就扣一次、連著這張單據；取消勾選、改成不是洗車時還回去"""
    uses = linked_uses(record)
    wanted = None
    if kind == MAINT and not record.is_deleted and is_wash(record.shop_name, to_number(record.total_amount)):
        if form is UNCHANGED or form.kind != kind or form.use_pass is UNCHANGED:
            wanted = uses[0].vehicle_pass if uses else None              # 表單沒有這一格：照舊
        else:
            wanted = form.use_pass
    kept = None
    for use in uses:
        if wanted is not None and use.pass_id == wanted.id and kept is None:
            kept = use
        else:
            db.session.delete(use)
    if wanted is None:
        return None
    if kept is None:
        if pass_remaining(wanted) <= 0:
            raise RecordError(f"「{wanted.name}」套票已經用完了。次數不對的話，家長可以到車輛頁按「改次數」")
        kept = VehiclePassUse(pass_id=wanted.id, count=1, from_record=True, invoice_record_id=record.id,
                              created_by=user_id)
        db.session.add(kept)
    kept.used_on = to_iso_date(record.invoice_date) or stats_service.today().isoformat()
    return kept


def parse_details(data, membership):
    """
    單據表單的「明細」：
    - 沒有送 → UNCHANGED（舊的頁面，或分類不是油錢、保養、水電瓦斯），不動原本的數字
    - {"kind": "fuel", "tracker_id": 1, "values": {...}} → DetailForm
    """
    if not isinstance(data, dict) or data.get("明細") is None:
        return UNCHANGED
    payload = data["明細"]
    if not isinstance(payload, dict) or payload.get("kind") not in FIELDS:
        raise RecordError("明細的資料不正確，請重新整理頁面後再試")
    kind = payload["kind"]
    tracker = None
    tracker_id = payload.get("tracker_id")
    if tracker_id not in (None, ""):
        if isinstance(tracker_id, bool) or not str(tracker_id).isdigit():
            raise RecordError("請重新選車子或地點")
        tracker = get_for(membership, int(tracker_id), template_for(kind))
        if tracker is None:
            raise RecordError("這台車或這個地點不在你的家庭裡，請重新整理頁面後再試")
    values = parse_values(kind, payload.get("values") or {})
    use_pass = _parse_use_pass(payload, kind, tracker, membership)
    if tracker is None and use_pass not in (None, UNCHANGED):
        tracker = get_for(membership, use_pass.tracker_id, VEHICLE)          # 用哪台車的套票，就是哪台車
    return DetailForm(kind, tracker, values, use_pass)


def save_details(record, form, user_id, family_id):
    """
    存單據時一起存明細，在同一個交易裡；由呼叫的人 commit。
    表單的分類對不上明細的種類時（例如改成停車費）不存；只存和交易內容讀到的不一樣的數字
    """
    kind = record_kind(record)
    entry = entry_of(record)
    if entry is not None:
        entry.entry_date = to_iso_date(record.invoice_date)
    _apply_pass_use(record, form, kind if family_id is not None else None, user_id)
    if form is UNCHANGED or kind is None or form.kind != kind or family_id is None:
        return entry
    tracker = form.tracker
    label = parse_bill_text(record.shop_name, record.sub_category).label if kind == BILL else None
    if tracker is None and entry is not None and entry.tracker and entry.tracker.template == template_for(kind) \
            and not (label and not place_has_label(entry.tracker, label)):     # 店名的括號改成別的地點：重新分
        tracker = entry.tracker
    if tracker is None:
        assigner = _Assigner(family_id, user_id)
        tracker = assigner.place_for(record, chain=False) if kind == BILL else assigner.vehicle_for(record, kind, user_id)
    parsed = parsed_values(record, kind)
    values = {key: value for key, value in form.values.items() if parsed.get(key) != value}
    if entry is None:
        entry = TrackerEntry(invoice_record_id=record.id, created_by=user_id)
        db.session.add(entry)
    elif entry.created_by is None:                       # 匯入、自動分的：第一個存明細的人算是他選的（下次預設這台車）
        entry.created_by = user_id
    entry.tracker_id, entry.kind, entry.source = tracker.id, kind, USER if values else (entry.source or TEXT)
    entry.entry_date = to_iso_date(record.invoice_date)
    entry.is_deleted, entry.deleted_at = False, None
    entry.values = json.dumps(values, ensure_ascii=False)
    if kind in (FUEL, MAINT) and entry.created_by == user_id:
        entry.updated_at = datetime.now()               # 剛剛存的這台車就是「上次選的車」（沒改任何數字也算）
    db.session.flush()
    return entry


def form_value(record):
    """編輯頁：{"kind", "tracker_id", "values"（交易內容讀到的也放進去）, "from_text"}；不是這三種時 None"""
    kind = record_kind(record)
    if kind is None:
        return None
    entry = entry_of(record)
    stored = values_of(entry)
    merged = details(record, entry, kind)
    uses = linked_uses(record) if kind == MAINT else []
    kept = entry is not None and not entry.is_deleted and entry.tracker is not None
    return {"kind": kind, "tracker_id": entry.tracker_id if kept else None,
            "tracker_name": entry.tracker.name if kept else None,
            "values": merged, "from_text": sorted(key for key in merged if stored.get(key) in (None, "")),
            "use_pass": uses[0].pass_id if uses else None}


def ensure_family_trackers(family_id):
    """
    表單打開時：家裡有還沒分到車或地點的油錢、保養、水電瓦斯單據（例如匯入後還沒打開過車輛頁），先分好，
    表單才選得到車和地點。只查一筆有沒有，沒有就不做事；可以重複執行
    """
    from database.models.invoice import InvoiceRecord
    from database.services.CRUD.services import invoice_service
    subs = tuple({*FUEL_SUBS, *MAINT_SUBS, *BILL_SUBS})
    try:
        waiting = db.session.scalar(
            db.select(InvoiceRecord.id)
            .outerjoin(TrackerEntry, TrackerEntry.invoice_record_id == InvoiceRecord.id)
            .where(invoice_service.visible_in_family(family_id), InvoiceRecord.is_deleted.is_(False),
                   InvoiceRecord.sub_category.in_(subs), TrackerEntry.id.is_(None),
                   InvoiceRecord.category.in_((TRANSPORT, HOUSING)) | InvoiceRecord.category.is_(None))
            .limit(1))
        if waiting is not None:
            sync_safely(family_id)
    except SQLAlchemyError:
        db.session.rollback()


def form_state(membership):
    """單據表單要的車、地點和分類規則（static/js/record-form.js 的 formDetails）；唯讀家人、沒有家庭時是 None"""
    if not can_record(membership):
        return None
    family_id = membership.family_id
    ensure_family_trackers(family_id)
    cars = family_trackers(family_id, VEHICLE, False)
    last = last_vehicle_id(membership.user_id, family_id) if len(cars) > 1 else None
    return {
        "車": [{"id": tracker.id, "name": tracker.name, "aliases": settings_of(tracker).get("aliases", [])}
              for tracker in cars],
        "預設車": last if any(tracker.id == last for tracker in cars) else (cars[0].id if cars else None),
        "套票": [{"id": item.id, "vehicle_id": item.tracker_id, "name": item.name, "remaining": pass_remaining(item),
                "last_used": pass_last_used(item)} for item in family_passes(family_id)],
        "地點": [{"id": tracker.id, "name": tracker.name, "labels": settings_of(tracker).get("labels", [])}
                for tracker in family_trackers(family_id, PLACE, False)],
        "規則": {kind: {"category": category, "subs": list(subs)} for kind, (category, subs) in RULES.items()},
        "種類": list(UTILITY_KINDS),
    }


# ==================== 算法（固定的函式） ====================
def ratio(top, bottom, digits=2):
    if top is None or not bottom:
        return None
    return round(top / bottom, digits)


def actual_km_per_liter(trip_km, liters):
    """實際油耗＝這次里程 ÷ 公升（每次加油 trip 歸零）"""
    return ratio(trip_km, liters)


def round_half_up(value, digits=1):
    """四捨五入（.5 一律進位、負數對稱），和 static/js/record-form.js 的 roundHalfUp 一樣；
    Python 的 round() 是「五成雙」，0.25 會變 0.2，表單和車輛頁才會差 0.1"""
    if value is None:
        return None
    factor = 10 ** digits
    result = math.floor(abs(value) * factor + 0.5 + 1e-9) / factor
    return math.copysign(result, value) if result else 0.0


def deviation_percent(computer, actual):
    """車上電腦和實際差幾 %：(電腦 − 實際) ÷ 實際，取到小數一位。actual 要傳沒有四捨五入過的 里程 ÷ 公升"""
    if computer is None or not actual:
        return None
    return round_half_up((computer - actual) / actual * 100, 1)


def fuel_deviation(computer, trip_km, liters):
    """表單和車輛頁共用：實際油耗不先四捨五入，兩邊才會一樣"""
    if computer is None or trip_km is None or not liters:
        return None
    return deviation_percent(computer, trip_km / liters)


def price_mismatch(amount, liters, posted_price, discount=False):
    """金額 ÷ 公升 和寫的單價差超過 1%（可能打錯字，或有折扣）；使用者勾了「有折扣」就不算"""
    if discount or amount is None or not liters or not posted_price:
        return False
    return abs(amount / liters - posted_price) / posted_price > PRICE_TOLERANCE


def unit_price(amount, usage):
    """每度單價：用量是 0 時算不出來"""
    return ratio(amount, usage)
