# services/stats_service.py
"""
家庭花費統計：把單據整理成花費總覽、分類、常買品項、成員與單據種類的花費，並提供查詢。

分類金額一定會加總成單據總金額，每張單據的差額這樣處理：
- 沒有品項：整張的金額放進這張選的分類，沒有選就是「未分類」。
- 品項加總比總金額少（沒有單價、稅額外加…）：差額放進「未分類」。
- 品項加總比總金額多（整張打折）：差額是負數，放進「折扣與差額」。
  單價是負數的品項（折價券）也放在這裡。兩者分開，才不會互相抵銷而看不出來。
- 差額不到 1 元是四捨五入造成的，併入該張金額最大的分類。
- 沒有品項的退款（總金額是負數）在原本的分類扣掉，不放進「折扣與差額」。

日期或金額讀不到的單據不會算進任何金額，但一定會回報張數。
"""
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from services.document_kinds import DOCUMENT_KINDS
from services.export_service import CATEGORY_LABELS, UNCATEGORIZED, read_items, whole_category
from services.export_service import tags_of
from services.invoice_fields import NO_NUMBER, search_key, to_iso_date, to_number
from services.payment import UNKNOWN, cycle_label, cycle_months

DISCOUNT = "折扣與差額"
CATEGORIES = [*CATEGORY_LABELS.values(), UNCATEGORIZED, DISCOUNT]

TREND_MONTHS = 6
TOP_ITEMS = 10
PAGE_SIZE = 20

TAIWAN = timezone(timedelta(hours=8))


# ==================== 月份 ====================
def today():
    """台灣的今天；雲端主機的時區可能不同，不能直接用主機日期"""
    return datetime.now(TAIWAN).date()


def parse_month(text):
    """'2026-01'、'115/1' 轉成 'YYYY-MM'，看不懂時回傳 None"""
    day = to_iso_date(f"{text or ''}-1".replace("/", "-"))
    return day[:7] if day else None


def shift_month(month, offset):
    """往前或往後推幾個月"""
    count = int(month[:4]) * 12 + int(month[5:7]) - 1 + offset
    return f"{count // 12:04d}-{count % 12 + 1:02d}"


# ==================== 單張單據 ====================
@dataclass(frozen=True)
class Entry:
    """讀成可計算格式的單據；day 或 amount 是 None 代表原始資料讀不到"""
    invoice: object
    day: str | None
    amount: float | None

    @property
    def month(self):
        return self.day[:7] if self.day else None

    @property
    def readable(self):
        return self.day is not None and self.amount is not None

    @property
    def title(self):
        """列表上一眼認得出的名稱：店名；沒有店名時寫買了什麼；都沒有就寫分類。None 時改用種類和號碼"""
        if self.invoice.shop_name:
            return self.invoice.shop_name
        items = read_items(self.invoice)
        if items:
            return items[0].name + (f" 等 {len(items)} 項" if len(items) > 1 else "")
        category = whole_category(self.invoice)
        return None if category == UNCATEGORIZED else category

    @property
    def number_text(self):
        """種類與號碼放在名稱下面的小字；沒有號碼就只寫種類"""
        kind = DOCUMENT_KINDS.get(self.invoice.document_kind)
        label = kind.label if kind else ""
        number = self.invoice.invoice_num
        return f"{label} {number}".strip() if number and number != NO_NUMBER else label


def read_invoices(invoices):
    return [Entry(invoice, to_iso_date(invoice.invoice_date), to_number(invoice.total_amount))
            for invoice in invoices]


def payments_used(invoices):
    """單據上出現過的付款方式，給查詢用；有單據沒有記時，最後加上 UNKNOWN"""
    used = {invoice.payment_method for invoice in invoices}
    return sorted(used - {None}) + [UNKNOWN] * (None in used)


def months_with_invoices(invoices):
    """有單據的月份，新到舊"""
    return sorted({entry.month for entry in read_invoices(invoices) if entry.day}, reverse=True)


def _tidy(number):
    """去掉浮點數誤差，整數就用整數"""
    number = round(number, 2)
    return int(number) if number == int(number) else number


def split_by_category(entry):
    """{分類: 金額}，加總等於單據總金額；規則見檔案開頭。金額讀不到時回傳空的。"""
    if entry.amount is None:
        return {}
    items = read_items(entry.invoice)
    if not items:
        # 沒有品項：整張算在選的分類，退款（負數）也是在原本的分類扣掉，和匯出的 CSV 一致
        return {whole_category(entry.invoice): _tidy(entry.amount)} if _tidy(entry.amount) else {}
    split = defaultdict(float)
    for item in items:
        if item.subtotal:
            split[item.label if item.subtotal > 0 else DISCOUNT] += item.subtotal
    difference = round(entry.amount - sum(split.values()), 2)
    if split and abs(difference) < 1:
        split[max(split, key=split.get)] += difference
    elif difference:
        # 有品項的單據沒有整張的分類，whole_category 會是「未分類」
        split[whole_category(entry.invoice) if difference > 0 else DISCOUNT] += difference
    return {label: _tidy(amount) for label, amount in split.items() if _tidy(amount)}


def _total(entries):
    return _tidy(sum(entry.amount for entry in entries))


def _category_totals(entries):
    totals = defaultdict(float)
    for entry in entries:
        for label, amount in split_by_category(entry).items():
            totals[label] += amount
    return {label: _tidy(amount) for label, amount in totals.items()}


# ==================== 花費總覽 ====================
@dataclass(frozen=True)
class Comparison:
    """和前一個月比較。until 有值時，兩邊都只算到該日（這個月還沒過完）"""
    month: str
    until: int | None
    total: float
    difference: float
    top_category: str | None      # 變化最多的分類；未分類與折扣看不出買了什麼，不列入
    top_difference: float


@dataclass
class ItemSummary:
    name: str
    invoices: set = field(default_factory=set)
    quantity: float = 0
    amount: float = 0
    incomplete: bool = False      # 有幾次沒讀到數量或單價，合計會偏低

    @property
    def times(self):
        return len(self.invoices)


@dataclass(frozen=True)
class MonthReport:
    month: str
    current_month: str
    previous_month: str | None    # 沒有更早的資料時是 None
    next_month: str | None
    months: list                  # 可以選的月份，新到舊
    latest_month: str | None      # 最近一個有資料的月份
    count: int                    # 有算進金額的張數
    total: float
    comparison: Comparison | None
    categories: list              # [(分類, 金額)]，金額大到小；折扣固定在最後
    trend: list                   # [(月份, 金額)]，舊到新
    items: list                   # [ItemSummary]，次數多到少
    itemless_count: int           # 沒有品項明細、無法列入常買品項的張數
    payers: list                  # [(付錢的人的 user_id, 金額)]，金額大到小
    payments: list                # [(付款方式, 金額)]，金額大到小；沒有記的是 UNKNOWN
    kinds: list                   # [(單據種類的 key, 金額, 張數)]，金額大到小
    undated_count: int            # 全部單據中日期讀不到的張數
    unpriced_count: int           # 這個月金額讀不到的張數
    fixed: "FixedCosts | None" = None   # 固定支出；沒有單據選繳費週期時是 None

    @property
    def is_current(self):
        return self.month == self.current_month


def month_report(invoices, month=None, now=None):
    """整理某個月的花費；month 沒有填或看不懂時用這個月"""
    now = now or today()
    current = f"{now:%Y-%m}"
    month = parse_month(month) or current
    entries = read_invoices(invoices)

    by_month = defaultdict(list)
    for entry in entries:
        if entry.readable:
            by_month[entry.month].append(entry)
    chosen = by_month.get(month, [])
    months = sorted({entry.month for entry in entries if entry.day} | {current, month}, reverse=True)

    return MonthReport(
        month=month,
        current_month=current,
        previous_month=shift_month(month, -1) if month > months[-1] else None,
        next_month=shift_month(month, 1) if month < months[0] else None,
        months=months,
        latest_month=max(by_month, default=None),
        count=len(chosen),
        total=_total(chosen),
        comparison=_compare(chosen, by_month, month, now.day if month == current else None),
        categories=_ranked(_category_totals(chosen)),
        trend=_trend(by_month, month, current),
        items=_top_items(chosen),
        itemless_count=sum(not read_items(entry.invoice) for entry in chosen),
        payers=_by(chosen, lambda invoice: invoice.payer_id),
        payments=_by(chosen, lambda invoice: invoice.payment_method or UNKNOWN),
        kinds=_by_kind(chosen),
        undated_count=sum(entry.day is None for entry in entries),
        unpriced_count=sum(entry.month == month and entry.amount is None for entry in entries),
        fixed=fixed_costs(entries, f"{shift_month(month, 1 - FIXED_LOOKBACK_MONTHS)}-01",
                          f"{month}-{monthrange(int(month[:4]), int(month[5:]))[1]:02d}"),
    )


def _compare(chosen, by_month, month, until):
    previous_month = shift_month(month, -1)
    previous = by_month.get(previous_month, [])
    if until:
        # 已經有日期更晚的單據時，比較範圍要跟著延長，否則兩邊的天數不同
        until = max([until, *(int(entry.day[8:]) for entry in chosen)])
        previous = [entry for entry in previous if int(entry.day[8:]) <= until]
        until = min(until, monthrange(int(previous_month[:4]), int(previous_month[5:]))[1])      # 上個月可能比較短
    if not chosen or not previous:
        return None
    before, after = _category_totals(previous), _category_totals(chosen)
    changes = {label: _tidy(after.get(label, 0) - before.get(label, 0))
               for label in CATEGORY_LABELS.values()}
    top = max(changes, key=lambda label: abs(changes[label]))
    total = _total(previous)
    return Comparison(previous_month, until, total, _tidy(_total(chosen) - total),
                      top if changes[top] else None, changes[top])


def _ranked(totals):
    return sorted(((label, amount) for label, amount in totals.items() if amount),
                  key=lambda pair: (pair[0] == DISCOUNT, -pair[1]))


def _trend(by_month, month, current):
    """最近 6 個月；選的月份不在裡面時，改成到那個月為止的 6 個月"""
    end = current if shift_month(current, 1 - TREND_MONTHS) <= month <= current else month
    months = [shift_month(end, offset) for offset in range(1 - TREND_MONTHS, 1)]
    return [(name, _total(by_month.get(name, []))) for name in months]


def _top_items(entries):
    """常買的東西：出現在幾張單據就算買幾次。只合併完全相同的品名，不猜測是不是同一種商品。"""
    items = {}
    for entry in entries:
        for item in read_items(entry.invoice):
            if item.category is None:      # 折價券不是買來的東西
                continue
            bought = items.setdefault(item.name, ItemSummary(item.name))
            bought.invoices.add(entry.invoice.id)
            bought.quantity = _tidy(bought.quantity + (item.quantity or 0))
            bought.amount = _tidy(bought.amount + (item.subtotal or 0))
            bought.incomplete |= item.subtotal is None
    return sorted(items.values(), key=lambda item: (-item.times, -item.amount, item.name))[:TOP_ITEMS]


def _by(entries, key):
    totals = defaultdict(float)
    for entry in entries:
        totals[key(entry.invoice)] += entry.amount
    return sorted(((name, _tidy(amount)) for name, amount in totals.items()),
                  key=lambda pair: -pair[1])


def _by_kind(entries):
    groups = defaultdict(list)
    for entry in entries:
        groups[entry.invoice.document_kind].append(entry)
    return sorted(((kind, _total(group), len(group)) for kind, group in groups.items()),
                  key=lambda row: -row[1])


# ==================== 固定支出 ====================
FIXED_LOOKBACK_MONTHS = 12      # 月份頁看到那個月為止的 12 個月；太久沒繳的帳單大概已經停了
UNNAMED_BILL = "沒有名稱的帳單"


@dataclass(frozen=True)
class FixedBill:
    """一筆固定帳單：同一個分類小項（沒有就用店名）、同一個繳費週期的單據"""
    name: str
    cycle: str                    # services/payment.py 的 BILLING_CYCLES 的 key
    latest_day: str               # 最近一次繳的日期
    amount: float                 # 最近一期的金額：最近一次往前一個週期內的合計（例如兩個電號同一期）
    count: int                    # 最近一期有幾張單據
    monthly: float                # 平均每月：amount ÷ 一期的月數

    @property
    def cycle_label(self):
        return cycle_label(self.cycle)

    @property
    def months(self):
        return cycle_months(self.cycle)


@dataclass(frozen=True)
class FixedCosts:
    bills: list                   # [FixedBill]，平均每月多到少
    monthly_total: float          # 全部帳單平均每月合計
    start: str                    # 看的範圍 'YYYY-MM-DD'
    end: str


def bill_name(invoice):
    """固定帳單的名稱：分類小項優先（店名常帶著期別日期，每期都不同），沒有就用店名"""
    return (invoice.sub_category or "").strip() or (invoice.shop_name or "").strip() or UNNAMED_BILL


def fixed_costs(entries, start, end):
    """
    start 到 end 之間、有選繳費週期的單據，整理成固定支出；沒有時回傳 None。
    只是把帳單平均到每月，實際花費仍然算在繳費的那個月。
    """
    groups = defaultdict(list)
    for entry in entries:
        cycle = entry.invoice.billing_cycle
        if entry.readable and cycle_months(cycle) and start <= entry.day <= end:
            groups[(bill_name(entry.invoice), cycle)].append(entry)
    bills = []
    for (name, cycle), group in groups.items():
        latest = max(entry.day for entry in group)
        since = shift_month(latest[:7], 1 - cycle_months(cycle))
        period = [entry for entry in group if entry.month >= since]
        amount = _total(period)
        bills.append(FixedBill(name, cycle, latest, amount, len(period), _tidy(amount / cycle_months(cycle))))
    if not bills:
        return None
    bills.sort(key=lambda bill: (-bill.monthly, bill.name, cycle_months(bill.cycle)))
    return FixedCosts(bills, _tidy(sum(bill.monthly for bill in bills)), start, end)


# ==================== 每年花費 ====================
TOP_SUB_CATEGORIES = 10
WHOLE_FAMILY = "全家"      # 「給誰用」沒有填的，算在全家


def parse_year(text):
    """'2026' 或民國 '115' 轉成 2026，看不懂時回傳 None"""
    text = (text or "").strip()
    if not text.isdigit():
        return None
    year = int(text) + (1911 if len(text) <= 3 else 0)
    return year if 1900 <= year <= 2200 else None


@dataclass(frozen=True)
class YearComparison:
    """和去年同一段時間比較：1 月 1 日到 until（'MM-DD'）"""
    year: int
    last_month: int
    until: str
    total: float
    difference: float
    top_category: str | None      # 變化最多的分類；未分類與折扣看不出買了什麼，不列入
    top_difference: float


@dataclass(frozen=True)
class YearReport:
    year: int
    current_year: int
    previous_year: int | None     # 沒有更早的資料時是 None
    next_year: int | None
    years: list                   # 有資料的年份（加上選的這一年），新到舊
    latest_year: int | None       # 最近一個有資料的年份
    count: int
    total: float
    months: list                  # 12 個月 [(YYYY-MM, 金額, 張數, 'data'|'empty'|'future')]
    last_month: int | None        # 最後一個有資料的月份（1–12）
    categories: list              # [(分類, 金額)]，金額大到小；折扣固定在最後
    for_whom: list                # [(給誰用, 金額, 張數)]，沒有填的算在「全家」
    sub_categories: list          # 前 10 名 [(分類小項, 金額, 張數)]
    no_sub_category_count: int    # 沒有填分類小項的張數
    refund_count: int
    refund_total: float
    comparison: YearComparison | None
    items: list                   # [ItemSummary]
    payers: list
    payments: list
    kinds: list
    undated_count: int            # 全部單據中日期讀不到的張數
    unpriced_count: int           # 這一年金額讀不到的張數
    fixed: "FixedCosts | None" = None   # 固定支出；這一年沒有單據選繳費週期時是 None

    @property
    def is_current(self):
        return self.year == self.current_year

    @property
    def months_so_far(self):
        """平均用的月數：今年算到這個月，過去的年份算到最後一個有資料的月份"""
        if self.is_current:
            return max([self.last_month or 0, *(int(month[5:]) for month, *_, state in self.months if state != "future")])
        return self.last_month or 0

    @property
    def is_complete(self):
        """這一年已經過完，而且 12 月有資料"""
        return self.year < self.current_year and self.last_month == 12

    @property
    def average(self):
        return round(self.total / self.months_so_far) if self.count and self.months_so_far else 0

    @property
    def month_to_show(self):
        """從年切回月時要看的月份：這一年最後一個有資料的月份"""
        if self.last_month:
            return f"{self.year:04d}-{self.last_month:02d}"
        return f"{self.year:04d}-{max(int(m[5:]) for m, *_, s in self.months if s != 'future'):02d}" if self.is_current else f"{self.year:04d}-12"

    @property
    def start(self):
        return f"{self.year:04d}-01-01"

    @property
    def end(self):
        return f"{self.year:04d}-12-31"


def _grouped(entries, key):
    """[(名稱, 金額, 張數)]，金額大到小"""
    groups = defaultdict(list)
    for entry in entries:
        groups[key(entry.invoice)].append(entry)
    return sorted(((name, _total(group), len(group)) for name, group in groups.items()),
                  key=lambda row: (-row[1], str(row[0])))


def year_report(invoices, year=None, now=None):
    """整理某一年的花費；year 沒有填或看不懂時用今年"""
    now = now or today()
    current = now.year
    year = parse_year(str(year) if year is not None else None) or current
    entries = read_invoices(invoices)

    by_year = defaultdict(list)
    for entry in entries:
        if entry.readable:
            by_year[int(entry.day[:4])].append(entry)
    chosen = by_year.get(year, [])
    data_years = {int(entry.day[:4]) for entry in entries if entry.day}
    years = sorted(data_years | {year}, reverse=True)

    by_month = defaultdict(list)
    for entry in chosen:
        by_month[int(entry.day[5:7])].append(entry)
    months = []
    for number in range(1, 13):
        group = by_month.get(number, [])
        future = year > current or (year == current and number > now.month)
        state = "data" if group else ("future" if future else "empty")
        months.append((f"{year:04d}-{number:02d}", _total(group), len(group), state))
    last_month = max(by_month, default=None)

    refunds = [entry for entry in chosen if entry.amount < 0]
    sub_categories = _grouped([entry for entry in chosen if (entry.invoice.sub_category or "").strip()],
                              lambda invoice: invoice.sub_category.strip())
    return YearReport(
        year=year,
        current_year=current,
        previous_year=year - 1 if data_years and year > min(data_years) else None,
        next_year=year + 1 if data_years and year < max(data_years) else None,
        years=years,
        latest_year=max(by_year, default=None),
        count=len(chosen),
        total=_total(chosen),
        months=months,
        last_month=last_month,
        categories=_ranked(_category_totals(chosen)),
        for_whom=_grouped(chosen, lambda invoice: (invoice.for_whom or "").strip() or WHOLE_FAMILY),
        sub_categories=sub_categories[:TOP_SUB_CATEGORIES],
        no_sub_category_count=len(chosen) - sum(count for *_, count in sub_categories),
        refund_count=len(refunds),
        refund_total=_total(refunds),
        comparison=_compare_year(chosen, by_year.get(year - 1, []), year, now),
        items=_top_items(chosen),
        payers=_by(chosen, lambda invoice: invoice.payer_id),
        payments=_by(chosen, lambda invoice: invoice.payment_method or UNKNOWN),
        kinds=_by_kind(chosen),
        undated_count=sum(entry.day is None for entry in entries),
        unpriced_count=sum(entry.day is not None and entry.day[:4] == f"{year:04d}" and entry.amount is None
                           for entry in entries),
        fixed=fixed_costs(entries, f"{year:04d}-01-01", f"{year:04d}-12-31"),
    )


def _compare_year(chosen, last_year, year, now):
    """
    只比同一段時間：1 月 1 日到今年最後一筆資料那個月的月底（今年還沒過完時，到今天或最後一筆的日期）。
    去年這段時間每個月都要有資料才比，否則一張零星的單據會比出誤導的差額。
    """
    if not chosen or not last_year:
        return None
    last_day = max(entry.day for entry in chosen)
    until = max(f"{now:%m-%d}", last_day[5:]) if year == now.year else f"{last_day[5:7]}-31"
    last_month = int(until[:2])
    if not set(range(1, last_month + 1)) <= {int(entry.day[5:7]) for entry in last_year}:
        return None
    before = [entry for entry in last_year if entry.day[5:] <= until]
    before_totals, after_totals = _category_totals(before), _category_totals(chosen)
    changes = {label: _tidy(after_totals.get(label, 0) - before_totals.get(label, 0))
               for label in CATEGORY_LABELS.values()}
    top = max(changes, key=lambda label: abs(changes[label]))
    total = _total(before)
    return YearComparison(year - 1, last_month, until, total, _tidy(_total(chosen) - total),
                          top if changes[top] else None, changes[top])


# ==================== 查詢 ====================
@dataclass(frozen=True)
class InvoiceFilter:
    start: str | None = None
    end: str | None = None
    kind: str | None = None
    category: str | None = None
    member: int | None = None     # 記錄人
    number: str = ""              # 號碼、店名或品項的一部分
    unreadable: bool = False      # 只看日期或金額讀不到的
    payer: int | None = None      # 付錢的人
    payment: str = ""             # 付款方式，UNKNOWN 是沒有記的

    @classmethod
    def from_args(cls, args):
        """從網址參數建立；選了月份就以月份為準，看不懂的條件當作沒有填"""
        start, end = to_iso_date(args.get("start")), to_iso_date(args.get("end"))
        month = parse_month(args.get("month"))
        if month:
            start, end = f"{month}-01", f"{month}-{monthrange(int(month[:4]), int(month[5:7]))[1]}"
        if start and end and start > end:
            start, end = end, start
        kind, category = args.get("kind"), args.get("category")
        return cls(start, end, kind if kind in DOCUMENT_KINDS else None,
                   category if category in CATEGORIES else None,
                   args.get("member", type=int), args.get("number", "").strip(),
                   bool(args.get("unreadable")), args.get("payer", type=int),
                   args.get("payment", "").strip())

    @property
    def whole_month(self):
        """日期剛好是一整個月時回傳 'YYYY-MM'，讓月份選單顯示選了哪個月"""
        if not (self.start and self.end) or self.start[:7] != self.end[:7] or not self.start.endswith("-01"):
            return None
        year, month = int(self.start[:4]), int(self.start[5:7])
        return self.start[:7] if self.end == f"{self.start[:7]}-{monthrange(year, month)[1]}" else None

    @property
    def extra_count(self):
        """「更多條件」裡選了幾個（月份和搜尋字以外的條件）"""
        dates = 0 if self.whole_month else bool(self.start) + bool(self.end)
        return dates + sum(map(bool, (self.kind, self.category, self.member, self.unreadable, self.payer, self.payment)))

    def to_args(self):
        """換頁連結用的參數，沒有填的不放"""
        values = {**self.__dict__, "unreadable": 1 if self.unreadable else None}
        return {key: value for key, value in values.items() if value}


@dataclass(frozen=True)
class InvoicePage:
    rows: list                    # [(Entry, 所選分類的金額)]
    page: int
    pages: int
    count: int
    total: float
    category_total: float         # 有選分類時，該分類的合計
    unpriced_count: int           # 結果中金額讀不到、沒有算進合計的張數
    left_out_count: int           # 日期或金額讀不到，無法判斷是否符合條件的張數


def _text_matches(wanted, invoice):
    """號碼、店名或品項，可以只打一部分；剛好打 NA 時只找沒有號碼的單據，不找 NA12345678 這種號碼"""
    wanted, number = search_key(wanted), search_key(invoice.invoice_num)
    if not wanted:
        return True
    if wanted == NO_NUMBER:
        return number == NO_NUMBER
    names = [invoice.shop_name, invoice.for_whom, invoice.sub_category, cycle_label(invoice.billing_cycle),
             *tags_of(invoice), *(item.name for item in read_items(invoice))]
    return (number != NO_NUMBER and wanted in number) or any(wanted in search_key(name) for name in names)


def filter_invoices(invoices, criteria):
    """
    依條件篩選，日期新到舊；日期讀不到的排在最後。
    回傳 ([(Entry, 所選分類的金額)], 讀不到而無法判斷的張數)
    """
    found, left_out = [], 0
    for entry in read_invoices(invoices):
        invoice = entry.invoice
        if ((criteria.member and invoice.user_id != criteria.member)
                or (criteria.payer and invoice.payer_id != criteria.payer)
                or (criteria.payment and (invoice.payment_method or UNKNOWN) != criteria.payment)
                or (criteria.kind and invoice.document_kind != criteria.kind)
                or not _text_matches(criteria.number, invoice)
                or (criteria.unreadable and entry.readable)):
            continue
        if entry.day and ((criteria.start and entry.day < criteria.start)
                          or (criteria.end and entry.day > criteria.end)):
            continue
        if ((entry.day is None and (criteria.start or criteria.end))
                or (entry.amount is None and criteria.category)):
            left_out += 1
            continue
        amount = split_by_category(entry).get(criteria.category) if criteria.category else None
        if criteria.category and amount is None:
            continue
        found.append((entry, amount))

    found.sort(key=lambda row: (row[0].day or "", row[0].invoice.id), reverse=True)
    return found, left_out


def search_invoices(invoices, criteria, page=1):
    """網頁列表的其中一頁"""
    found, left_out = filter_invoices(invoices, criteria)
    pages = max(1, -(-len(found) // PAGE_SIZE))
    page = min(max(page, 1), pages)
    priced = [entry for entry, _ in found if entry.amount is not None]
    return InvoicePage(
        rows=found[(page - 1) * PAGE_SIZE:page * PAGE_SIZE],
        page=page, pages=pages, count=len(found), total=_total(priced),
        category_total=_tidy(sum(amount or 0 for _, amount in found)),
        unpriced_count=len(found) - len(priced), left_out_count=left_out,
    )
