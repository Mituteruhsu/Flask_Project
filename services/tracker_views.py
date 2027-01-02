# services/tracker_views.py
"""
車輛頁、水電瓦斯頁要的數字，全部從主帳單據算（services/trackers.py 負責分到哪台車、哪個地點，和讀交易內容）。

車輛：
- 實際油耗＝這次里程 ÷ 公升（我們自己算的：車上電腦的數字和實際有落差，所以另外算給你對照）
- 偏差＝(車上電腦 − 實際) ÷ 實際；全年油耗＝里程加起來 ÷ 公升加起來
- 單價：有寫就用寫的，沒寫用 金額 ÷ 公升；兩個差超過 1% 標「待確認」（不改主帳的文字）
- 總成本＝已繳的車貸＋油錢＋保養（車貸不是單據，不算進花費總覽）
水電瓦斯：
- 每度單價＝金額 ÷（本期計費度數＋分攤度數）
- 和去年比用「計費期間」：同一個地點、同一種，去年的哪一期和這一期（往前推一年）重疊最多；
  沒有去年的紀錄時用帳單上印的去年同期度數，兩個都沒有就是「沒有去年的資料」
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from core.database import db
from database.models.tracker import VehicleLoanInstallment, VehiclePass
from services import stats_service
from services import trackers as tk
from services.invoice_fields import to_iso_date, to_number


def _tidy(number, digits=2):
    if number is None:
        return None
    number = round(number, digits)
    return int(number) if float(number).is_integer() else number


def _amount(record):
    return to_number(record.total_amount)


def grouped(family_id, records, template):
    """{車或地點的 id: [(單據, 明細)]}，單據照日期排，舊的在前；只算這個家庭的"""
    wanted = (tk.FUEL, tk.MAINT) if template == tk.VEHICLE else (tk.BILL,)
    matching = [record for record in records if not record.is_deleted and tk._belongs(record, family_id)
                and tk.record_kind(record) in wanted]
    entries = tk._entries_of(matching)
    result = defaultdict(list)
    for record in sorted(matching, key=lambda item: (to_iso_date(item.invoice_date) or "", item.id)):
        entry = entries.get(record.id)
        if entry is not None and entry.tracker is not None and entry.tracker.template == template:
            result[entry.tracker_id].append((record, entry))
    return result


# ==================== 車輛 ====================
@dataclass
class Fill:
    record: object
    entry: object
    day: str | None
    vendor: str | None
    product: str | None
    amount: float | None
    liters: float | None
    trip_km: float | None
    posted_price: float | None
    tm: float | None                     # 車上電腦這一段的油耗 km/L
    cum: float | None                    # 車上電腦的累計油耗 km/L
    from_text: tuple = ()
    can_edit: bool = False
    discount: bool = False               # 使用者勾了「有折扣」：單價對不上不算待確認

    @property
    def paid_price(self):
        """實付單價＝金額 ÷ 公升"""
        return tk.ratio(self.amount, self.liters)

    @property
    def unit_price(self):
        return self.posted_price if self.posted_price is not None else self.paid_price

    @property
    def actual(self):
        return tk.actual_km_per_liter(self.trip_km, self.liters)

    @property
    def deviation(self):
        return tk.fuel_deviation(self.tm, self.trip_km, self.liters)      # 和表單一樣：實際油耗不先四捨五入

    @property
    def cum_deviation(self):
        return tk.fuel_deviation(self.cum, self.trip_km, self.liters)

    @property
    def price_flag(self):
        return tk.price_mismatch(self.amount, self.liters, self.posted_price, self.discount)

    @property
    def per_km(self):
        return tk.ratio(self.amount, self.trip_km)

    @property
    def missing(self):
        return [label for label, value in (("公升", self.liters), ("這次里程", self.trip_km),
                                           ("車上電腦油耗", self.tm)) if value is None]


@dataclass
class Maint:
    record: object
    entry: object
    day: str | None
    vendor: str | None
    item: str | None
    odometer: int | None
    amount: float | None
    pass_total: int | None
    can_edit: bool = False
    pass_name: str | None = None         # 這張單據用了哪張套票（例如「洗車」）；沒用時 None

    @property
    def paid_by_pass(self):
        """用套票、沒有另外付錢：清單寫「用套票」，不寫 NT$ 0"""
        return self.pass_name is not None and not self.amount


@dataclass
class MonthRow:
    month: str
    count: int
    amount: float
    km: float
    liters: float
    measured: int = 0                    # 有里程、公升的次數；0 時畫面寫「缺里程」

    @property
    def km_per_liter(self):
        return tk.ratio(self.km, self.liters) if self.measured and self.liters else None

    @property
    def missing_km(self):
        return self.measured == 0


@dataclass
class PassView:
    item: object
    used: int
    uses: list                           # 新的在前；連著單據、單據在垃圾桶裡的不列
    last_used: str | None = None

    @property
    def remaining(self):
        return self.item.total - self.used


@dataclass
class LoanView:
    installments: list                   # 照期數
    reminders: list                      # 7 天內要繳、或過期還沒繳的 [(期, 還有幾天)]

    @property
    def paid(self):
        return [item for item in self.installments if item.paid_on]

    @property
    def unpaid(self):
        return [item for item in self.installments if not item.paid_on]

    @property
    def paid_total(self):
        return _tidy(sum(float(item.amount) for item in self.paid)) or 0

    @property
    def unpaid_total(self):
        return _tidy(sum(float(item.amount) for item in self.unpaid)) or 0

    @property
    def next_unpaid(self):
        """下一期還沒繳的（最早的應繳日）"""
        unpaid = self.unpaid
        return unpaid[0] if unpaid else None

    def paid_in(self, year):
        return _tidy(sum(float(item.amount) for item in self.paid if item.paid_on[:4] == str(year))) or 0


@dataclass
class KmBasis:
    """每公里用的油錢和里程：只算有里程（和金額）的那幾次加油，缺里程的油錢不算進去，不然每公里會偏高"""
    fuel: float
    km: float
    skipped: int = 0                     # 沒算進每公里的加油次數（缺里程）


def km_basis(fills):
    """油耗分頁的每公里、總成本的每公里都用這個，兩邊的規則才一樣"""
    known = [fill for fill in fills if fill.trip_km and fill.amount is not None]
    return KmBasis(_tidy(sum(fill.amount for fill in known)) or 0, _tidy(sum(fill.trip_km for fill in known)) or 0,
                   len(fills) - len(known))


@dataclass
class Cost:
    fuel: float
    maint: float
    loan: float | None                   # 看不到車貸的人是 None
    km: float
    fuel_for_km: float | None = None     # 有里程的那幾次加油的油錢（km_basis）；None 時用全部的油錢
    skipped: int = 0                     # 每公里沒算進去的加油次數（缺里程）

    @property
    def total(self):
        return _tidy(self.fuel + self.maint + (self.loan or 0))

    @property
    def _fuel_km(self):
        return self.fuel if self.fuel_for_km is None else self.fuel_for_km

    @property
    def per_km(self):
        """每公里（含車貸）：油錢只算有里程的那幾次，保養、車貸全部算"""
        return tk.ratio(_tidy(self._fuel_km + self.maint + (self.loan or 0)), self.km)

    @property
    def running(self):
        """油錢＋保養（不含車貸）"""
        return _tidy(self.fuel + self.maint)

    @property
    def running_per_km(self):
        """每公里的油錢＋保養（不含車貸）；油錢只算有里程的那幾次"""
        return tk.ratio(_tidy(self._fuel_km + self.maint), self.km)


@dataclass
class VehicleSummary:
    vehicle: object
    year: int
    years: list
    fills: list                          # 這一年，新的在前
    months: list
    maint: list                          # 這一年，新的在前
    passes: list
    loan: LoanView | None
    year_cost: Cost
    all_cost: Cost
    suggested_passes: list = field(default_factory=list)

    @property
    def total_amount(self):
        return _tidy(sum(fill.amount or 0 for fill in self.fills)) or 0

    @property
    def measured(self):
        return [fill for fill in self.fills if fill.actual is not None]

    @property
    def total_km(self):
        return _tidy(sum(fill.trip_km for fill in self.measured)) or 0

    @property
    def km_per_liter(self):
        """全年油耗＝里程加起來 ÷ 公升加起來（只算兩個都有的）"""
        measured = self.measured
        return tk.ratio(sum(f.trip_km for f in measured), sum(f.liters for f in measured)) if measured else None

    @property
    def avg_price(self):
        priced = [fill for fill in self.fills if fill.amount is not None and fill.liters]
        return tk.ratio(sum(f.amount for f in priced), sum(f.liters for f in priced)) if priced else None

    @property
    def km_basis(self):
        return km_basis(self.fills)

    @property
    def per_km(self):
        """每公里油錢：只算有里程的那幾次（和總成本的每公里同一個規則）"""
        basis = self.km_basis
        return tk.ratio(basis.fuel, basis.km)

    @property
    def compared(self):
        return [fill for fill in self.fills if fill.deviation is not None]

    @property
    def tm_average(self):
        compared = self.compared
        return _tidy(sum(f.tm for f in compared) / len(compared)) if compared else None

    @property
    def actual_average(self):
        compared = self.compared
        return _tidy(sum(f.actual for f in compared) / len(compared)) if compared else None

    @property
    def avg_deviation(self):
        compared = self.compared
        return tk.round_half_up(sum(f.deviation for f in compared) / len(compared), 1) if compared else None

    @property
    def to_check(self):
        """待確認：單價對不上、或缺公升／里程"""
        return [fill for fill in self.fills if fill.price_flag or fill.liters is None or fill.trip_km is None]

    @property
    def missing_tm(self):
        return sum(1 for fill in self.fills if fill.tm is None)

    @property
    def maint_total(self):
        return _tidy(sum(item.amount or 0 for item in self.maint)) or 0


def _fill(record, entry, membership):
    values = tk.details(record, entry, tk.FUEL)
    stored = tk.values_of(entry)
    text = tk.parse_fuel_text(record.shop_name)
    return Fill(record, entry, to_iso_date(record.invoice_date), text.vendor, text.product, _amount(record),
                to_number(values.get("liters")), to_number(values.get("trip_km")), to_number(values.get("posted_price")),
                to_number(values.get("tm_kml")), to_number(values.get("cum_kml")),
                tuple(key for key in values if stored.get(key) in (None, "")),
                _can_edit(membership, record), values.get("discount") is True)


def _maint(record, entry, membership):
    values = tk.details(record, entry, tk.MAINT)
    text = tk.parse_maint_text(record.shop_name)
    uses = tk.linked_uses(record)
    return Maint(record, entry, to_iso_date(record.invoice_date), text.vendor, values.get("item"),
                 to_number(values.get("odometer")), _amount(record), text.pass_total, _can_edit(membership, record),
                 uses[0].vehicle_pass.name if uses else None)


def _can_edit(membership, record):
    return membership is not None and tk.can_record(membership) and membership.can_edit_record(record)


def pass_views(vehicle):
    passes = VehiclePass.query.filter_by(tracker_id=vehicle.id, is_archived=False).order_by(VehiclePass.id).all()
    return [PassView(item, tk.pass_used(item), [use for use in reversed(item.uses) if use.counts], tk.pass_last_used(item))
            for item in passes]


def loan_view(vehicle, today=None):
    today = today or stats_service.today()
    installments = VehicleLoanInstallment.query.filter_by(tracker_id=vehicle.id).order_by(
        VehicleLoanInstallment.due_date, VehicleLoanInstallment.number).all()
    soon = (today + timedelta(days=7)).isoformat()
    reminders = [(item, (date.fromisoformat(item.due_date) - today).days) for item in installments
                 if not item.paid_on and item.due_date <= soon]
    return LoanView(installments, reminders)


def vehicle_summary(vehicle, rows, membership=None, year=None):
    """rows：grouped() 裡這台車的 [(單據, 明細)]"""
    fills = [_fill(record, entry, membership) for record, entry in rows if tk.record_kind(record) == tk.FUEL]
    maint = [_maint(record, entry, membership) for record, entry in rows if tk.record_kind(record) == tk.MAINT]
    loan = loan_view(vehicle) if membership is not None and tk.can_see_loan(membership) else None
    years = {int(item.day[:4]) for item in fills + maint if item.day}
    if loan:
        years |= {int(item.due_date[:4]) for item in loan.installments}
    years = sorted(years, reverse=True) or [stats_service.today().year]
    # 沒指定年份時看今年（或最近有紀錄的一年），不會因為車貸排到明年就打開明年的空白頁
    this_year = stats_service.today().year
    chosen = year if year in years else next((item for item in years if item <= this_year), years[0])
    if loan and chosen < stats_service.today().year:
        loan.reminders = []              # 看以前的年份時不提醒過期沒繳（提醒只在看今年時出現）

    def in_year(item):
        return bool(item.day) and int(item.day[:4]) == chosen

    year_fills = [fill for fill in fills if in_year(fill)]
    months = {}
    for fill in year_fills:
        row = months.setdefault(fill.day[:7], MonthRow(fill.day[:7], 0, 0, 0, 0))
        row.count += 1
        row.amount = _tidy(row.amount + (fill.amount or 0))
        if fill.actual is not None:
            row.km, row.liters = _tidy(row.km + fill.trip_km), _tidy(row.liters + fill.liters, 3)
            row.measured += 1
    year_maint = [item for item in maint if in_year(item)]
    def cost(fill_items, maint_items, loan_amount):
        basis = km_basis(fill_items)
        return Cost(_tidy(sum(f.amount or 0 for f in fill_items)) or 0, _tidy(sum(m.amount or 0 for m in maint_items)) or 0,
                    loan_amount, basis.km, basis.fuel, basis.skipped)

    passes = pass_views(vehicle)
    known = {item.item.bought_record_id for item in passes}
    return VehicleSummary(
        vehicle=vehicle, year=chosen, years=years, fills=year_fills[::-1],
        months=[months[key] for key in sorted(months)], maint=year_maint[::-1], passes=passes, loan=loan,
        year_cost=cost(year_fills, year_maint, loan.paid_in(chosen) if loan else None),
        all_cost=cost(fills, maint, loan.paid_total if loan else None),
        suggested_passes=[item for item in maint if item.pass_total and item.record.id not in known][::-1],
    )


# 車輛頁的分頁：一次只畫選到的那一頁（?tab=…），不用 JavaScript 也能切換
VEHICLE_TABS = (("fuel", "油耗"), ("service", "保養"), ("pass", "套票"), ("loan", "車貸"), ("cost", "總成本"))
DEFAULT_TAB = "fuel"


def vehicle_tabs(can_see_loan):
    """看得到的分頁 [(代號, 名稱)]：車貸只給家長"""
    return [(key, label) for key, label in VEHICLE_TABS if key != "loan" or can_see_loan]


def pick_tab(value, can_see_loan):
    """網址上的 tab；不認得的、小孩要看車貸的，都回到油耗"""
    return value if value in dict(vehicle_tabs(can_see_loan)) else DEFAULT_TAB


def short_due(day, today=None):
    """車貸應繳日的短寫法：今年 12/31，其他年份 2027/1/31"""
    today = today or stats_service.today()
    month_day = f"{int(day[5:7])}/{int(day[8:10])}"
    return month_day if day[:4] == str(today.year) else f"{int(day[:4])}/{month_day}"


def overdue_days(day, today=None):
    """車貸應繳日過了幾天（還沒到、當天、日期看不懂是 0）"""
    today = today or stats_service.today()
    try:
        due = date.fromisoformat(str(day)[:10])
    except (TypeError, ValueError):
        return 0
    return max((today - due).days, 0)


def vehicle_line(vehicle, rows):
    """列表頁的一行：幾次加油、全年油耗"""
    fills = [_fill(record, entry, None) for record, entry in rows if tk.record_kind(record) == tk.FUEL]
    measured = [fill for fill in fills if fill.actual is not None]
    parts = [f"{len(fills)} 次加油"]
    if measured:
        parts.append(f"油耗 {tk.ratio(sum(f.trip_km for f in measured), sum(f.liters for f in measured)):g} km/L")
    maint = sum(1 for record, _ in rows if tk.record_kind(record) == tk.MAINT)
    if maint:
        parts.append(f"{maint} 次保養")
    return "・".join(parts)


def loan_reminders(membership, today=None):
    """花費總覽的提醒：7 天內要繳、或過期還沒繳的車貸（只給家長）；[(車, 期, 還有幾天)]"""
    if not tk.can_see_loan(membership):
        return []
    today = today or stats_service.today()
    vehicles = {vehicle.id: vehicle for vehicle in tk.family_trackers(membership.family_id, tk.VEHICLE)}
    if not vehicles:
        return []
    soon = (today + timedelta(days=7)).isoformat()
    due = db.session.scalars(db.select(VehicleLoanInstallment).where(
        VehicleLoanInstallment.tracker_id.in_(list(vehicles)), VehicleLoanInstallment.paid_on.is_(None),
        VehicleLoanInstallment.due_date <= soon).order_by(VehicleLoanInstallment.due_date)).all()
    return [(vehicles[item.tracker_id], item, (date.fromisoformat(item.due_date) - today).days) for item in due]


# ==================== 水電瓦斯 ====================
def _short(day):
    return f"{int(day[:4])}/{int(day[5:7])}/{int(day[8:])}"


@dataclass
class Bill:
    record: object
    entry: object
    kind: str
    start: str | None
    end: str | None
    usage: float | None
    shared: float | None
    bill_last_year: float | None         # 帳單上印的去年同期
    amount: float | None
    can_edit: bool = False

    @property
    def day(self):
        return to_iso_date(self.record.invoice_date)

    @property
    def month(self):
        """對齊用：計費期間的最後一天，沒有時用單據日期"""
        day = self.end or self.day
        return day[:7] if day else None

    @property
    def year(self):
        return int(self.month[:4]) if self.month else None

    @property
    def billed(self):
        if self.usage is None:
            return None
        return _tidy(self.usage + (self.shared or 0))

    @property
    def unit_price(self):
        return tk.unit_price(self.amount, self.billed)

    @property
    def label(self):
        if self.start and self.end:
            return f"{_short(self.start)}–{_short(self.end)}"
        return f"{int(self.month[:4])} 年 {int(self.month[5:])} 月" if self.month else "日期讀不到"


@dataclass
class YearRow:
    bill: Bill
    last_usage: float | None
    source: str | None                   # "去年的紀錄" / "帳單上的去年同期" / None（沒有去年的資料）
    last_bill: Bill | None = None

    @property
    def change(self):
        if self.bill.usage is None or not self.last_usage:
            return None
        return round((self.bill.usage - self.last_usage) / self.last_usage * 100)

    @property
    def last_amount(self):
        """去年同一期的金額（帳單上印的去年同期沒有金額）"""
        return self.last_bill.amount if self.last_bill else None

    @property
    def excludes_shared(self):
        """和去年比只看計費度數；這期或去年那期有分攤度數時要說「不含分攤度數」（每度單價有算分攤）"""
        return bool(self.bill.shared or (self.last_bill and self.last_bill.shared))


def _plus_year(day):
    value = date.fromisoformat(day)
    try:
        return value.replace(year=value.year + 1)
    except ValueError:                   # 2/29
        return value.replace(year=value.year + 1, day=28)


def _overlap(bill, other):
    """other 往後推一年，和 bill 的計費期間重疊幾天"""
    start, end = date.fromisoformat(bill.start), date.fromisoformat(bill.end)
    other_start, other_end = _plus_year(other.start), _plus_year(other.end)
    return (min(end, other_end) - max(start, other_start)).days + 1


def _month_gap(a, b):
    return abs((int(a[:4]) * 12 + int(a[5:7])) - (int(b[:4]) * 12 + int(b[5:7])))


def pair_last_year(bill, candidates):
    """去年同一期：同一種，計費期間往前推一年重疊最多的一期（至少重疊一半）；沒有期間時看最後一個月差 11–13 個月"""
    others = [other for other in candidates if other is not bill and other.kind == bill.kind and other.usage is not None]
    if bill.start and bill.end:
        length = (date.fromisoformat(bill.end) - date.fromisoformat(bill.start)).days + 1
        scored = []
        for other in others:
            if other.start and other.end and other.end < bill.start:
                other_length = (date.fromisoformat(other.end) - date.fromisoformat(other.start)).days + 1
                days = _overlap(bill, other)
                if days > 0 and days * 2 >= min(length, other_length):
                    scored.append((days, other.end, other))
        if scored:
            other = max(scored, key=lambda item: item[:2])[2]
            return YearRow(bill, other.usage, "去年的紀錄", other)
    elif bill.month:
        close = [(abs(_month_gap(bill.month, other.month) - 12), other.month, other) for other in others
                 if other.month and other.month < bill.month and abs(_month_gap(bill.month, other.month) - 12) <= 1]
        if close:
            other = min(close, key=lambda item: item[:2])[2]
            return YearRow(bill, other.usage, "去年的紀錄", other)
    if bill.bill_last_year is not None:
        return YearRow(bill, bill.bill_last_year, "帳單上的去年同期")
    return YearRow(bill, None, None)


@dataclass
class KindSeries:
    kind: str
    bills: list                          # 新的在前（全部年份）
    rows: list                           # 選的那一年 [YearRow]，舊的在前

    @property
    def latest(self):
        return self.bills[0] if self.bills else None

    @property
    def latest_row(self):
        return pair_last_year(self.bills[0], self.bills) if self.bills else None

    @property
    def avg_unit_price(self):
        priced = [bill for bill in self.bills if bill.amount is not None and bill.billed]
        return tk.ratio(sum(b.amount for b in priced), sum(b.billed for b in priced)) if priced else None

    @property
    def highest(self):
        return max([row.bill.usage or 0 for row in self.rows] + [row.last_usage or 0 for row in self.rows] + [0])

    @property
    def missing_usage(self):
        return sum(1 for bill in self.bills if bill.usage is None)


KIND_ORDER = {kind: index for index, kind in enumerate(tk.UTILITY_KINDS)}


def _bill(record, entry, membership):
    values = tk.details(record, entry, tk.BILL)
    return Bill(record, entry, values.get("kind") or "未分種類", values.get("period_start"), values.get("period_end"),
                to_number(values.get("usage")), to_number(values.get("shared_usage")),
                to_number(values.get("last_year_usage")), _amount(record), _can_edit(membership, record))


@dataclass
class PlaceSummary:
    place: object
    year: int
    years: list
    series: list                         # [KindSeries]


def place_summary(place, rows, membership=None, year=None):
    bills = [_bill(record, entry, membership) for record, entry in rows]
    bills.sort(key=lambda bill: (bill.month or "", bill.record.id))
    years = sorted({bill.year for bill in bills if bill.year}, reverse=True) or [stats_service.today().year]
    chosen = year if year in years else years[0]
    by_kind = defaultdict(list)
    for bill in bills:
        by_kind[bill.kind].append(bill)
    series = []
    for kind in sorted(by_kind, key=lambda key: KIND_ORDER.get(key, 99)):
        items = by_kind[kind]
        series.append(KindSeries(kind, items[::-1], [pair_last_year(bill, items) for bill in items if bill.year == chosen]))
    return PlaceSummary(place, chosen, years, series)


# ==================== 單據明細頁 ====================
def _fmt(value, unit="", digits=2):
    if value is None:
        return None
    text = f"{value:,.{digits}f}".rstrip("0").rstrip(".") if isinstance(value, float) else f"{value:,}"
    return f"{text} {unit}".strip()


def record_facts(record, membership):
    """單據明細頁的「油耗」「度數」：(標題, 車或地點, [(名稱, 文字)])；不是這幾種、或不是這個家庭的時 None"""
    kind = tk.record_kind(record)
    family_id = getattr(membership, "family_id", None)
    if kind is None or family_id is None or not tk._belongs(record, family_id):
        return None
    entry = tk.entry_of(record)
    tracker = entry.tracker if entry is not None and tk.get_for(membership, entry.tracker_id) else None
    if kind == tk.FUEL:
        fill = _fill(record, entry, None)
        facts = [("公升", _fmt(fill.liters, "L", 3)), ("這次里程", _fmt(fill.trip_km, "km", 1)),
                 ("單價", _fmt(fill.unit_price, "元/L")), ("實際油耗", _fmt(fill.actual, "km/L")),
                 ("車上電腦油耗", _fmt(fill.tm, "km/L")),
                 ("偏差", None if fill.deviation is None else f"{'+' if fill.deviation > 0 else ''}{fill.deviation:g}%"),
                 ("累計油耗", _fmt(fill.cum, "km/L"))]
        if fill.discount and fill.paid_price is not None:
            facts.append(("有折扣", f"實付 {_fmt(fill.paid_price, '元/L')}"))
        elif fill.price_flag:
            facts.append(("待確認", f"寫的單價和 金額 ÷ 公升（{_fmt(fill.paid_price, '元/L')}）差超過 1%"))
        title = "加油"
    elif kind == tk.MAINT:
        item = _maint(record, entry, None)
        facts, title = [("項目", item.item), ("里程", _fmt(item.odometer, "km"))], "保養"
    else:
        bill = _bill(record, entry, None)
        facts = [("種類", bill.kind), ("計費期間", bill.label if bill.start else None),
                 ("度數", _fmt(bill.usage, "度", 1)), ("分攤度數", _fmt(bill.shared, "度", 1)),
                 ("每度", _fmt(bill.unit_price, "元")), ("帳單上的去年同期", _fmt(bill.bill_last_year, "度", 1))]
        title = "帳單度數"
    return title, tracker, [(name, text) for name, text in facts if text]
