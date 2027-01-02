"""車輛、水電瓦斯：從主帳單據衍生（不用先建立）、讀交易內容、明細表單、試算表補車上電腦油耗、套票、車貸、去年同期。
資料都是編的（店名、代號、金額）。執行方式：python -m pytest tests"""
import io
import json
import re
from datetime import datetime
from html import unescape

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database  # noqa: F401
from test_ledger import edit_invoice, form_content
from test_stats import add
from core.database import db
from database.data_migrations import trackers_from_records
from database.models.family.family_member import FamilyRole
from database.models.tracker import (Tracker, TrackerEntry, VehicleLoanInstallment, VehiclePass,
                                     VehiclePassUse)
from database.models.user import User
from database.services.CRUD.services import invoice_service
from services import fuel_import, tracker_views, trackers
from services.record_form import RecordError

FAMILY = "陳家"
FUEL_TEXT = "測試加油站:95無鉛汽油{km}KM/{liters}L/${price}/車A"


@pytest.fixture(autouse=True)
def clean_trackers():
    def wipe():
        with app.app_context():
            for model in (VehiclePassUse, VehiclePass, VehicleLoanInstallment, TrackerEntry, Tracker):
                db.session.query(model).delete()
            db.session.commit()
    wipe()
    yield
    wipe()


@pytest.fixture
def dad():
    return add_user("dad", FAMILY, FamilyRole.PARENT)


def family_id(name="dad"):
    with app.app_context():
        return User.query.filter_by(username=name).one().family_memberships[0].family_id


def fuel(owner, day, total, km=300, liters=30, price=None, text=None, sub="油錢"):
    price = price if price is not None else round(total / liters, 1)
    shop = text if text is not None else FUEL_TEXT.format(km=km, liters=liters, price=price)
    return add(owner, day, str(total), number="NA", document_kind="receipt", category="TRANSPORT",
               sub_category=sub, shop_name=shop, family_id=family_id(owner))


def maint(owner, day, total, text):
    return add(owner, day, str(total), number="NA", document_kind="receipt", category="TRANSPORT",
               sub_category="維修保養", shop_name=text, family_id=family_id(owner))


def bill(owner, day, total, text, sub="水電"):
    return add(owner, day, str(total), number="NA", document_kind="receipt", category="HOUSING",
               sub_category=sub, shop_name=text, family_id=family_id(owner))


def sync(owner="dad"):
    with app.app_context():
        count = trackers.sync_family(family_id(owner))
        db.session.commit()
        return count


def vehicles(owner="dad"):
    with app.app_context():
        return [(item.id, item.name) for item in trackers.family_trackers(family_id(owner), trackers.VEHICLE)]


def places(owner="dad"):
    with app.app_context():
        return [(item.id, item.name) for item in trackers.family_trackers(family_id(owner), trackers.PLACE)]


def vehicle_summary(owner="dad", year=2026, membership_of=None):
    with app.app_context():
        fid = family_id(owner)
        sync(owner)
        [vehicle] = trackers.family_trackers(fid, trackers.VEHICLE)
        rows = tracker_views.grouped(fid, invoice_service.get_family_invoices(fid), trackers.VEHICLE)[vehicle.id]
        membership = None
        if membership_of:
            user = User.query.filter_by(username=membership_of).one()
            membership = user.family_memberships[0]
        summary = tracker_views.vehicle_summary(vehicle, rows, membership, year)
        return summary


def place_series(owner="dad", year=2026):
    with app.app_context():
        fid = family_id(owner)
        sync(owner)
        grouped = tracker_views.grouped(fid, invoice_service.get_family_invoices(fid), trackers.PLACE)
        result = {}
        for place in trackers.family_trackers(fid, trackers.PLACE):
            summary = tracker_views.place_summary(place, grouped.get(place.id, []), None, year)
            result[place.name] = {series.kind: series for series in summary.series}
        return result


def stored(record_id):
    with app.app_context():
        entry = TrackerEntry.query.filter_by(invoice_record_id=record_id).one()
        return entry.kind, entry.source, trackers.values_of(entry), entry.tracker_id


def keep(client, total=1050, sub="油錢", category="TRANSPORT", day="2026-03-01", shop="", **more):
    return client.post("/invoice/api/save_invoice", json={
        "單據種類": "receipt", "發票號碼": "", "開立日期": day, "推算總金額": total, "品項": [],
        "整張分類": category, "細項": sub, "店名": shop, **more})


# ==================== 讀交易內容 ====================
def test_parses_fuel_text_and_tolerates_missing_parts():
    text = trackers.parse_fuel_text("某加油站-二號店:95無鉛汽油300.5KM/30.25L/$29.5/車A")
    assert (text.vendor, text.product, text.trip_km, text.liters, text.posted_price, text.alias) == (
        "某加油站-二號店", "95無鉛汽油", 300.5, 30.25, 29.5, "車A")
    full_width = trackers.parse_fuel_text("測試站：92無鉛汽油 250KM／25L")          # 全形冒號、斜線
    assert (full_width.vendor, full_width.trip_km, full_width.liters, full_width.alias) == ("測試站", 250, 25, None)
    only_liters = trackers.parse_fuel_text("測試站:30L/$30")
    assert (only_liters.trip_km, only_liters.liters, only_liters.posted_price, only_liters.alias) == (None, 30, 30, None)
    assert trackers.parse_fuel_text("加油").values() == {} and trackers.parse_fuel_text(None).values() == {}


def test_parses_maintenance_and_bill_text():
    service = trackers.parse_maint_text("某保養廠-30000公里保養")
    assert (service.vendor, service.item, service.odometer, service.pass_total) == ("某保養廠", "30000公里保養", 30000, None)
    assert trackers.parse_maint_text("某洗車場-洗車升級10").pass_total == 10
    assert trackers.parse_maint_text("換雨刷").values() == {"item": "換雨刷"}
    power = trackers.parse_bill_text("某電力公司(表甲)-2026/01/01-2026/02/28", "水電")
    assert (power.company, power.label, power.kind, power.period_start, power.period_end) == (
        "某電力公司", "表甲", "電", "2026-01-01", "2026-02-28")
    water = trackers.parse_bill_text("某自來水-2025/10/02-2025/12/01", "水電")
    assert (water.label, water.kind, water.period_start) == (None, "水", "2025-10-02")
    assert trackers.parse_bill_text("某瓦斯公司(表乙)", "瓦斯").kind == "瓦斯"


def test_only_fuel_maintenance_and_utility_sub_categories_count():
    assert trackers.kind_of("TRANSPORT", "油錢") == "fuel" and trackers.kind_of("TRANSPORT", "維修保養") == "maint"
    assert trackers.kind_of("HOUSING", "水電") == "bill" and trackers.kind_of("HOUSING", "瓦斯") == "bill"
    assert trackers.kind_of("HOUSING", "電視網路") is None              # 第一版用「有電這個字」會誤收
    assert trackers.kind_of("TRANSPORT", "停車費") is None and trackers.kind_of("FOOD", "油錢") is None


def test_calculations():
    assert trackers.actual_km_per_liter(300, 30) == 10 and trackers.actual_km_per_liter(None, 30) is None
    assert trackers.deviation_percent(12, 10) == 20 and trackers.deviation_percent(9, 10) == -10
    assert trackers.deviation_percent(None, 10) is None and trackers.deviation_percent(12, None) is None
    assert trackers.price_mismatch(900, 30, 30) is False                    # 一樣
    assert trackers.price_mismatch(900, 30, 30.2) is False                  # 差 0.7%，不算
    assert trackers.price_mismatch(900, 30, 29) is True                     # 差 3.4%，待確認
    assert trackers.unit_price(1200, 400) == 3 and trackers.unit_price(1200, 0) is None


# ==================== 不用設定就看得到全部 ====================
def test_existing_records_show_up_without_any_setup(dad):
    fuels = [fuel("dad", f"2026-0{month}-05", 900 + month) for month in range(1, 10)]
    fuel("dad", "2026-09-20", 100, sub="停車費")                              # 不是油錢
    maint("dad", "2026-02-01", 5000, "某保養廠-30000公里保養")
    bill("dad", "2026-03-01", 1200, "某電力公司(表甲)-2026/01/01-2026/02/28")
    bill("dad", "2026-03-02", 700, "某有線電視-2026/01/01-2026/03/31", sub="電視網路")   # 不算
    page = dad.get("/vehicles")
    assert page.status_code == 302                                         # 只有一台車，直接進去
    assert vehicles() == [(vehicles()[0][0], "我的車")]
    text = dad.get(page.headers["Location"]).get_data(as_text=True)
    assert text.count('class="fill-facts"') == len(fuels) == 9                # 沒有「只列 10 筆」，全部都在
    assert "某有線電視" not in text
    service = dad.get(page.headers["Location"] + "?tab=service").get_data(as_text=True)
    assert "30000公里保養" in service and "某有線電視" not in service
    assert "記到" not in text and "建立追蹤項目" not in text
    util = dad.get("/utilities").get_data(as_text=True)
    assert "某有線電視" not in util and "電" in util and "缺度數" in util
    with app.app_context():
        kinds = sorted(entry.kind for entry in TrackerEntry.query)
    assert kinds == ["bill"] + ["fuel"] * 9 + ["maint"]
    assert sync() == 0                                                     # 再整理一次不會重複


def test_fuel_numbers_are_separated_and_computed(dad):
    fuel("dad", "2026-01-05", 900, km=300, liters=30, price=30)
    fuel("dad", "2026-01-20", 900, km=330, liters=30, price=28)             # 金額÷公升＝30，寫 28 → 待確認
    fuel("dad", "2026-02-10", 600, text="測試加油站:95無鉛汽油20L")           # 缺里程
    summary = vehicle_summary()
    newest, second, first = summary.fills
    assert (first.liters, first.trip_km, first.unit_price, first.actual) == (30, 300, 30, 10)
    assert second.price_flag and second.paid_price == 30 and not first.price_flag
    assert newest.trip_km is None and newest.actual is None and newest.unit_price == 30 and "這次里程" in newest.missing
    assert summary.km_per_liter == round(630 / 60, 2) and summary.avg_price == 30
    assert [(row.month, row.count, row.amount, row.km) for row in summary.months] == [
        ("2026-01", 2, 1800, 630), ("2026-02", 1, 600, 0)]
    assert [fill.day for fill in summary.to_check] == ["2026-02-10", "2026-01-20"]


def test_ledger_text_is_never_changed(dad):
    record = fuel("dad", "2026-03-19", 1000, km=400, liters=43.625, price=23.5)   # 打錯的數字照寫
    sync()
    with app.app_context():
        assert invoice_service.get_by_id(record).shop_name == FUEL_TEXT.format(km=400, liters=43.625, price=23.5)
    summary = vehicle_summary()
    assert summary.fills[0].liters == 43.625 and summary.fills[0].price_flag


def test_vehicles_follow_the_code_at_the_end_of_the_text(dad):
    fuel("dad", "2026-01-05", 900, text="站:300KM/30L/$30/車A")
    fuel("dad", "2026-01-06", 900, text="站:200KM/20L/$30/車B")
    maint("dad", "2026-01-07", 500, "某保養廠-換機油")                         # 沒有代號：預設那台
    sync()
    assert [name for _, name in vehicles()] == ["我的車", "我的車2"]
    with app.app_context():
        [first, second] = trackers.family_trackers(family_id(), trackers.VEHICLE)
        assert trackers.settings_of(first)["aliases"] == ["車A"] and trackers.settings_of(second)["aliases"] == ["車B"]
        assert len(first.entries) == 2 and len(second.entries) == 1
    page = dad.get(f"/vehicles/{vehicles()[0][0]}").get_data(as_text=True)
    assert "車A" not in page                                               # 代號只比對，不顯示


def test_tm_deviation_and_average(dad):
    first = fuel("dad", "2026-01-05", 900, km=300, liters=30)
    second = fuel("dad", "2026-01-20", 900, km=270, liters=30)
    sync()
    with app.app_context():
        for record_id, tm in ((first, 12), (second, 9.9)):
            entry = TrackerEntry.query.filter_by(invoice_record_id=record_id).one()
            entry.values = json.dumps({"tm_kml": tm})
        db.session.commit()
    summary = vehicle_summary()
    by_day = {fill.day: fill for fill in summary.fills}
    assert by_day["2026-01-05"].deviation == 20.0 and by_day["2026-01-20"].deviation == 10.0
    assert summary.avg_deviation == 15.0 and summary.tm_average == round((12 + 9.9) / 2, 2)


# ==================== 表單 ====================
def test_form_saves_fuel_details_only_where_the_text_has_nothing(dad):
    shop = FUEL_TEXT.format(km=300, liters=30, price=30)
    reply = keep(dad, total=900, shop=shop, 明細={"kind": "fuel", "tracker_id": None,
                                                 "values": {"liters": 30, "trip_km": "300", "tm_kml": "11.5", "cum_kml": ""}})
    assert reply.get_json()["success"] is True
    [record] = [record_id for record_id in [_latest_id()]]
    kind, source, values, tracker_id = stored(record)
    assert (kind, source, values) == ("fuel", "user", {"tm_kml": 11.5})       # 公升、里程交易內容就有
    assert vehicles() == [(tracker_id, "我的車")]
    page = dad.get(f"/user/invoices/{record}/edit")
    content = form_content(page)
    assert content["明細"]["values"] == {"liters": 30, "trip_km": 300, "posted_price": 30, "tm_kml": 11.5}
    assert content["明細"]["from_text"] == ["liters", "posted_price", "trip_km"]
    assert 'id="formDetails"' in page.text and "data-detail-area" in page.text
    detail = dad.get(f"/invoice/{record}").get_data(as_text=True)
    assert "實際油耗" in detail and "10 km/L" in detail and "+15%" in detail and "看這台車" in detail


def test_form_validates_details_on_the_server(dad):
    for values in ({"liters": "abc"}, {"liters": -3}, {"liters": 0}, {"trip_km": 99999}, {"tm_kml": True}):
        reply = keep(dad, 明細={"kind": "fuel", "values": values})
        assert reply.status_code == 400, values
    assert keep(dad, 明細={"kind": "evil", "values": {}}).status_code == 400
    assert keep(dad, 明細={"kind": "fuel", "tracker_id": 999999, "values": {}}).status_code == 400
    with app.app_context():
        assert TrackerEntry.query.count() == 0
    assert trackers.parse_values("fuel", {"liters": "35.123456", "evil": "<script>"}) == {"liters": 35.123}
    with pytest.raises(RecordError):
        trackers.parse_values("fuel", ["liters"])


def test_details_for_another_category_are_ignored(dad):
    reply = keep(dad, sub="停車費", 明細={"kind": "fuel", "values": {"liters": 30}})
    assert reply.get_json()["success"] is True
    with app.app_context():
        assert TrackerEntry.query.count() == 0


def test_form_saves_utility_details_and_period(dad):
    shop = "某電力公司(表甲)-2026/01/01-2026/02/28"
    reply = keep(dad, total=1500, sub="水電", category="HOUSING", shop=shop, 明細={"kind": "bill", "values": {
        "kind": "", "period_start": "2026-01-01", "period_end": "2026-02-28", "usage": "400", "shared_usage": 100,
        "last_year_usage": 500}})
    assert reply.get_json()["success"] is True
    kind, source, values, tracker_id = stored(_latest_id())
    assert (kind, values) == ("bill", {"usage": 400, "shared_usage": 100, "last_year_usage": 500})
    assert places() == [(tracker_id, "表甲")]
    series = place_series()["表甲"]["電"]
    [row] = series.rows
    assert row.bill.unit_price == 3 and row.source == "帳單上的去年同期" and row.change == -20
    bad = keep(dad, sub="水電", category="HOUSING", 明細={"kind": "bill", "values": {
        "period_start": "2026-03-01", "period_end": "2026-01-01"}})
    assert bad.status_code == 400


def test_editing_keeps_sheet_values_and_follows_the_record(dad):
    record = fuel("dad", "2026-03-01", 900)
    sync()
    with app.app_context():
        entry = TrackerEntry.query.filter_by(invoice_record_id=record).one()
        entry.values, entry.source = json.dumps({"tm_kml": 12}), "sheet"
        db.session.commit()
    assert edit_invoice(dad, record, 開立日期="2026-03-02").status_code == 200   # 沒改明細：數字留著
    kind, source, values, _ = stored(record)
    assert values == {"tm_kml": 12}
    with app.app_context():
        assert TrackerEntry.query.one().entry_date == "2026-03-02"


# ==================== 從試算表補車上電腦油耗 ====================
def fuel_sheet(rows, name="車輛油錢"):
    """仿照試算表：第 3 列欄名，TM、累計是 =100/x 公式（或直接是 km/L），右邊還有每月彙總"""
    from openpyxl import Workbook
    book = Workbook()
    book.active.title = "家庭記帳"
    sheet = book.create_sheet(name)
    sheet.append(["油錢"])
    sheet.append([None] * 12 + ["=AVERAGE(M4:M9)"])
    sheet.append(["日期", "分類小項", "交易內容", "金額", "總行駛(KM)", None, "加油量", None, "每 KM/L",
                  None, "每公升單價", "單價實際", "TM公里/公升", "每公里/公升", "計算誤差", None, None, "月份", "金額"])
    for position, (day, amount, trip, liters, tm, cum) in enumerate(rows):
        sheet.append([datetime.fromisoformat(day), "油錢", "測試加油站", amount, trip, "KM", liters, "L",
                      f"=E{position + 4}/G{position + 4}", "L", 30, None, tm, cum, f"=N{position + 4}-I{position + 4}",
                      None, None, f"{position + 1}月", 99999])
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def upload(client, data):
    return client.post("/vehicles/import", data={"step": "preview", "file": (io.BytesIO(data), "ledger.xlsx")},
                       content_type="multipart/form-data")


def confirm(client, page):
    content = re.search(r'<textarea name="content" hidden>(.*?)</textarea>', page, re.S).group(1)
    return client.post("/vehicles/import", data={"step": "confirm", "content": unescape(content)})


def test_reads_tm_formulas_and_plain_numbers():
    rows, problems = fuel_import.read_fuel_sheet(fuel_sheet([
        ("2026-01-02", 1260, 420, 42, "=100/8", "=100/10"), ("2026-01-20", 900, None, 30, 11.2, None),
        ("2026-02-01", 800, 250, 25, None, None)]))                          # 沒有電腦數字的略過
    assert [(row.row, row.day, row.amount, row.tm, row.cum) for row in rows] == [
        (4, "2026-01-02", 1260, 12.5, 10), (5, "2026-01-20", 900, 11.2, None)]
    assert problems == []
    csv_rows, _ = fuel_import.read_fuel_sheet("日期,金額,TM公里/公升,每公里/公升\n2026/2/1,\"$ 1,000\",11.36,10.1\n")
    assert [(row.day, row.amount, row.tm, row.cum) for row in csv_rows] == [("2026-02-01", 1000, 11.36, 10.1)]


def test_sheet_import_previews_then_confirms_idempotently(dad):
    exact = fuel("dad", "2026-01-02", 1260, km=420, liters=42)
    near = fuel("dad", "2026-01-21", 900, km=300, liters=30)                 # 試算表寫 1/20，差一天
    lonely = fuel("dad", "2026-03-03", 1111)
    typo = fuel("dad", "2026-04-01", 1000, km=400, liters=43.6)              # 試算表寫 41.6
    data = fuel_sheet([("2026-01-02", 1260, 420, 42, "=100/8", "=100/10"), ("2026-01-20", 900, 300, 30, 11, None),
                       ("2026-04-01", 1000, 400, 41.6, "=100/10", None), ("2026-02-14", 777, 250, 25, 9, None)])
    preview = upload(dad, data)
    page = preview.get_data(as_text=True)
    assert preview.status_code == 200 and "會補上 3 次加油" in page and "網站上找不到單據的 1 次" in page
    assert "差 1 天" in page and "公升：試算表 41.6，交易內容 43.6" in page
    with app.app_context():
        assert TrackerEntry.query.count() == 0 and Tracker.query.count() == 0      # 試算不寫入
    done = confirm(dad, page)
    assert done.status_code == 200 and "已補上 3 次加油" in done.get_data(as_text=True)
    assert stored(exact)[1:3] == ("sheet", {"tm_kml": 12.5, "cum_kml": 10})
    assert stored(near)[2] == {"tm_kml": 11} and stored(typo)[2] == {"tm_kml": 10}
    assert stored(lonely)[2] == {}
    with app.app_context():
        assert invoice_service.get_by_id(typo).shop_name.endswith("43.6L/$22.9/車A")   # 主帳文字不改
    again = upload(dad, data).get_data(as_text=True)
    assert "會補上 0 次加油" in again and "數字一樣，會略過：3 次" in again
    confirm(dad, again)
    with app.app_context():
        assert TrackerEntry.query.count() == 4


def test_sheet_import_keeps_what_the_user_typed_and_childs_limits(dad):
    kid = add_user("kid", FAMILY, FamilyRole.CHILD)
    own = fuel("kid", "2026-01-02", 1260)
    dads = fuel("dad", "2026-01-20", 900)
    data = fuel_sheet([("2026-01-02", 1260, 420, 42, 12, None), ("2026-01-20", 900, 300, 30, 11, None)])
    page = upload(kid, data).get_data(as_text=True)
    assert "會補上 1 次加油" in page and "家人記的單據，你不能改，會略過：1 次" in page
    confirm(kid, page)
    assert stored(own)[2] == {"tm_kml": 12} and stored(dads)[2] == {}
    with app.app_context():
        entry = TrackerEntry.query.filter_by(invoice_record_id=own).one()
        entry.values, entry.source = json.dumps({"tm_kml": 13}), "user"
        db.session.commit()
    again = upload(dad, data).get_data(as_text=True)
    assert "保留你的：1 次" in again
    confirm(dad, again)
    assert stored(own)[2] == {"tm_kml": 13} and stored(dads)[2] == {"tm_kml": 11}


def test_matching_prefers_same_day_then_nearest_and_uses_each_record_once():
    class Record:
        def __init__(self, id, day, total):
            self.id, self.invoice_date, self.total_amount, self.shop_name = id, day, str(total), ""
            self.is_deleted, self.category, self.sub_category, self.items_json = False, "TRANSPORT", "油錢", "[]"
    records = [Record(1, "2026-01-03", 500), Record(2, "2026-01-05", 500), Record(3, "2026-01-10", 500)]
    rows = [fuel_import.FuelRow(4, "2026-01-05", "", 500, 100, 10, 10, None),
            fuel_import.FuelRow(5, "2026-01-04", "", 500, 100, 10, 10, None),
            fuel_import.FuelRow(6, "2026-01-04", "", 500, 100, 10, 10, None)]
    result = fuel_import.plan(rows, records, {}, can_edit=lambda record: True)
    assert [(match.row.row, match.record.id) for match in result.matched] == [(4, 2), (5, 1)]
    assert [row.row for row in result.unmatched] == [6] and [record.id for record in result.missing] == [3]


def test_a_workbook_without_the_fuel_tab_is_refused(dad):
    assert upload(dad, fuel_sheet([("2026-01-02", 1260, 420, 42, 12, None)], name="別的分頁")).status_code == 302


# ==================== 保養、套票 ====================
def test_maintenance_per_year_and_wash_pass(dad):
    wash = maint("dad", "2026-01-12", 8000, "某洗車場-洗車13")
    maint("dad", "2026-02-26", 6000, "某保養廠-30000公里保養")
    maint("dad", "2025-08-01", 3000, "某保養廠-20000公里保養")
    summary = vehicle_summary()
    assert [item.item for item in summary.maint] == ["30000公里保養", "洗車13"] and summary.maint_total == 14000
    assert summary.maint[0].odometer == 30000 and [item.pass_total for item in summary.suggested_passes] == [13]
    vehicle_id = vehicles()[0][0]
    assert dad.post(f"/vehicles/{vehicle_id}/passes", data={"name": "洗車", "total": 13, "record_id": wash}).status_code == 302
    with app.app_context():
        pass_id = VehiclePass.query.one().id
        assert VehiclePass.query.one().bought_on == "2026-01-12"
    for _ in range(2):
        dad.post(f"/passes/{pass_id}/use")
    [view] = vehicle_summary().passes
    assert (view.remaining, view.used) == (11, 2) and vehicle_summary().suggested_passes == []
    dad.post(f"/passes/{pass_id}/adjust", data={"remaining": 12, "note": "多扣了一次"})
    [view] = vehicle_summary().passes
    assert view.remaining == 12
    with app.app_context():
        uses = [(use.count, use.is_adjustment, use.note) for use in VehiclePassUse.query.order_by(VehiclePassUse.id)]
    assert uses == [(1, False, None), (1, False, None), (-1, True, "多扣了一次")]
    page = dad.get(f"/vehicles/{vehicle_id}?tab=pass").get_data(as_text=True)
    assert "剩 12/13" in page and "用了一次" in page and "改次數" in page
    with app.app_context():
        assert invoice_service.get_family_invoices(family_id()).__len__() == 3        # 沒有新增 NT$0 的單據


def test_kids_can_use_a_pass_but_not_manage_it(dad):
    kid = add_user("kid", FAMILY, FamilyRole.CHILD)
    grandma = add_user("grandma", FAMILY, FamilyRole.VIEWER)
    maint("dad", "2026-01-12", 8000, "某洗車場-洗車5")
    sync()
    vehicle_id = vehicles()[0][0]
    dad.post(f"/vehicles/{vehicle_id}/passes", data={"name": "洗車", "total": 5})
    with app.app_context():
        pass_id = VehiclePass.query.one().id
    assert kid.post(f"/passes/{pass_id}/use").status_code == 302
    assert kid.post(f"/passes/{pass_id}/adjust", data={"remaining": 5}).status_code == 403
    assert kid.post(f"/vehicles/{vehicle_id}/passes", data={"name": "洗車", "total": 3}).status_code == 403
    assert grandma.post(f"/passes/{pass_id}/use").status_code == 403
    assert vehicle_summary().passes[0].remaining == 4


# ==================== 車貸 ====================
def test_loan_schedule_reminders_and_total_cost(dad):
    fuel("dad", "2026-06-01", 1000, km=400, liters=40)
    maint("dad", "2026-06-02", 2000, "某保養廠-換機油")
    sync()
    vehicle_id = vehicles()[0][0]
    reply = dad.post(f"/vehicles/{vehicle_id}/loan", data={"due_date": "2026-10-31", "amount": 25000, "count": 3})
    assert reply.status_code == 302
    with app.app_context():
        assert [(item.number, item.due_date) for item in VehicleLoanInstallment.query.order_by(VehicleLoanInstallment.id)] == [
            (1, "2026-10-31"), (2, "2026-11-30"), (3, "2026-12-31")]
        ids = [item.id for item in VehicleLoanInstallment.query.order_by(VehicleLoanInstallment.id)]
    dad.post(f"/loan/{ids[0]}/paid", data={"paid_on": "2026-10-30"})
    summary = vehicle_summary(membership_of="dad")
    assert summary.loan.paid_total == 25000 and summary.loan.unpaid_total == 50000
    assert [(item.number, days) for item, days in summary.loan.reminders] == [(2, -31), (3, 0)]   # 今天是 12/31
    assert summary.year_cost.total == 28000 and summary.all_cost.per_km == 70
    overview = dad.get("/user/").get_data(as_text=True)
    assert "車貸：我的車第 2 期" in overview and "已經過了應繳日 31 天" in overview and "今天要繳" in overview
    assert "NT$ 75,000" not in overview                                     # 車貸不算進花費
    with app.app_context():
        assert sum(float(record.total_amount) for record in invoice_service.get_family_invoices(family_id())) == 3000
    dad.post(f"/loan/{ids[0]}/paid", data={"paid": "0"})
    assert vehicle_summary(membership_of="dad").loan.paid_total == 0
    dad.post(f"/loan/{ids[2]}/delete")
    assert len(vehicle_summary(membership_of="dad").loan.installments) == 2


def test_children_and_viewers_do_not_see_the_loan(dad):
    kid = add_user("kid", FAMILY, FamilyRole.CHILD)
    grandma = add_user("grandma", FAMILY, FamilyRole.VIEWER)
    fuel("dad", "2026-06-01", 1000)
    sync()
    vehicle_id = vehicles()[0][0]
    dad.post(f"/vehicles/{vehicle_id}/loan", data={"due_date": "2026-12-31", "amount": 25000, "note": "頭期款"})
    assert "頭期款" in dad.get(f"/vehicles/{vehicle_id}?tab=loan").get_data(as_text=True)
    for client in (kid, grandma):
        page = "".join(client.get(f"/vehicles/{vehicle_id}?tab={tab}").get_data(as_text=True)
                       for tab in ("fuel", "loan", "cost"))
        assert "頭期款" not in page and 'id="loan"' not in page and "車貸（已繳）" not in page
        assert "車貸" not in client.get("/user/").get_data(as_text=True)
        assert client.post(f"/vehicles/{vehicle_id}/loan", data={"due_date": "2026-12-31", "amount": 1}).status_code == 403
    with app.app_context():
        installment = VehicleLoanInstallment.query.one().id
    assert kid.post(f"/loan/{installment}/paid").status_code == 403
    assert vehicle_summary(membership_of="kid").loan is None


# ==================== 水電瓦斯：地點、同期比較 ====================
def test_places_come_from_the_label_and_unlabelled_bills_continue_the_series(dad):
    bill("dad", "2026-01-05", 1000, "某自來水-2025/10/02-2025/12/01")             # 沒有括號
    bill("dad", "2026-02-05", 1100, "某自來水(表甲)-2025/12/02-2026/01/31")
    bill("dad", "2026-02-06", 1500, "某電力公司(表甲)-2026/01/01-2026/02/28")
    bill("dad", "2026-02-07", 800, "某電力公司(12號)-2026/01/01-2026/02/28")      # 像地址：名字改成地點二
    bill("dad", "2026-02-08", 600, "某瓦斯公司(表甲)-2026/01/01-2026/02/28", sub="瓦斯")
    sync()
    assert [name for _, name in places()] == ["表甲", "地點一"]
    series = place_series(year=2026)
    assert sorted(series["表甲"]) == ["水", "瓦斯", "電"] and len(series["表甲"]["水"].bills) == 2
    assert list(series["地點一"]) == ["電"]
    place_id = places()[1][0]
    dad.post(f"/utilities/{place_id}/rename", data={"name": "老家"})
    assert places()[1][1] == "老家"
    assert dad.post(f"/utilities/{place_id}/rename", data={"name": "中山路5號"}).status_code == 302
    assert places()[1][1] == "老家"                                              # 像地址的名字不收


def set_usage(record_id, **values):
    with app.app_context():
        entry = TrackerEntry.query.filter_by(invoice_record_id=record_id).one()
        entry.values, entry.source = json.dumps(values), "user"
        db.session.commit()


def test_year_over_year_by_billing_period(dad):
    last_year = bill("dad", "2025-03-05", 1200, "某電力公司(表甲)-2025/01/03-2025/03/02")
    this_year = bill("dad", "2026-03-05", 1500, "某電力公司(表甲)-2026/01/01-2026/02/28")
    printed = bill("dad", "2026-05-05", 1300, "某電力公司(表甲)-2026/03/01-2026/04/30")
    nothing = bill("dad", "2026-07-05", 1000, "某電力公司(表甲)-2026/05/01-2026/06/30")
    sync()
    set_usage(last_year, usage=400)
    set_usage(this_year, usage=500, shared_usage=100)
    set_usage(printed, usage=300, last_year_usage=250)
    set_usage(nothing, usage=200)
    rows = {row.bill.record.id: row for row in place_series()["表甲"]["電"].rows}
    assert (rows[this_year].last_usage, rows[this_year].source, rows[this_year].change) == (400, "去年的紀錄", 25)
    assert rows[this_year].bill.unit_price == 2.5                               # 1500 ÷ (500＋100)
    assert (rows[printed].last_usage, rows[printed].source, rows[printed].change) == (250, "帳單上的去年同期", 20)
    assert rows[nothing].source is None and rows[nothing].change is None
    place_id = places()[0][0]
    page = dad.get(f"/utilities/{place_id}").get_data(as_text=True)
    assert "沒有去年的資料" in page and "2025/1/3–2025/3/2" in page and "用電比去年同期多 25%" in page
    assert "(500＋100) 度" in page                                               # 有分攤度數：(本期＋分攤)
    assert last_year not in rows                                                # 2025 年的不在 2026 年的表裡


def test_utility_numbers_show_on_the_detail_page(dad):
    record = bill("dad", "2026-03-05", 1500, "某電力公司(表甲)-2026/01/01-2026/02/28")
    sync()
    set_usage(record, usage=500, shared_usage=100)
    page = dad.get(f"/invoice/{record}").get_data(as_text=True)
    assert "帳單度數" in page and "500 度" in page and "2.5 元" in page and "看這個地點的水電瓦斯" in page


# ==================== 權限、家庭 ====================
def test_other_families_cannot_see_or_change_anything(dad):
    fuel("dad", "2026-01-05", 900)
    bill("dad", "2026-01-06", 900, "某電力公司(表甲)-2025/11/01-2025/12/31")
    sync()
    stranger = add_user("stranger", "王家", FamilyRole.PARENT)
    vehicle_id, place_id = vehicles()[0][0], places()[0][0]
    assert stranger.get(f"/vehicles/{vehicle_id}").status_code == 404
    assert stranger.get(f"/utilities/{place_id}").status_code == 404
    assert stranger.post(f"/vehicles/{vehicle_id}/rename", data={"name": "x"}).status_code == 404
    assert stranger.post(f"/vehicles/{vehicle_id}/loan", data={"due_date": "2026-12-31", "amount": 1}).status_code == 404
    assert keep(stranger, 明細={"kind": "fuel", "tracker_id": vehicle_id, "values": {}}).status_code == 400
    assert f'href="/vehicles/{vehicle_id}"' not in stranger.get("/vehicles?list=1").get_data(as_text=True)


def test_kids_see_vehicles_but_only_parents_manage_them(dad):
    kid = add_user("kid", FAMILY, FamilyRole.CHILD)
    fuel("dad", "2026-01-05", 900)
    sync()
    vehicle_id = vehicles()[0][0]
    assert kid.get(f"/vehicles/{vehicle_id}").status_code == 200
    assert kid.post("/vehicles", data={"name": "小孩的車"}).status_code == 403
    assert kid.post(f"/vehicles/{vehicle_id}/rename", data={"name": "x"}).status_code == 403
    assert dad.post("/vehicles", data={"name": "機車"}).status_code == 302
    assert dad.post("/vehicles", data={"name": "ABC-1234"}).status_code == 302          # 像車牌：不收
    assert [name for _, name in vehicles()] == ["我的車", "機車"]
    page = dad.get("/vehicles").get_data(as_text=True)                          # 兩台：列表
    assert "機車" in page and "1 次加油" in page


def test_links_and_old_address(dad):
    assert dad.get("/trackers").status_code == 302
    overview = dad.get("/user/").get_data(as_text=True)
    assert 'href="/vehicles"' in overview and 'href="/utilities"' in overview
    for path in ("/vehicles?list=1", "/utilities", "/vehicles/import"):
        assert dad.get(path).status_code == 200, path
    assert dad.get("/vehicles/99999").status_code == 404
    from pathlib import Path
    css = (Path(__file__).resolve().parents[1] / "static" / "css" / "style.css").read_text(encoding="utf-8")
    new_rules = css[css.index(".detail-area"):css.index(".cost-total")]
    assert "height:" not in new_rules.replace("min-height:", "")                 # 不固定列高（手機上才不會疊在一起）


def test_viewer_cannot_import(dad):
    grandma = add_user("grandma", FAMILY, FamilyRole.VIEWER)
    assert grandma.get("/vehicles/import").status_code == 403
    assert grandma.post("/vehicles/import", data={"content": "x"}).status_code == 403
    assert keep(grandma, 明細={"kind": "fuel", "values": {"liters": 1}}).status_code == 403


# ==================== 搬移第一版的資料 ====================
def test_migration_converts_phase_one_trackers_and_is_rerunnable(dad):
    record = fuel("dad", "2026-01-05", 900)
    meter_record = bill("dad", "2026-01-06", 900, "某電力公司(表甲)-2025/11/01-2025/12/31")
    with app.app_context():
        car = Tracker(family_id=family_id(), owner_user_id=None, template="fuel", name="家裡的車", settings="{}")
        meter = Tracker(family_id=family_id(), owner_user_id=None, template="utility", name="電表一",
                        settings=json.dumps({"kind": "電"}))
        db.session.add_all([car, meter])
        db.session.flush()
        db.session.add(TrackerEntry(tracker_id=car.id, invoice_record_id=record,
                                    values=json.dumps({"trip_km": 310, "liters": 30, "full_tank": True})))
        db.session.add(TrackerEntry(tracker_id=meter.id, invoice_record_id=meter_record, values=json.dumps({"usage": 321})))
        db.session.commit()
        trackers_from_records()
        db.session.commit()
        trackers_from_records()                                              # 再跑一次不會重複
        db.session.commit()
        assert sorted((item.template, item.name) for item in Tracker.query) == [("place", "電表一"), ("vehicle", "家裡的車")]
    kind, source, values, _ = stored(record)
    assert (kind, source, values["trip_km"]) == ("fuel", "user", 310)
    assert stored(meter_record)[2] == {"usage": 321, "kind": "電"}
    summary = vehicle_summary()
    assert summary.fills[0].trip_km == 310                                     # 自己填的優先於交易內容的 300


def _latest_id():
    with app.app_context():
        return db.session.scalar(db.select(db.func.max(TrackerEntry.invoice_record_id)))


# ==================== 真的瀏覽器看過以後的修正（2027-01） ====================
def _pass(client, total=5, name="洗車"):
    vehicle_id = vehicles()[0][0]
    client.post(f"/vehicles/{vehicle_id}/passes", data={"name": name, "total": total})
    with app.app_context():
        return VehiclePass.query.order_by(VehiclePass.id.desc()).first().id


def _remaining(pass_id):
    with app.app_context():
        return trackers.pass_remaining(db.session.get(VehiclePass, pass_id))


def test_is_wash_tells_a_wash_from_buying_a_pass():
    assert trackers.is_wash("某洗車場-洗車", 0) and trackers.is_wash("洗車", 200)
    assert trackers.is_wash("某洗車場-洗車12", 0)                              # 第 12 次用套票，0 元
    assert not trackers.is_wash("某洗車場-洗車13", 8000)                      # 買 13 次的套票
    assert not trackers.is_wash("某洗車場-洗車套票", 0)
    assert not trackers.is_wash("某洗車場-換機油", 500)                        # 廠商名字有洗車不算
    import shutil
    import subprocess
    from pathlib import Path
    if shutil.which("node"):                                                   # 表單的 isWash 和這裡一樣
        js = (Path(__file__).resolve().parents[1] / "static" / "js" / "record-form.js").read_text(encoding="utf-8")
        source = js[js.index("function isWash"):js.index("function fillDatalist")]
        cases = [["某洗車場-洗車", 0], ["洗車", 200], ["某洗車場-洗車12", 0], ["某洗車場-洗車13", 8000],
                 ["某洗車場-洗車套票", 0], ["某洗車場-換機油", 500], ["某洗車場－洗車 ３", 0], ["", 0]]
        script = source + f"console.log(JSON.stringify({json.dumps(cases, ensure_ascii=False)}.map(([t, a]) => isWash(t, a))));"
        output = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        assert json.loads(output) == [trackers.is_wash(text, amount) for text, amount in cases]


def test_saving_a_wash_uses_the_pass_and_editing_or_deleting_gives_it_back(dad):
    maint("dad", "2026-01-12", 5000, "某洗車場-洗車5")
    sync()
    pass_id = _pass(dad)
    with app.app_context():
        membership = User.query.filter_by(username="dad").one().family_memberships[0]
        state = trackers.form_state(membership)
    assert state["套票"] == [{"id": pass_id, "vehicle_id": vehicles()[0][0], "name": "洗車", "remaining": 5,
                             "last_used": None}]
    reply = keep(dad, total=0, sub="維修保養", day="2026-02-03", shop="某洗車場-洗車",
                 明細={"kind": "maint", "tracker_id": None, "values": {}, "use_pass": pass_id})
    assert reply.get_json()["success"] is True
    record = _latest_id()
    assert _remaining(pass_id) == 4
    with app.app_context():
        [use] = VehiclePassUse.query.all()
        assert (use.invoice_record_id, use.from_record, use.used_on, use.count) == (record, True, "2026-02-03", 1)
    page = dad.get(f"/user/invoices/{record}/edit")
    assert form_content(page)["明細"]["use_pass"] == pass_id and "data-pass-choice" in page.text
    assert "上次用 2026-02-03" in dad.get(f"/vehicles/{vehicles()[0][0]}?tab=pass").get_data(as_text=True)
    # 取消勾選 → 還回去；再勾 → 扣回來；改日期 → 使用日跟著改
    content = form_content(page)
    assert edit_invoice(dad, record, 明細={**content["明細"], "use_pass": None}).status_code == 200
    assert _remaining(pass_id) == 5
    assert edit_invoice(dad, record, 開立日期="2026-02-04", 明細={**content["明細"], "use_pass": pass_id}).status_code == 200
    assert _remaining(pass_id) == 4
    with app.app_context():
        assert VehiclePassUse.query.one().used_on == "2026-02-04"
    assert edit_invoice(dad, record).status_code == 200                       # 沒動勾選：照舊
    assert _remaining(pass_id) == 4
    # 刪單據 → 還回去；從垃圾桶復原 → 又算
    dad.post(f"/user/invoices/{record}/delete")
    assert _remaining(pass_id) == 5
    dad.post(f"/user/invoices/{record}/restore")
    assert _remaining(pass_id) == 4
    # 改成不是洗車 → 還回去
    assert edit_invoice(dad, record, 店名="某保養廠-換機油").status_code == 200
    assert _remaining(pass_id) == 5
    with app.app_context():
        assert VehiclePassUse.query.count() == 0


def test_a_used_up_or_foreign_pass_is_refused_and_nothing_is_saved(dad):
    maint("dad", "2026-01-12", 5000, "某洗車場-洗車5")
    sync()
    pass_id = _pass(dad, total=1)
    dad.post(f"/passes/{pass_id}/adjust", data={"remaining": 0})
    with app.app_context():
        before = len(invoice_service.get_family_invoices(family_id()))
    reply = keep(dad, total=0, sub="維修保養", shop="某洗車場-洗車",
                 明細={"kind": "maint", "values": {}, "use_pass": pass_id})
    assert reply.status_code == 400 and "用完" in reply.get_json()["message"]
    with app.app_context():
        assert len(invoice_service.get_family_invoices(family_id())) == before
    other = add_user("lin", "林家", FamilyRole.PARENT)
    assert keep(other, total=0, sub="維修保養", shop="某洗車場-洗車",
                明細={"kind": "maint", "values": {}, "use_pass": pass_id}).status_code == 400
    assert keep(dad, total=0, sub="維修保養", shop="某洗車場-洗車",
                明細={"kind": "maint", "values": {}, "use_pass": "x"}).status_code == 400


def test_deleting_an_installment_asks_first_and_paid_day_can_be_picked(dad):
    fuel("dad", "2026-06-01", 1000)
    sync()
    vehicle_id = vehicles()[0][0]
    dad.post(f"/vehicles/{vehicle_id}/loan", data={"due_date": "2026-10-31", "amount": 25000, "count": 3})
    with app.app_context():
        ids = [item.id for item in VehicleLoanInstallment.query.order_by(VehicleLoanInstallment.id)]
    page = dad.get(f"/vehicles/{vehicle_id}?tab=loan").get_data(as_text=True)
    assert 'data-confirm="確定要刪除第 1 期車貸嗎？' in page
    assert "已繳 0/3 期、剩 NT$ 75,000" in unescape(page) and "下一期：第 1 期" in page
    assert page.count('name="paid_on"') == 3 and 'value="2026-12-31"' in page     # 預設今天，可以改
    dad.post(f"/loan/{ids[0]}/paid", data={"paid_on": "2026-11-02"})
    dad.post(f"/loan/{ids[1]}/paid", data={"paid_on": "2027-02-01"})             # 還沒到的日子不行
    with app.app_context():
        assert [item.paid_on for item in VehicleLoanInstallment.query.order_by(VehicleLoanInstallment.id)] == [
            "2026-11-02", None, None]
    page = unescape(dad.get(f"/vehicles/{vehicle_id}?tab=loan").get_data(as_text=True))
    assert "已繳 1/3 期、剩 NT$ 50,000" in page and "下一期：第 2 期" in page


def test_earlier_years_do_not_warn_about_overdue_installments(dad):
    fuel("dad", "2025-06-01", 1000)
    fuel("dad", "2026-06-01", 1000)
    sync()
    vehicle_id = vehicles()[0][0]
    dad.post(f"/vehicles/{vehicle_id}/loan", data={"due_date": "2025-12-01", "amount": 1000})
    assert vehicle_summary(year=2025, membership_of="dad").loan.reminders == []
    assert len(vehicle_summary(year=2026, membership_of="dad").loan.reminders) == 1
    assert "已經過了" not in dad.get(f"/vehicles/{vehicle_id}?year=2025&tab=loan").get_data(as_text=True)
    assert "已經過了" in dad.get(f"/vehicles/{vehicle_id}?year=2026&tab=loan").get_data(as_text=True)


def test_months_without_km_say_so(dad):
    fuel("dad", "2026-01-05", 900, km=300, liters=30)
    fuel("dad", "2026-02-10", 600, text="測試加油站:95無鉛汽油20L")
    summary = vehicle_summary()
    january, february = summary.months
    assert not january.missing_km and january.km_per_liter == 10
    assert february.missing_km and february.km_per_liter is None
    page = dad.get(f"/vehicles/{vehicles()[0][0]}").get_data(as_text=True)
    assert "缺里程" in page and not re.search(r"[>\s]0 km", page) and "— km/L" not in page


def test_the_form_sets_up_vehicles_and_places_before_any_page_is_opened(dad):
    fuel("dad", "2026-01-05", 900, text="站:300KM/30L/$30/車A")
    fuel("dad", "2026-01-06", 900, text="站:200KM/20L/$30/車B")
    bill("dad", "2026-03-01", 1200, "某電力公司(表甲)-2026/01/01-2026/02/28")
    assert vehicles() == [] and places() == []                                  # 還沒打開車輛、水電瓦斯頁
    page = dad.get("/invoice/upload").get_data(as_text=True)
    state = json.loads(re.search(r'id="formDetails">(.*?)</script>', page, re.S).group(1))
    assert [item["name"] for item in state["車"]] == ["我的車", "我的車2"]
    assert [item["name"] for item in state["地點"]] == ["表甲"]
    dad.get("/invoice/upload")                                                  # 再打開一次不會多建
    assert len(vehicles()) == 2 and len(places()) == 1


def test_the_year_overview_links_to_vehicles_and_utilities(dad):
    fuel("dad", "2026-01-05", 900)
    page = dad.get("/user/?year=2026").get_data(as_text=True)
    assert 'href="/vehicles?year=2026"' in page and 'href="/utilities"' in page
    sync()
    assert dad.get("/vehicles?year=2026").headers["Location"].endswith("year=2026")


def test_deviation_rounds_the_same_way_on_the_form_and_the_vehicle_page(dad):
    assert trackers.round_half_up(0.25) == 0.3 and trackers.round_half_up(-0.25) == -0.3
    assert trackers.round_half_up(8.45) == 8.5 and trackers.round_half_up(0.04) == 0
    # 以前先把實際油耗四捨五入成 9.77 再算，會得到 25.9%；表單算的是 26.0%
    assert trackers.fuel_deviation(12.3, 250, 25.6) == 26.0
    record = fuel("dad", "2026-01-05", 640, km=250, liters=25.6, price=25)
    sync()
    with app.app_context():
        entry = TrackerEntry.query.filter_by(invoice_record_id=record).one()
        entry.values = json.dumps({"tm_kml": 12.3})
        db.session.commit()
    assert vehicle_summary().fills[0].deviation == 26.0
    assert "+26%" in dad.get(f"/vehicles/{vehicles()[0][0]}").get_data(as_text=True)
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "static" / "js" / "record-form.js").read_text(encoding="utf-8")
    assert "roundHalfUp((computer - actual) / actual * 100, 1)" in js
    import shutil
    import subprocess
    if shutil.which("node"):                                                   # JS 的 roundHalfUp 和 Python 的一樣
        source = js[js.index("function roundHalfUp"):js.index("// 洗車（用套票的那一次）")]
        values = [0.25, -0.25, 8.45, 25.95, -3.85, 0.04, 12.349999, 100 / 3, (12.3 - 250 / 25.6) / (250 / 25.6) * 100]
        script = source + f"console.log(JSON.stringify({json.dumps(values)}.map((v) => roundHalfUp(v, 1))));"
        output = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        assert json.loads(output) == [trackers.round_half_up(value, 1) for value in values]


def test_a_fuel_record_marked_as_discounted_is_no_longer_to_check(dad):
    shop = FUEL_TEXT.format(km=300, liters=30, price=31)                       # 金額 ÷ 公升＝30，寫 31
    keep(dad, total=900, shop=shop, 明細={"kind": "fuel", "values": {}})
    record = _latest_id()
    assert vehicle_summary().to_check and vehicle_summary().fills[0].price_flag
    content = form_content(dad.get(f"/user/invoices/{record}/edit"))
    assert edit_invoice(dad, record, 明細={**content["明細"], "values": {"discount": True}}).status_code == 200
    assert stored(record)[2] == {"discount": True}
    summary = vehicle_summary()
    assert summary.to_check == [] and not summary.fills[0].price_flag and summary.fills[0].discount
    page = dad.get(f"/vehicles/{vehicles()[0][0]}").get_data(as_text=True)
    assert "有折扣" in page and "待確認" not in page
    assert form_content(dad.get(f"/user/invoices/{record}/edit"))["明細"]["values"]["discount"] is True
    assert trackers.parse_values("fuel", {"discount": "evil"}) == {}
    assert trackers.parse_values("fuel", {"discount": "true"}) == {"discount": True}


def test_tap_targets_and_buttons_that_do_not_wrap():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static" / "css" / "style.css").read_text(encoding="utf-8")
    assert ".fill-head a { display: inline-flex; align-items: center; min-height: 44px;" in css
    assert ".tap-link { display: inline-flex; align-items: center; min-height: 44px; }" in css
    for name in ("vehicles.html", "utilities.html"):
        assert 'class="btn btn-dark btn-nowrap">新增' in (root / "templates" / "trackers" / name).read_text(encoding="utf-8")


# ==================== 車輛頁的分頁 ====================
SECTIONS = {"fuel": 'id="fuel"', "service": 'id="maint"', "pass": 'id="passes"', "loan": 'id="loan"', "cost": 'id="cost"'}


def _car_with_everything(client):
    fuel("dad", "2026-06-01", 1000, km=400, liters=40)
    maint("dad", "2026-06-02", 2000, "某保養廠-換機油")
    sync()
    vehicle_id = vehicles()[0][0]
    client.post(f"/vehicles/{vehicle_id}/loan", data={"due_date": "2027-01-31", "amount": 25000, "count": 2})
    return vehicle_id


def _tab_links(page):
    nav = re.search(r'<nav class="vehicle-tabs".*?</nav>', page, re.S).group(0)
    return re.findall(r'<a href="([^"]+)"( aria-current="page")?>([^<]+)</a>', unescape(nav))


def test_each_tab_shows_only_its_own_section_and_fuel_is_the_default(dad):
    vehicle_id = _car_with_everything(dad)
    for tab, marker in SECTIONS.items():
        page = dad.get(f"/vehicles/{vehicle_id}?tab={tab}").get_data(as_text=True)
        assert marker in page, tab
        assert [other for other, mark in SECTIONS.items() if mark in page] == [tab]
        assert [label for _, current, label in _tab_links(page) if current] == [dict(tracker_views.VEHICLE_TABS)[tab]]
    for path in (f"/vehicles/{vehicle_id}", f"/vehicles/{vehicle_id}?tab=evil"):
        page = dad.get(path).get_data(as_text=True)
        assert [tab for tab, mark in SECTIONS.items() if mark in page] == ["fuel"]
    # 重點數字（不用切分頁）：今年油錢、實際油耗、下期車貸
    page = unescape(dad.get(f"/vehicles/{vehicle_id}?tab=cost").get_data(as_text=True))
    figures = re.search(r'<dl class="key-figures".*?</dl>', page, re.S).group(0)
    assert "NT$ 1,000" in figures and "10" in figures and "下期車貸" in figures and "2027/1/31" in figures


def test_tab_links_are_real_links_that_keep_the_year(dad):
    vehicle_id = _car_with_everything(dad)
    links = _tab_links(dad.get(f"/vehicles/{vehicle_id}?year=2026&tab=pass").get_data(as_text=True))
    assert [label for _, _, label in links] == ["油耗", "保養", "套票", "車貸", "總成本"]
    assert [href for href, _, _ in links] == [f"/vehicles/{vehicle_id}?year=2026&tab={tab}"
                                              for tab in ("fuel", "service", "pass", "loan", "cost")]
    page = dad.get(f"/vehicles/{vehicle_id}?tab=service").get_data(as_text=True)
    assert 'href="#' not in page.split('<nav class="vehicle-tabs"')[1].split("</nav>")[0]


def test_children_have_no_loan_tab_and_fall_back_to_fuel(dad):
    kid = add_user("kid", FAMILY, FamilyRole.CHILD)
    vehicle_id = _car_with_everything(dad)
    page = kid.get(f"/vehicles/{vehicle_id}?tab=loan").get_data(as_text=True)
    assert [label for _, _, label in _tab_links(page)] == ["油耗", "保養", "套票", "總成本"]
    assert 'id="fuel"' in page and 'id="loan"' not in page and "車貸" not in page
    assert [label for _, current, label in _tab_links(page) if current] == ["油耗"]
    cost = kid.get(f"/vehicles/{vehicle_id}?tab=cost").get_data(as_text=True)
    assert 'id="cost"' in cost and "油錢＋保養" in cost and "車貸" not in cost
    assert "車貸（已繳）" in dad.get(f"/vehicles/{vehicle_id}?tab=cost").get_data(as_text=True)


def test_links_elsewhere_point_to_tabs_not_anchors(dad):
    vehicle_id = _car_with_everything(dad)
    dad.post(f"/vehicles/{vehicle_id}/loan", data={"due_date": "2026-12-31", "amount": 100})
    overview = unescape(dad.get("/user/").get_data(as_text=True))
    assert f'href="/vehicles/{vehicle_id}?tab=loan">看車貸' in overview and "#loan" not in overview
    with app.app_context():
        records = {record.sub_category: record.id for record in invoice_service.get_family_invoices(family_id())}
    assert f'href="/vehicles/{vehicle_id}?tab=fuel"' in dad.get(f"/invoice/{records['油錢']}").get_data(as_text=True)
    assert f'href="/vehicles/{vehicle_id}?tab=service"' in dad.get(f"/invoice/{records['維修保養']}").get_data(as_text=True)
    page = dad.get(f"/vehicles/{vehicle_id}?year=2026&tab=service").get_data(as_text=True)
    year_nav = re.search(r'<nav class="year-nav".*?</nav>', page, re.S)
    if year_nav:                                                              # 換年份時留在同一個分頁
        assert all("tab=service" in href for href in re.findall(r'href="([^"]+)"', year_nav.group(0)))


def test_forms_come_back_to_the_same_tab(dad):
    vehicle_id = _car_with_everything(dad)
    reply = dad.post(f"/vehicles/{vehicle_id}/passes", data={"name": "洗車", "total": 5, "year": 2026})
    assert reply.headers["Location"] == f"/vehicles/{vehicle_id}?year=2026&tab=pass"
    with app.app_context():
        pass_id = VehiclePass.query.one().id
        installment = VehicleLoanInstallment.query.order_by(VehicleLoanInstallment.id).first().id
    for path, data in ((f"/passes/{pass_id}/use", {}), (f"/passes/{pass_id}/adjust", {"remaining": 2})):
        assert dad.post(path, data=data).headers["Location"] == f"/vehicles/{vehicle_id}?tab=pass"
    for path, data in ((f"/vehicles/{vehicle_id}/loan", {"due_date": "", "amount": 1}),
                       (f"/loan/{installment}/paid", {"paid_on": "2026-12-01"}),
                       (f"/loan/{installment}/delete", {})):
        assert dad.post(path, data=data).headers["Location"] == f"/vehicles/{vehicle_id}?tab=loan", path
    reply = dad.post(f"/vehicles/{vehicle_id}/rename", data={"name": "家裡的車", "tab": "cost"})
    assert reply.headers["Location"] == f"/vehicles/{vehicle_id}?tab=cost"
    assert dad.post(f"/vehicles/{vehicle_id}/rename", data={"name": "家裡的車", "tab": "x"}).headers["Location"] == \
        f"/vehicles/{vehicle_id}"
    page = dad.get(f"/vehicles/{vehicle_id}?tab=cost").get_data(as_text=True)
    assert '<input type="hidden" name="tab" value="cost">' in page


def test_the_tab_bar_sticks_under_the_quick_nav_and_fits_a_phone():
    from pathlib import Path
    css = (Path(__file__).resolve().parents[1] / "static" / "css" / "style.css").read_text(encoding="utf-8")
    rule = css[css.index(".vehicle-tabs {"):]
    assert "position: sticky; top: var(--quick-nav-h)" in rule and "--quick-nav-h: 57px" in rule
    assert "--quick-nav-h: 0px" in rule                                          # 電腦版沒有常用功能列
    assert "grid-template-columns: repeat(var(--tab-count, 5), minmax(0, 1fr))" in rule
    assert ".vehicle-tabs a { display: flex; align-items: center; justify-content: center; min-height: 44px;" in rule
    # 常用功能列 = 上下 6px + 44px + 下框 1px
    assert ".quick-nav ul { display: flex; gap: 6px; margin-block: 0; padding-block: 6px;" in css
    assert ".quick-nav a { display: flex; align-items: center; justify-content: center; gap: 6px; min-height: 44px;" in css


# ==================== 第二次真的瀏覽器看過以後的修正（2027-01，66e84bd） ====================
def _form_state(page):
    return json.loads(re.search(r'id="formDetails">(.*?)</script>', page, re.S).group(1))


def _run_js(names, call):
    """把 record-form.js 最上面幾個函式拿出來用 node 跑（沒有 node 時回傳 None）"""
    import shutil
    import subprocess
    from pathlib import Path
    if not shutil.which("node"):
        return None
    js = (Path(__file__).resolve().parents[1] / "static" / "js" / "record-form.js").read_text(encoding="utf-8")
    source = js[js.index("const NUMBER"):js.index("function fillDatalist")]
    output = subprocess.run(["node", "-e", source + f"console.log(JSON.stringify({call}));"],
                            capture_output=True, text=True, check=True).stdout
    return json.loads(output)


RENT_BILL = "某電力公司(租屋處)-2026/01/01-2026/02/28"


def test_a_bill_goes_to_the_place_its_label_names_not_the_first_one(dad):
    bill("dad", "2026-01-05", 1000, "某自來水(表甲)-2025/11/01-2025/12/31")
    bill("dad", "2026-01-06", 900, "某電力公司(租屋處)-2025/11/01-2025/12/31")
    sync()
    (first_id, first), (rent_id, rent) = places()
    assert (first, rent) == ("表甲", "租屋處")
    state = _form_state(dad.get("/invoice/upload").get_data(as_text=True))
    assert [(item["id"], item["labels"]) for item in state["地點"]] == [(first_id, ["表甲"]), (rent_id, ["租屋處"])]
    # 表單：找得到一樣的地點就預選它；找不到 → null（placeFor 只看括號；沒有括號的預選在 defaultPlace）
    picked = _run_js(["placeFor"], "[{t}].map((shop) => placeFor({places}, shop))".format(
        t=", ".join(json.dumps(text, ensure_ascii=False) for text in (
            RENT_BILL, "某電力公司（租屋處）-x", "某電力公司(老家)-2026/01/01-2026/02/28", "某電力公司-2026/01/01", "")),
        places=json.dumps(state["地點"], ensure_ascii=False)))
    if picked is not None:
        assert picked == [rent_id, rent_id, None, None, None]
    page = dad.get("/invoice/upload").get_data(as_text=True)
    assert '<option value="">依店名自動分</option>' in page
    # 伺服器：沒有選（自動分）→ 照括號；括號是新的地點 → 建立，不會算到第一個地點
    assert keep(dad, total=1500, sub="水電", category="HOUSING", day="2026-03-01", shop=RENT_BILL,
                明細={"kind": "bill", "tracker_id": None, "values": {}}).get_json()["success"] is True
    assert stored(_latest_id())[3] == rent_id
    assert keep(dad, total=1400, sub="水電", category="HOUSING", day="2026-03-02",
                shop="某電力公司(老家)-2026/01/01-2026/02/28",
                明細={"kind": "bill", "tracker_id": None, "values": {}}).get_json()["success"] is True
    old_home = stored(_latest_id())[3]
    assert old_home not in (first_id, rent_id) and dict(places())[old_home] == "老家"
    # 自己選的地點照選的存
    assert keep(dad, total=1300, sub="水電", category="HOUSING", day="2026-03-03", shop=RENT_BILL,
                明細={"kind": "bill", "tracker_id": first_id, "values": {}}).get_json()["success"] is True
    record = _latest_id()
    assert stored(record)[3] == first_id
    # 編輯時改了括號、地點選「自動分」→ 跟著括號換，不留在原本的地點
    content = form_content(dad.get(f"/user/invoices/{record}/edit"))
    assert content["明細"]["tracker_id"] == first_id
    assert edit_invoice(dad, record, 店名="某電力公司(老家)-2026/01/01-2026/02/28",
                        明細={**content["明細"], "tracker_id": None}).status_code == 200
    assert stored(record)[3] == old_home


def test_a_place_named_like_the_label_is_found_too(dad):
    bill("dad", "2026-01-05", 1000, "某自來水-2025/11/01-2025/12/31")             # 沒有括號 → 地點一
    sync()
    [(place_id, _)] = places()
    dad.post(f"/utilities/{place_id}/rename", data={"name": "租屋處"})
    assert keep(dad, total=900, sub="水電", category="HOUSING", day="2026-03-01", shop=RENT_BILL,
                明細={"kind": "bill", "tracker_id": None, "values": {}}).get_json()["success"] is True
    assert stored(_latest_id())[3] == place_id and len(places()) == 1


def test_with_two_cars_the_form_picks_the_car_this_person_used_last(dad):
    mom = add_user("mom", FAMILY, FamilyRole.PARENT)
    fuel("dad", "2026-01-05", 900, text="站:300KM/30L/$30/車A")
    fuel("dad", "2026-01-06", 900, text="站:200KM/20L/$30/車B")
    sync()
    (car_a, _), (car_b, _) = vehicles()
    state = _form_state(dad.get("/invoice/upload").get_data(as_text=True))
    assert state["預設車"] == car_a                                                # 還沒選過：第一台
    assert keep(dad, total=500, sub="維修保養", day="2026-02-01", shop="某保養廠-換機油",
                明細={"kind": "maint", "tracker_id": car_b, "values": {}}).get_json()["success"] is True
    page = dad.get("/invoice/upload").get_data(as_text=True)
    assert _form_state(page)["預設車"] == car_b
    assert f'<option value="{car_b}" selected>' in page and "tracker-pick" in page    # 兩台車：選單明顯、預選上次的
    assert _form_state(mom.get("/invoice/upload").get_data(as_text=True))["預設車"] == car_a   # 每個人自己的
    # 沒送車（舊的頁面）：伺服器也用這個人上次選的車
    assert keep(dad, total=600, sub="維修保養", day="2026-02-02", shop="某保養廠-換雨刷",
                明細={"kind": "maint", "tracker_id": None, "values": {}}).get_json()["success"] is True
    assert stored(_latest_id())[3] == car_b
    # 油錢店名最後有代號時，照代號選車
    picked = _run_js(["carFor"], "[carFor({cars}, '站:300KM/30L/$30/車A', 'fuel', {b}), carFor({cars}, '站:300KM/30L', 'fuel', {b}),"
                     " carFor({cars}, '某保養廠-換機油/車A', 'maint', {b})]".format(
                         cars=json.dumps(state["車"], ensure_ascii=False), b=car_b))
    if picked is not None:
        assert picked == [car_a, car_b, car_b]


def test_renaming_keeps_the_year_and_the_tab(dad):
    fuel("dad", "2025-06-01", 900)
    fuel("dad", "2026-06-01", 900)
    bill("dad", "2025-03-01", 1000, "某自來水(表甲)-2025/01/01-2025/02/28")
    bill("dad", "2026-03-01", 1000, "某自來水(表甲)-2026/01/01-2026/02/28")
    sync()
    vehicle_id = vehicles()[0][0]
    page = dad.get(f"/vehicles/{vehicle_id}?year=2025&tab=cost").get_data(as_text=True)
    rename = page[page.index(f'action="/vehicles/{vehicle_id}/rename"'):]
    assert '<input type="hidden" name="year" value="2025">' in rename.split("</form>")[0]
    reply = dad.post(f"/vehicles/{vehicle_id}/rename", data={"name": "家裡的車", "tab": "cost", "year": 2025})
    assert reply.headers["Location"] == f"/vehicles/{vehicle_id}?year=2025&tab=cost"
    place_id = places()[0][0]
    page = dad.get(f"/utilities/{place_id}?year=2025").get_data(as_text=True)
    assert '<input type="hidden" name="year" value="2025">' in page.split(f'action="/utilities/{place_id}/rename"')[1].split("</form>")[0]
    assert dad.post(f"/utilities/{place_id}/rename", data={"name": "老家", "year": 2025}).headers["Location"] == \
        f"/utilities/{place_id}?year=2025"


def test_two_free_pass_washes_on_the_same_day_are_not_called_duplicates(dad):
    maint("dad", "2026-01-12", 5000, "某洗車場-洗車5")
    sync()
    pass_id = _pass(dad)
    wash = {"kind": "maint", "tracker_id": None, "values": {}, "use_pass": pass_id}
    for _ in range(2):
        reply = keep(dad, total=0, sub="維修保養", day="2026-02-03", shop="某洗車場-洗車", 明細=wash)
        assert reply.status_code == 200 and reply.get_json()["success"] is True
    assert _remaining(pass_id) == 3
    # 有付錢的、或沒用套票的，同一天同金額還是會問
    paid = {"total": 300, "sub": "維修保養", "day": "2026-02-04", "shop": "某洗車場-洗車", "明細": {**wash, "use_pass": None}}
    assert keep(dad, **paid).status_code == 200
    reply = keep(dad, **paid)
    assert reply.status_code == 409 and reply.get_json()["needs_confirm"] is True
    assert not trackers.uses_pass_for_free(trackers.UNCHANGED, 0)


def test_the_maintenance_list_says_a_wash_was_paid_by_the_pass(dad):
    maint("dad", "2026-01-12", 5000, "某洗車場-洗車5")
    sync()
    pass_id = _pass(dad, name="洗車10次")
    keep(dad, total=0, sub="維修保養", day="2026-02-03", shop="某洗車場-洗車",
         明細={"kind": "maint", "tracker_id": None, "values": {}, "use_pass": pass_id})
    keep(dad, total=0, sub="維修保養", day="2026-02-05", shop="某洗車場-洗車",
         明細={"kind": "maint", "tracker_id": None, "values": {}, "use_pass": None}, 已確認=True)
    page = unescape(dad.get(f"/vehicles/{vehicles()[0][0]}?year=2026&tab=service").get_data(as_text=True))
    used = re.findall(r'<strong class="pass-paid">用套票<small class="d-block">([^<]+)</small></strong>', page)
    assert used == ["洗車10次"]
    items = page.split('id="maint"')[1].split("</section>")[0]
    assert items.count("NT$ 0") == 1                                          # 沒勾套票的那次還是寫 NT$ 0
    assert "NT$ 5,000" in items


def test_tap_areas_inline_links_and_the_card_link(dad):
    from pathlib import Path
    css = (Path(__file__).resolve().parents[1] / "static" / "css" / "style.css").read_text(encoding="utf-8")
    assert ".inline-tap { display: inline; padding-block: 14px; margin-block: -14px;" in css   # 行高不變、45px 高
    assert ".fill-head { display: flex; flex-wrap: nowrap;" in css and ".fill-head > strong { flex: 0 0 auto; margin-left: auto;" in css
    page = dad.get("/invoice/upload").get_data(as_text=True)
    assert '<a class="tap-link" href="/account/cards" target="_blank">管理信用卡（開新分頁）</a>' in page
    fuel("dad", "2026-06-01", 1000, km=400, liters=40, price=99)              # 單價對不上 → 待確認
    sync()
    vehicle_id = vehicles()[0][0]
    dad.post(f"/vehicles/{vehicle_id}/loan", data={"due_date": "2026-12-31", "amount": 100})
    page = dad.get(f"/vehicles/{vehicle_id}").get_data(as_text=True)
    checks = page.split('class="check-list')[1].split("</ul>")[0]
    assert 'class="inline-tap"' in checks and 'class="tap-link"' not in checks
    assert 'class="inline-tap" href="/vehicles/import"' in page
    assert 'class="inline-tap" href="/vehicles/' in dad.get("/user/").get_data(as_text=True)    # 首頁車貸提醒


def test_fuel_page_explains_in_plain_words_and_cost_without_the_loan(dad):
    shop = FUEL_TEXT.format(km=400, liters=40, price=25)
    keep(dad, total=1000, shop=shop, day="2026-06-01", 明細={"kind": "fuel", "tracker_id": None, "values": {"tm_kml": 11}})
    maint("dad", "2026-06-02", 1000, "某保養廠-換機油")
    sync()
    vehicle_id = vehicles()[0][0]
    page = unescape(dad.get(f"/vehicles/{vehicle_id}?year=2026").get_data(as_text=True))
    assert '<details class="fuel-explain">' in page and "車上電腦偏高" in page     # 11 vs 10 km/L：+10%
    assert '<p class="tabs-context">我的車・2026 年</p>' in page                    # 捲下去也看得到年份
    assert 'class="container py-4 tracker-page"' in page                         # 長輩看的字級只套在追蹤頁
    dad.post(f"/vehicles/{vehicle_id}/loan", data={"due_date": "2026-06-05", "amount": 4000})
    with app.app_context():
        installment = VehicleLoanInstallment.query.one().id
    dad.post(f"/loan/{installment}/paid", data={"paid_on": "2026-06-05"})
    cost = unescape(dad.get(f"/vehicles/{vehicle_id}?year=2026&tab=cost").get_data(as_text=True))
    assert "花費總覽不含車貸" in cost and "油錢＋保養（不含車貸）" in cost
    assert "15 元" in cost and "5 元" in cost                                   # 6000÷400、2000÷400
    with app.app_context():
        assert tracker_views.Cost(1000, 1000, 4000, 400).running_per_km == 5
    assert trackers.deviation_percent(11, 10) > 0
    from routes.tracker_bp import gap_word
    assert (gap_word(3), gap_word(-1), gap_word(0), gap_word(None)) == ("車上電腦偏高", "車上電腦偏低", "和實際一樣", "")


# ==================== 第三次真的瀏覽器看過以後的修正（2027-01，2127268） ====================
def test_the_wash_pass_tick_sticks_once_the_user_touched_it():
    """勾選框：使用者動過就照他的（以前 input 先重算畫面，把勾蓋回去，要按兩次）；沒動過時金額只改預設"""
    cases = [
        {"touched": False, "current": False, "chosenId": 1, "linkedPass": None, "isEditing": False, "amount": 0},
        {"touched": False, "current": True, "chosenId": 1, "linkedPass": None, "isEditing": False, "amount": 200},
        {"touched": True, "current": False, "chosenId": 1, "linkedPass": None, "isEditing": False, "amount": 0},
        {"touched": True, "current": True, "chosenId": 1, "linkedPass": None, "isEditing": False, "amount": 200},
        {"touched": False, "current": False, "chosenId": 1, "linkedPass": 1, "isEditing": True, "amount": 200},
        {"touched": False, "current": True, "chosenId": 1, "linkedPass": None, "isEditing": True, "amount": 0},
    ]
    result = _run_js(["passChecked"], f"{json.dumps(cases)}.map(passChecked)")
    if result is not None:
        assert result == [True, False, False, True, True, False]
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "static" / "js" / "record-form.js").read_text(encoding="utf-8")
    assert 'for (const type of ["click", "input", "change"])' in js              # 在勾選框自己身上先記下「動過」


def test_the_next_form_defaults_to_the_car_just_used(dad):
    fuel("dad", "2026-01-05", 900, text="站:300KM/30L/$30/車A")
    fuel("dad", "2026-01-06", 900, text="站:200KM/20L/$30/車B")
    sync()
    (car_a, _), (car_b, _) = vehicles()

    def default_after(tracker_id, kind="maint", day="2026-02-01"):
        shop = "某保養廠-換機油" if kind == "maint" else "站:100KM/10L/$30"
        reply = keep(dad, total=500, sub="維修保養" if kind == "maint" else "油錢", day=day, shop=shop,
                     明細={"kind": kind, "tracker_id": tracker_id, "values": {}}, 已確認=True)
        assert reply.get_json()["success"] is True
        page = dad.get("/invoice/upload").get_data(as_text=True)
        assert f'<option value="{tracker_id}" selected>' in page
        return _form_state(page)["預設車"]

    # 同一頁連續存好幾張：每存一張，新的表單就預設剛剛那台
    assert default_after(car_b) == car_b
    assert default_after(car_a, "fuel", "2026-02-02") == car_a
    assert default_after(car_b, "maint", "2026-02-03") == car_b
    # 改一張舊的單據、選了車（數字都沒改）也算「剛剛用的車」
    with app.app_context():
        old = TrackerEntry.query.filter_by(tracker_id=car_a, created_by=None).first().invoice_record_id
    content = form_content(dad.get(f"/user/invoices/{old}/edit"))
    assert edit_invoice(dad, old, 明細={**content["明細"], "tracker_id": car_a}).status_code == 200
    assert _form_state(dad.get(f"/user/invoices/{old}/edit").get_data(as_text=True))["預設車"] == car_a
    assert _form_state(dad.get("/invoice/upload").get_data(as_text=True))["預設車"] == car_a
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "static" / "js" / "record-form.js").read_text(encoding="utf-8")
    assert "rememberCar(sent[\"明細\"], form);" in js                             # 這一頁的其他表單也跟著換


def test_a_bill_without_a_label_says_where_it_goes_and_is_saved_there(dad):
    bill("dad", "2026-01-05", 1000, "某自來水(表甲)-2025/11/01-2025/12/31")
    bill("dad", "2026-01-06", 900, "某電力公司(租屋處)-2026/01/01-2026/02/28")
    sync()
    (first_id, first), (rent_id, rent) = places()
    state = _form_state(dad.get("/invoice/upload").get_data(as_text=True))
    no_label = "某電力公司-2026/03/01-2026/04/30"                   # 日期接在租屋處那一期後面
    shops = [no_label, RENT_BILL, "某電力公司(老家)-2026/01/01", "某電力公司(表1)-2026/01/01"]
    js = _run_js(["autoPlace", "defaultPlace"], "[{shops}].map((shop) => [defaultPlace({p}, shop), autoPlace({p}, shop)])"
                 ".concat([[null, autoPlace({p}, {nl}, {rent})], [null, autoPlace([], {nl})]])".format(
                     shops=", ".join(json.dumps(shop, ensure_ascii=False) for shop in shops),
                     p=json.dumps(state["地點"], ensure_ascii=False), nl=json.dumps(no_label, ensure_ascii=False),
                     rent=rent_id))
    if js is not None:
        assert js == [
            [first_id, {"name": first, "isNew": False}],              # 沒有括號：預選第一個地點，寫「會存到：表甲」
            [rent_id, {"name": rent, "isNew": False}],
            [None, {"name": "老家", "isNew": True}],                   # 括號是新的：自動分，寫「會新增地點「老家」」
            [None, {"name": "地點一", "isNew": True}],                 # 括號有數字：伺服器改叫「地點一」
            [None, {"name": rent, "isNew": False}],                   # 編輯：原本的地點
            [None, {"name": "地點一", "isNew": True}],
        ]
    page = dad.get("/invoice/upload").get_data(as_text=True)
    assert "data-place-note" in page
    # 伺服器存的地方和說明一樣：沒有括號、選「自動分」→ 第一個地點（不是接日期的租屋處）
    assert keep(dad, total=800, sub="水電", category="HOUSING", day="2026-05-05", shop=no_label,
                明細={"kind": "bill", "tracker_id": None, "values": {}}).get_json()["success"] is True
    assert stored(_latest_id())[3] == first_id
    assert keep(dad, total=700, sub="水電", category="HOUSING", day="2026-05-06", shop="某電力公司(表1)-2026/01/01-2026/02/28",
                明細={"kind": "bill", "tracker_id": None, "values": {}}).get_json()["success"] is True
    assert dict(places())[stored(_latest_id())[3]] == "地點一"
    # 編輯：沒有括號、選「自動分」→ 留在原本的地點
    record = _latest_id()
    content = form_content(dad.get(f"/user/invoices/{record}/edit"))
    assert edit_invoice(dad, record, 店名="某電力公司-2026/01/01-2026/02/28",
                        明細={**content["明細"], "tracker_id": None}).status_code == 200
    assert dict(places())[stored(record)[3]] == "地點一"
    # 匯入、打開頁面時的整理還是會接同公司日期相連的那一期
    with app.app_context():
        assert trackers._Assigner(family_id(), None).place_for(
            type("R", (), {"shop_name": no_label, "sub_category": "水電"})()).id == first_id


def test_per_km_uses_only_fills_with_km_everywhere(dad):
    keep(dad, total=1000, shop=FUEL_TEXT.format(km=400, liters=40, price=25), day="2026-06-01",
         明細={"kind": "fuel", "tracker_id": None, "values": {}})
    fuel("dad", "2026-06-10", 900, text="測試加油站:95無鉛汽油30L/$30")            # 缺里程
    maint("dad", "2026-06-12", 1000, "某保養廠-換機油")
    summary = vehicle_summary()
    assert summary.per_km == 2.5                                                 # 1000 ÷ 400，900 不算
    assert summary.km_basis.skipped == 1
    assert summary.year_cost.per_km == 5 and summary.all_cost.per_km == 5        # (1000＋1000) ÷ 400，不是 7.25
    assert summary.year_cost.total == 2900                                       # 合計還是全部的油錢
    with app.app_context():
        fills = [type("F", (), {"trip_km": km, "amount": amount})() for km, amount in ((100, 300), (None, 500), (50, None))]
        basis = tracker_views.km_basis(fills)
        assert (basis.fuel, basis.km, basis.skipped) == (300, 100, 2)
    vehicle_id = vehicles()[0][0]
    fuel_page = unescape(dad.get(f"/vehicles/{vehicle_id}?year=2026").get_data(as_text=True))
    cost_page = unescape(dad.get(f"/vehicles/{vehicle_id}?year=2026&tab=cost").get_data(as_text=True))
    assert "不含缺里程的 1 次加油" in fuel_page and "不含缺里程的 1 次加油" in cost_page
    assert "<dt>每公里油錢</dt><dd>2.5 <small>元</small>" in fuel_page and "<dt>每公里</dt>" not in fuel_page
    assert "5 元" in cost_page and "7.25" not in cost_page
    assert "花費總覽算的是全家所有的花費；這一頁只算「我的車」這一台車" in cost_page


def test_an_empty_place_can_be_deleted_but_not_one_with_bills(dad):
    bill("dad", "2026-01-05", 1000, "某自來水(表甲)-2025/11/01-2025/12/31")
    sync()
    [(used_id, _)] = places()
    dad.post("/utilities", data={"name": "租屋處打錯"})
    typo_id = [item for item, name in places() if name == "租屋處打錯"][0]
    page = unescape(dad.get("/utilities").get_data(as_text=True))
    assert f'action="/utilities/{typo_id}/delete"' in page and f'action="/utilities/{used_id}/delete"' not in page
    assert 'data-confirm="確定要刪除地點「租屋處打錯」嗎？' in page
    assert f'action="/utilities/{typo_id}/delete"' in dad.get(f"/utilities/{typo_id}").get_data(as_text=True)
    assert f'action="/utilities/{used_id}/delete"' not in dad.get(f"/utilities/{used_id}").get_data(as_text=True)
    # 有帳單的不能刪（垃圾桶裡的也算）
    reply = dad.post(f"/utilities/{used_id}/delete", follow_redirects=True)
    assert "還有帳單" in unescape(reply.get_data(as_text=True)) and used_id in dict(places())
    # 小孩、唯讀家人不能刪
    kid = add_user("kid", FAMILY, FamilyRole.CHILD)
    assert kid.post(f"/utilities/{typo_id}/delete").status_code == 403
    assert "租屋處打錯" in dict(places()).values()
    reply = dad.post(f"/utilities/{typo_id}/delete")
    assert reply.status_code == 302 and reply.headers["Location"] == "/utilities"
    assert "租屋處打錯" not in dict(places()).values()
    # 別的家庭的地點：找不到
    other = add_user("other", "別人家", FamilyRole.PARENT)
    assert other.post(f"/utilities/{used_id}/delete").status_code == 404


def test_form_words_and_bigger_text_on_the_pages_older_users_start_on(dad):
    from pathlib import Path
    page = unescape(dad.get("/invoice/upload").get_data(as_text=True))
    assert "這次里程<small>（km，這次加油跑的，不是總里程）</small>" in page
    assert "社區公共用電分到你家的度數，帳單上有" in page
    for url in ("/user/", "/user/invoices", "/invoice/upload"):
        assert 'class="container py-4 readable-page"' in dad.get(url).get_data(as_text=True), url
    css = (Path(__file__).resolve().parents[1] / "static" / "css" / "style.css").read_text(encoding="utf-8")
    assert ".readable-page .bar-note, .readable-page .trend-amount" in css
    assert ".table td a:not(.btn):not(.row-link)" in css and "min-height: 44px; }" in css
    assert ".tracker-pick { margin-inline: -12px;" in css
    js = (Path(__file__).resolve().parents[1] / "static" / "js" / "record-form.js").read_text(encoding="utf-8")
    assert "灰字是從店名讀到的" in js and "readSomething" in js                  # 沒讀到時不說
    fuel("dad", "2026-06-01", 1000, km=400, liters=40, price=99)
    sync()
    vehicle_page = dad.get(f"/vehicles/{vehicles()[0][0]}").get_data(as_text=True)
    assert ">去檢查</a>" in vehicle_page and "補填" not in vehicle_page


# ==================== 第四輪真的瀏覽器看過以後的修正（2027-01） ====================
def test_editing_an_old_bill_keeps_its_place_until_auto_is_picked(dad):
    bill("dad", "2026-01-05", 1000, "某電力公司(老家)-2025/11/01-2025/12/31")
    bill("dad", "2026-01-06", 900, "某電力公司(倉庫)-2025/11/01-2025/12/31")
    sync()
    names = {name: place_id for place_id, name in places()}
    home, storage = names["老家"], names["倉庫"]
    # 店名寫倉庫，但自己選了老家
    shop = "某電力公司(倉庫)-2026/01/01-2026/02/28"
    assert keep(dad, total=800, sub="水電", category="HOUSING", day="2026-03-01", shop=shop,
                明細={"kind": "bill", "tracker_id": home, "values": {}}).get_json()["success"] is True
    record = _latest_id()
    assert stored(record)[3] == home
    # 編輯頁預選原本存的地點（也帶名字，選單裡沒有時才補得回來）
    content = form_content(dad.get(f"/user/invoices/{record}/edit"))
    assert (content["明細"]["tracker_id"], content["明細"]["tracker_name"]) == (home, "老家")
    # 只改日期、只改店名：還是老家
    assert edit_invoice(dad, record, 開立日期="2026-03-05", 已確認=True).status_code == 200
    assert stored(record)[3] == home
    assert edit_invoice(dad, record, 店名="某電力公司台北(倉庫)-2026/01/01-2026/02/28").status_code == 200
    assert stored(record)[3] == home
    # 自己選「依店名自動分」才照店名重新分
    content = form_content(dad.get(f"/user/invoices/{record}/edit"))
    assert edit_invoice(dad, record, 明細={**content["明細"], "tracker_id": None}).status_code == 200
    assert stored(record)[3] == storage
    # 表單：編輯頁不跟著店名自動換；新的單據、還沒自己選過時才換
    picks = _run_js(["autoPickAllowed"], "[[true, false], [true, true], [false, false], [false, true]]"
                    ".map(([isEditing, pickedByHand]) => autoPickAllowed({ isEditing, pickedByHand }))")
    if picks is not None:
        assert picks == [False, False, True, False]
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "static" / "js" / "record-form.js").read_text(encoding="utf-8")
    assert "autoPickAllowed({ isEditing: editingRecord, pickedByHand: pickedByHand[kind] })" in js
    assert 'const editingRecord = Boolean(data && "版本" in data);' in js


def test_editing_an_old_fuel_record_keeps_its_car(dad):
    fuel("dad", "2026-01-05", 900, text="站:300KM/30L/$30/車A")
    fuel("dad", "2026-01-06", 900, text="站:200KM/20L/$30/車B")
    sync()
    (car_a, _), (car_b, _) = vehicles()
    # 店名是車B，自己選了車A
    assert keep(dad, total=600, day="2026-02-01", shop="站:200KM/20L/$30/車B",
                明細={"kind": "fuel", "tracker_id": car_a, "values": {}}).get_json()["success"] is True
    record = _latest_id()
    assert stored(record)[3] == car_a
    content = form_content(dad.get(f"/user/invoices/{record}/edit"))
    assert content["明細"]["tracker_id"] == car_a
    assert edit_invoice(dad, record, 開立日期="2026-02-03", 已確認=True).status_code == 200
    assert stored(record)[3] == car_a
    assert edit_invoice(dad, record, 店名="站二:200KM/20L/$30/車B").status_code == 200
    assert stored(record)[3] == car_a


def test_fuel_tab_says_fuel_per_km_and_cost_tab_keeps_per_km(dad):
    vehicle_id = _car_with_everything(dad)
    fuel_page = unescape(dad.get(f"/vehicles/{vehicle_id}?tab=fuel").get_data(as_text=True))
    assert "<dt>每公里油錢</dt>" in fuel_page and "<dt>每公里</dt>" not in fuel_page
    cost_page = unescape(dad.get(f"/vehicles/{vehicle_id}?tab=cost").get_data(as_text=True))
    assert '<td class="stack-title">每公里' in cost_page and "每公里油錢" in cost_page   # 說明裡分清楚兩個


def test_overdue_loan_header_says_how_many_days(dad, monkeypatch):
    from services import stats_service
    vehicle_id = _car_with_everything(dad)                         # 第一期 2027-01-31
    def figures():
        page = unescape(dad.get(f"/vehicles/{vehicle_id}").get_data(as_text=True))
        return re.search(r'<dl class="key-figures".*?</dl>', page, re.S).group(0)
    monkeypatch.setattr(stats_service, "today", lambda: datetime(2027, 1, 31).date())
    assert "下期車貸" in figures() and "過期" not in figures()                  # 當天還不算過期
    monkeypatch.setattr(stats_service, "today", lambda: datetime(2027, 2, 10).date())
    shown = figures()
    assert "車貸已過期 10 天" in shown and "下期車貸" not in shown and "1/31" in shown
    assert tracker_views.overdue_days("2027-01-31", datetime(2027, 1, 20).date()) == 0
    assert tracker_views.overdue_days("壞掉", datetime(2027, 1, 20).date()) == 0


def test_usage_change_says_it_excludes_shared_kwh_and_shows_last_year(dad):
    last = bill("dad", "2025-03-20", 1700, "某電力公司(表甲)-2025/01/10-2025/03/09")
    this = bill("dad", "2026-03-20", 1800, "某電力公司(表甲)-2026/01/10-2026/03/09")
    sync()
    with app.app_context():
        for record_id, values in ((last, {"usage": 590}), (this, {"usage": 620, "shared_usage": 30})):
            entry = TrackerEntry.query.filter_by(invoice_record_id=record_id).one()
            entry.values, entry.source = json.dumps(values), "user"
        db.session.commit()
    [(place_id, _)] = places()
    overview = unescape(dad.get("/utilities").get_data(as_text=True))
    assert "用電比去年同期多 5%（不含分攤度數）" in overview and "去年同期 590 度、NT$ 1,700" in overview
    place = unescape(dad.get(f"/utilities/{place_id}?year=2026").get_data(as_text=True))
    assert "（不含分攤度數）" in place and "590 度、NT$ 1,700" in place
