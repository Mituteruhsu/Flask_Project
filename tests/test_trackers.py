"""追蹤項目（油耗、水電瓦斯用量）：範本、權限、單據表單一起存、算法、今年和去年同期、從試算表補里程。
資料都是編的。執行方式：python -m pytest tests"""
import io
import json
import re
from datetime import datetime

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database  # noqa: F401
from test_ledger import edit_invoice, form_content
from test_stats import add
from core.database import db
from database.models.family.family import Family
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.tracker import Tracker, TrackerEntry
from database.models.user import User
from database.services.CRUD.services import family_service, invitation_service
from services import fuel_import, trackers
from services.record_form import RecordError

FAMILY = "陳家"


@pytest.fixture(autouse=True)
def clean_trackers():
    def wipe():
        with app.app_context():
            db.session.query(TrackerEntry).delete()
            db.session.query(Tracker).delete()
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


def user_id(name):
    with app.app_context():
        return User.query.filter_by(username=name).one().id


def make_tracker(template="fuel", name="我的車", owner="dad", kind=None, archived=False):
    with app.app_context():
        settings = {"kind": kind} if kind else {}
        tracker = Tracker(family_id=family_id(owner), owner_user_id=user_id(owner), template=template, name=name,
                          settings=json.dumps(settings), is_archived=archived)
        db.session.add(tracker)
        db.session.commit()
        return tracker.id


def fuel_record(owner, day, total, sub="油錢", **columns):
    return add(owner, day, str(total), number="NA", document_kind="receipt", category="TRANSPORT",
               sub_category=sub, shop_name="測試加油站", family_id=family_id(owner), **columns)


def bill_record(owner, day, total, sub="電費"):
    return add(owner, day, str(total), number="NA", document_kind="receipt", category="HOUSING",
               sub_category=sub, family_id=family_id(owner))


def entry(tracker_id, record_id, day, **values):
    with app.app_context():
        item = TrackerEntry(tracker_id=tracker_id, invoice_record_id=record_id, entry_date=day,
                            values=json.dumps(values))
        db.session.add(item)
        db.session.commit()
        return item.id


def entries():
    """[(tracker_id, record_id, values, is_deleted)]"""
    with app.app_context():
        return [(item.tracker_id, item.invoice_record_id, json.loads(item.values), item.is_deleted)
                for item in TrackerEntry.query.order_by(TrackerEntry.id)]


def keep(client, total=1050, sub="油錢", category="TRANSPORT", day="2026-03-01", **more):
    return client.post("/invoice/api/save_invoice", json={
        "單據種類": "receipt", "發票號碼": "", "開立日期": day, "推算總金額": total, "品項": [],
        "整張分類": category, "細項": sub, **more})


def summary(tracker_id, kind="fuel", **options):
    with app.app_context():
        tracker = db.session.get(Tracker, tracker_id)
        return (trackers.fuel_summary if kind == "fuel" else trackers.utility_summary)(tracker, **options)


# ==================== 資料表 ====================
def test_tables_exist_and_values_round_trip(dad):
    tracker = make_tracker()
    record = fuel_record("dad", "2026-03-01", 1050)
    entry(tracker, record, "2026-03-01", trip_km=350, liters=35, full_tank=True)
    with app.app_context():
        saved = TrackerEntry.query.one()
        assert saved.tracker.name == "我的車" and saved.record.total_amount == "1050"
        assert trackers.values_of(saved) == {"trip_km": 350, "liters": 35, "full_tank": True}
        assert "values" in [column.name for column in TrackerEntry.__table__.columns]   # 金額沒有另外存
        assert "amount" not in [column.name for column in TrackerEntry.__table__.columns]


# ==================== 算法 ====================
def test_fixed_formulas():
    assert trackers.km_per_liter(350, 35) == 10 and trackers.km_per_liter(350, 35, full_tank=False) is None
    assert trackers.price_per_liter(1050, 35) == 30 and trackers.price_per_km(1050, 350) == 3
    assert trackers.unit_price(1200, 400) == 3 and trackers.unit_price(1200, 0) is None
    assert trackers.km_per_liter(None, 35) is None and trackers.price_per_liter(None, 35) is None


def test_fuel_average_uses_only_full_tanks(dad):
    tracker = make_tracker()
    entry(tracker, fuel_record("dad", "2026-01-05", 1200), "2026-01-05", trip_km=400, liters=40, full_tank=True)
    entry(tracker, fuel_record("dad", "2026-01-20", 600), "2026-01-20", trip_km=100, liters=20, full_tank=False)
    entry(tracker, fuel_record("dad", "2026-02-10", 900), "2026-02-10", liters=30, full_tank=True)    # 缺里程
    result = summary(tracker)
    assert result.avg_km_per_liter == 10                       # 只有第一次：400 ÷ 40
    assert result.avg_price_per_liter == 30                    # (1200 + 600 + 900) ÷ 90
    assert result.price_per_km == 3.6                          # (1200 + 600) ÷ 500
    assert (result.full_count, result.partial, result.missing_km) == (1, 1, 1)
    assert result.months == [("2026-01", 1800), ("2026-02", 900)]
    assert [fill.day for fill in result.last3] == ["2026-02-10", "2026-01-20", "2026-01-05"]
    assert result.fills[0].missing_km and result.fills[1].km_per_liter is None


def test_trip_comes_from_the_odometer_when_only_that_was_written(dad):
    tracker = make_tracker()
    entry(tracker, fuel_record("dad", "2026-01-05", 1000), "2026-01-05", odometer_km=20000, liters=30)
    entry(tracker, fuel_record("dad", "2026-01-25", 1000), "2026-01-25", odometer_km=20330, liters=30)
    newest = summary(tracker).fills[0]
    assert newest.trip_km == 330 and newest.trip_from_odometer and newest.km_per_liter == 11


def test_deleted_records_and_removed_entries_are_not_counted(dad):
    tracker = make_tracker()
    kept = fuel_record("dad", "2026-01-05", 1000)
    entry(tracker, kept, "2026-01-05", trip_km=300, liters=30)
    entry(tracker, fuel_record("dad", "2026-01-06", 500, deleted=True), "2026-01-06", trip_km=1, liters=1)
    removed = entry(tracker, fuel_record("dad", "2026-01-07", 500), "2026-01-07", trip_km=1, liters=1)
    with app.app_context():
        db.session.get(TrackerEntry, removed).is_deleted = True
        db.session.commit()
    assert [fill.amount for fill in summary(tracker).fills] == [1000]


# ==================== 今年和去年同期 ====================
def test_bi_monthly_bills_pair_with_last_year_by_period(dad):
    meter = make_tracker("utility", "電表一", kind="電")
    # 去年：計費期間到 2025/3 和 2025/5；今年：到 2026/3、2026/6（差一個月也算同一期）、2026/9（去年沒有）
    entry(meter, bill_record("dad", "2025-03-20", 1000), "2025-03-20", kind="電", usage=400,
          period_start="2025-01-10", period_end="2025-03-09")
    entry(meter, bill_record("dad", "2025-05-20", 1500), "2025-05-20", kind="電", usage=500,
          period_start="2025-03-10", period_end="2025-05-09")
    entry(meter, bill_record("dad", "2026-03-20", 1320), "2026-03-20", kind="電", usage=440,
          period_start="2026-01-10", period_end="2026-03-09")
    entry(meter, bill_record("dad", "2026-06-20", 1200), "2026-06-20", kind="電", usage=450,
          period_start="2026-04-10", period_end="2026-06-09")
    entry(meter, bill_record("dad", "2026-09-20", 2000), "2026-09-20", kind="電", usage=800,
          period_start="2026-07-10", period_end="2026-09-09")
    result = summary(meter, "utility")
    assert result.year == 2026 and result.years == [2026, 2025]
    pairs = [(row.period.month, row.last_usage, row.source, row.change) for row in result.rows]
    assert pairs == [("2026-03", 400, "去年的紀錄", 10), ("2026-06", 500, "去年的紀錄", -10),
                     ("2026-09", None, None, None)]
    assert result.rows[0].period.unit_price == 3 and result.highest == 800
    assert [row.period.month for row in summary(meter, "utility", year=2025).rows] == ["2025-03", "2025-05"]


def test_bill_last_year_usage_is_used_when_last_year_was_not_recorded(dad):
    meter = make_tracker("utility", "電表一", kind="電")
    entry(meter, bill_record("dad", "2026-05-20", 900), "2026-05-20", kind="電", usage=300,
          period_end="2026-05-09", last_year_usage=250)
    [row] = summary(meter, "utility").rows
    assert (row.last_usage, row.source, row.change) == (250, "帳單上的去年同期", 20)


def test_own_record_beats_the_bill_and_kinds_are_not_mixed(dad):
    meter = make_tracker("utility", "老家", kind="水")
    entry(meter, bill_record("dad", "2025-05-20", 300, "水費"), "2025-05-20", kind="水", usage=30, period_end="2025-05-01")
    entry(meter, bill_record("dad", "2025-05-21", 300, "瓦斯"), "2025-05-21", kind="瓦斯", usage=99, period_end="2025-05-01")
    entry(meter, bill_record("dad", "2026-05-20", 330, "水費"), "2026-05-20", kind="水", usage=33,
          period_end="2026-05-01", last_year_usage=31)
    row = [row for row in summary(meter, "utility").rows][0]
    assert (row.last_usage, row.source) == (30, "去年的紀錄")


def test_utility_page_says_when_last_year_is_missing(dad):
    meter = make_tracker("utility", "電表一", kind="電")
    entry(meter, bill_record("dad", "2026-05-20", 900), "2026-05-20", kind="電", usage=300,
          period_start="2026-03-10", period_end="2026-05-09")
    page = dad.get(f"/trackers/{meter}")
    assert page.status_code == 200
    assert "沒有去年的資料" in page.text and "2026/3/10–2026/5/9" in page.text and "3" in page.text


# ==================== 單據表單一起存 ====================
def test_saving_a_record_creates_its_entry_in_the_same_request(dad):
    tracker = make_tracker()
    reply = keep(dad, 追蹤={"tracker_id": tracker, "values": {"trip_km": "350", "liters": 35, "full_tank": True}})
    assert reply.status_code == 200, reply.get_json()
    [(tracker_id, record_id, values, deleted)] = entries()
    assert tracker_id == tracker and not deleted and values == {"trip_km": 350, "liters": 35, "full_tank": True}
    with app.app_context():
        assert db.session.get(InvoiceRecord, record_id).total_amount == "1050"
        assert TrackerEntry.query.one().entry_date == "2026-03-01"


def test_record_without_tracking_creates_no_entry(dad):
    make_tracker()
    assert keep(dad).status_code == 200 and keep(dad, day="2026-03-02", 追蹤=None).status_code == 200
    assert entries() == []


@pytest.mark.parametrize("values, message", [
    ({"trip_km": 350}, "請填加油量"),
    ({"liters": -3}, "加油量要大於 0"),
    ({"liters": 0}, "加油量要大於 0"),
    ({"liters": "abc"}, "加油量必須是數字"),
    ({"liters": 35, "trip_km": 99999}, "這次跑了幾公里太大了"),
    ({"liters": True}, "加油量必須是數字"),
])
def test_bad_fuel_numbers_are_refused_and_nothing_is_saved(dad, values, message):
    tracker = make_tracker()
    reply = keep(dad, 追蹤={"tracker_id": tracker, "values": values})
    assert reply.status_code == 400 and message in reply.get_json()["message"]
    with app.app_context():
        assert InvoiceRecord.query.count() == 0
    assert entries() == []


@pytest.mark.parametrize("values, message", [
    ({"kind": "電"}, "請填用量"),
    ({"kind": "油", "usage": 3}, "請選種類"),
    ({"kind": "電", "usage": 3, "period_start": "2026-05-01", "period_end": "2026-03-01"}, "開始日在結束日後面"),
    ({"kind": "電", "usage": 3, "period_start": "2024-01-01", "period_end": "2026-03-01"}, "超過一年"),
    ({"kind": "電", "usage": 3, "period_end": "2030-01-01"}, "還沒到"),
    ({"kind": "電", "usage": 3, "period_end": "明天"}, "看不懂"),
])
def test_bad_bill_values_are_refused(dad, values, message):
    meter = make_tracker("utility", "電表一", kind="電")
    reply = keep(dad, sub="電費", category="HOUSING", 追蹤={"tracker_id": meter, "values": values})
    assert reply.status_code == 400 and message in reply.get_json()["message"]


def test_another_familys_or_archived_tracker_is_refused(dad):
    add_user("other", "林家", FamilyRole.PARENT)
    theirs = make_tracker(owner="other")
    archived = make_tracker(name="舊車", archived=True)
    for tracker_id in (theirs, archived, "x", 999999):
        reply = keep(dad, 追蹤={"tracker_id": tracker_id, "values": {"liters": 30}})
        assert reply.status_code == 400
    assert entries() == []


def test_editing_shows_existing_values_and_updates_or_removes_them(dad):
    tracker = make_tracker()
    record = fuel_record("dad", "2026-03-01", 1050)
    entry(tracker, record, "2026-03-01", trip_km=350, liters=35, full_tank=True)
    page = dad.get(f"/user/invoices/{record}/edit")
    assert form_content(page)["追蹤"] == {"tracker_id": tracker, "values": {"trip_km": 350, "liters": 35, "full_tank": True}}
    assert 'id="formTrackers"' in page.text and "我的車" in page.text

    assert edit_invoice(dad, record, 開立日期="2026-03-02",
                        追蹤={"tracker_id": tracker, "values": {"trip_km": 400, "liters": 40, "full_tank": False}}).status_code == 200
    assert entries() == [(tracker, record, {"trip_km": 400, "liters": 40, "full_tank": False}, False)]
    with app.app_context():
        assert TrackerEntry.query.one().entry_date == "2026-03-02"

    assert edit_invoice(dad, record).status_code == 200                           # 沒改數字：原樣留著
    assert entries()[0][2]["trip_km"] == 400
    assert edit_invoice(dad, record, 追蹤=None).status_code == 200                # 按掉「記到」
    assert entries()[0][3] is True
    assert edit_invoice(dad, record, 追蹤={"tracker_id": tracker, "values": {"liters": 20}}).status_code == 200
    assert entries() == [(tracker, record, {"liters": 20, "full_tank": True}, False)]   # 同一筆再拿回來


def test_archived_tracker_keeps_its_entry_editable(dad):
    tracker = make_tracker()
    record = fuel_record("dad", "2026-03-01", 1050)
    entry(tracker, record, "2026-03-01", liters=35)
    with app.app_context():
        db.session.get(Tracker, tracker).is_archived = True
        db.session.commit()
    state = json.loads(re.search(r'id="formTrackers">(.*?)</script>', dad.get(f"/user/invoices/{record}/edit").text).group(1))
    assert [item["id"] for item in state["項目"]] == [tracker]
    assert edit_invoice(dad, record, 追蹤={"tracker_id": tracker, "values": {"liters": 36}}).status_code == 200
    assert entries()[0][2]["liters"] == 36


def test_upload_page_offers_the_toggle_only_when_the_family_has_trackers(dad):
    assert "data-track-area" not in dad.get("/invoice/upload").text
    make_tracker()
    page = dad.get("/invoice/upload").text
    assert "data-track-area" in page and "記到：" in page and 'data-track="liters"' in page
    state = json.loads(re.search(r'id="formTrackers">(.*?)</script>', page).group(1))
    assert state["範本"]["fuel"] == {"label": "車輛加油", "category": "TRANSPORT", "words": ["油"]}


# ==================== 權限 ====================
def test_child_adds_entries_for_own_records_only(dad):
    kid = add_user("kid", FAMILY, FamilyRole.CHILD)
    tracker = make_tracker()
    assert keep(kid, 追蹤={"tracker_id": tracker, "values": {"liters": 20}}).status_code == 200
    dads = fuel_record("dad", "2026-03-05", 800)
    assert kid.get(f"/user/invoices/{dads}/edit").status_code == 403
    assert kid.post(f"/user/invoices/{dads}/edit", json={"追蹤": {"tracker_id": tracker, "values": {"liters": 9}}}).status_code == 403
    assert len(entries()) == 1
    assert kid.get(f"/trackers/{tracker}").status_code == 200                     # 看得到全家的
    assert kid.post("/trackers", data={"template": "fuel", "name": "小孩的車"}).status_code == 403
    assert kid.post(f"/trackers/{tracker}/rename", data={"name": "x"}).status_code == 403
    assert kid.post(f"/trackers/{tracker}/archive", data={"archived": "1"}).status_code == 403


def test_viewer_reads_but_cannot_record_or_manage(dad):
    grandma = add_user("grandma", FAMILY, FamilyRole.VIEWER)
    tracker = make_tracker()
    entry(tracker, fuel_record("dad", "2026-03-01", 1050), "2026-03-01", trip_km=350, liters=35)
    page = grandma.get(f"/trackers/{tracker}")
    assert page.status_code == 200 and "10 <small>公里/公升" in page.text and "改名或收起來" not in page.text
    assert grandma.get("/trackers").status_code == 200
    assert grandma.post("/trackers", data={"template": "fuel", "name": "車"}).status_code == 403
    assert grandma.get("/trackers/import").status_code == 403
    assert grandma.post("/trackers/import", data={"content": "x"}).status_code == 403
    assert keep(grandma, 追蹤={"tracker_id": tracker, "values": {"liters": 1}}).status_code == 403


def test_other_families_cannot_see_the_tracker(dad):
    tracker = make_tracker()
    stranger = add_user("stranger", "林家", FamilyRole.PARENT)
    assert stranger.get(f"/trackers/{tracker}").status_code == 404
    assert f"/trackers/{tracker}\"" not in stranger.get("/trackers").text


def test_parent_creates_renames_and_archives(dad):
    reply = dad.post("/trackers", data={"template": "utility", "name": " 電表 一 ", "kind": "電"})
    assert reply.status_code == 302
    with app.app_context():
        tracker = Tracker.query.one()
        assert (tracker.name, tracker.template, trackers.settings_of(tracker)) == ("電表 一", "utility", {"kind": "電"})
        tracker_id = tracker.id
    dad.post(f"/trackers/{tracker_id}/rename", data={"name": "電表二"})
    dad.post(f"/trackers/{tracker_id}/archive", data={"archived": "1"})
    with app.app_context():
        tracker = db.session.get(Tracker, tracker_id)
        assert (tracker.name, tracker.is_archived) == ("電表二", True)
    assert "收起來的 1 個" in dad.get("/trackers").text


@pytest.mark.parametrize("name", ["ABC-1234", "5678-XY", "中山路 3 號", "", "車" * 41])
def test_plates_addresses_and_bad_names_are_refused(dad, name):
    dad.post("/trackers", data={"template": "fuel", "name": name})
    with app.app_context():
        assert Tracker.query.count() == 0


def test_someone_alone_creates_trackers_in_their_own_family():
    solo = add_user("solo")
    assert solo.get("/trackers").status_code == 200                     # 補上自己一個人的家庭
    assert solo.post("/trackers", data={"template": "fuel", "name": "機車"}).status_code == 302
    with app.app_context():
        assert Tracker.query.one().family_id == family_id("solo")


def test_trackers_follow_their_creator_when_the_family_is_folded_or_deleted():
    solo = add_user("solo")
    solo.get("/trackers")
    solo.post("/trackers", data={"template": "fuel", "name": "機車"})
    add_user("host", "黃家", FamilyRole.PARENT)
    with app.app_context():
        token, _ = invitation_service.invite(family_id("host"), "spouse")
        invitation_service.accept(invitation_service.find_valid(token), User.query.filter_by(username="solo").one(), "阿明")
        assert Tracker.query.one().family_id == family_id("host")       # 自己一個人的家庭併進去，追蹤項目也過去
        family_service.dissolve(db.session.get(Family, family_id("host")))
        db.session.commit()
        assert Tracker.query.one().family_id == family_id("solo")       # 家庭刪掉，回到建立的人自己的家庭


# ==================== 頁面 ====================
def test_pages_render(dad):
    car = make_tracker()
    meter = make_tracker("utility", "電表一", kind="電")
    assert dad.get("/trackers").status_code == 200
    for tracker in (car, meter):
        assert dad.get(f"/trackers/{tracker}").status_code == 200          # 沒有紀錄也打得開
    for day, total in (("2026-01-05", 1200), ("2026-01-20", 600), ("2026-02-10", 900)):
        entry(car, fuel_record("dad", day, total), day, trip_km=400, liters=40, full_tank=day != "2026-01-20")
    fuel_record("dad", "2026-02-20", 700)                                  # 還沒記里程
    page = dad.get(f"/trackers/{car}").text
    assert "每月油錢" in page and "2026 年 1 月" in page and "沒加滿" in page and "還沒記到這裡的油錢" in page
    assert "測試加油站" in page and "/user/invoices/" in page
    assert "追蹤項目" in dad.get("/user/").text and 'href="/trackers"' in dad.get("/user/").text
    listing = dad.get("/trackers").text
    assert "我的車" in listing and "電表一" in listing and "3 次加油" in listing
    assert dad.get("/trackers/99999").status_code == 404
    assert dad.get("/trackers/import").status_code == 200


# ==================== 從試算表「車輛油錢」補里程 ====================
def fuel_sheet(rows, name="車輛油錢"):
    """仿照試算表的樣子：第 1 列標題、第 3 列欄名，右邊還有每月彙總（也有「金額」）"""
    from openpyxl import Workbook
    book = Workbook()
    book.active.title = "家庭記帳"
    sheet = book.create_sheet(name)
    sheet.append(["油錢"])
    sheet.append([None] * 12 + [8.8])
    sheet.append(["日期", "分類小項", "交易內容", "金額", "總行駛(KM)", None, "加油量", None, "每 KM/L",
                  None, "每公升單價", "單價實際", None, None, None, None, None, "月份", "金額", "行駛(KM)"])
    for position, (day, amount, trip, liters) in enumerate(rows):
        sheet.append([datetime.fromisoformat(day), "油錢", "測試加油站:95", amount, trip, "KM", liters, "L",
                      f"=E{position + 4}/G{position + 4}", "L", 30, None, None, None, None, None, None,
                      f"{position + 1}月", 99999, 88888])
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def upload(client, data, **form):
    return client.post("/trackers/import", data={"step": "preview", "file": (io.BytesIO(data), "ledger.xlsx"), **form},
                       content_type="multipart/form-data")


def confirm(client, page, tracker="new"):
    content = re.search(r'<textarea name="content" hidden>(.*?)</textarea>', page, re.S).group(1)
    from html import unescape
    choice = re.search(r'name="tracker" value="([^"]*)"', page).group(1)
    return client.post("/trackers/import", data={"step": "confirm", "content": unescape(content), "tracker": choice})


def test_reads_only_the_fuel_columns_and_skips_the_summary():
    rows, problems = fuel_import.read_fuel_sheet(fuel_sheet([("2026-01-02", 1260, 420.5, 42.1), ("2026-01-20", 900, None, 30)]))
    assert [(row.row, row.day, row.amount, row.trip_km, row.liters, row.shop) for row in rows] == [
        (4, "2026-01-02", 1260, 420.5, 42.1, "測試加油站:95"), (5, "2026-01-20", 900, None, 30, "測試加油站:95")]
    assert problems == []
    csv_rows, _ = fuel_import.read_fuel_sheet("油錢\n\n日期,交易內容,金額,總行駛(KM),加油量\n2026/2/1,測試站,\"$ 1,000.00\",333,33\n")
    assert [(row.day, row.amount, row.trip_km, row.liters) for row in csv_rows] == [("2026-02-01", 1000, 333, 33)]


def test_bad_fuel_rows_are_listed_not_imported():
    content = "日期,交易內容,金額,總行駛(KM),加油量\n2026/2/1,站,1000,333,0\n昨天,站,1000,333,30\n2026/2/3,站,abc,1,1\n"
    rows, problems = fuel_import.read_fuel_sheet(content)
    assert rows == [] and [number for number, _ in problems] == [2, 3, 4]


def test_a_workbook_without_the_fuel_tab_is_refused(dad):
    reply = upload(dad, fuel_sheet([("2026-01-02", 1260, 420, 42)], name="別的分頁"))
    assert reply.status_code == 302


def test_import_preview_writes_nothing_then_confirm_is_idempotent(dad):
    exact = fuel_record("dad", "2026-01-02", 1260)
    near = fuel_record("dad", "2026-01-21", 900)                 # 試算表寫 1/20，差一天
    lonely = fuel_record("dad", "2026-03-03", 1111)              # 試算表沒有：缺里程
    fuel_record("dad", "2026-01-02", 555, sub="停車費")           # 不是油錢，不會對
    data = fuel_sheet([("2026-01-02", 1260, 420, 42), ("2026-01-20", 900, 300, 30), ("2026-02-14", 777, 250, 25)])
    preview = upload(dad, data)
    assert preview.status_code == 200
    page = preview.get_data(as_text=True)
    assert "會補上 2 次加油" in page and "網站上找不到單據的 1 次" in page and "差 1 天" in page
    assert "缺里程：帳上有、試算表沒有的 1 筆" in page
    with app.app_context():
        assert Tracker.query.count() == 0 and TrackerEntry.query.count() == 0      # 試算不寫入

    done = confirm(dad, page)
    assert done.status_code == 200 and "已補上 2 次加油" in done.get_data(as_text=True)
    with app.app_context():
        tracker = Tracker.query.one()
        assert (tracker.name, tracker.template) == ("我的車", "fuel")
        saved = {item.invoice_record_id: trackers.values_of(item) for item in TrackerEntry.query}
    assert saved == {exact: {"trip_km": 420, "liters": 42, "full_tank": True},
                     near: {"trip_km": 300, "liters": 30, "full_tank": True}}
    assert lonely not in saved

    again = upload(dad, data).get_data(as_text=True)              # 再匯一次：已經記過的略過
    assert "會補上 0 次加油" in again and "已經記過，會略過：2 次" in again
    confirm(dad, again)
    with app.app_context():
        assert TrackerEntry.query.count() == 2 and Tracker.query.count() == 1


def test_import_into_an_existing_tracker_and_childs_limits(dad):
    tracker = make_tracker(name="家裡的車")
    kid = add_user("kid", FAMILY, FamilyRole.CHILD)
    own = fuel_record("kid", "2026-01-02", 1260)
    fuel_record("dad", "2026-01-20", 900)
    page = upload(kid, fuel_sheet([("2026-01-02", 1260, 420, 42), ("2026-01-20", 900, 300, 30)]),
                  tracker=str(tracker)).get_data(as_text=True)
    assert "會補上 1 次加油" in page and "家人記的單據，你不能改，會略過：1 次" in page and "「家裡的車」" in page
    confirm(kid, page)
    assert [(item[0], item[1]) for item in entries()] == [(tracker, own)]


def test_child_cannot_create_a_tracker_by_importing(dad):
    kid = add_user("kid", FAMILY, FamilyRole.CHILD)
    reply = upload(kid, fuel_sheet([("2026-01-02", 1260, 420, 42)]), tracker="new")
    assert reply.status_code == 302
    with app.app_context():
        assert Tracker.query.count() == 0


def test_matching_prefers_same_day_then_nearest_and_uses_each_record_once():
    class Record:
        def __init__(self, id, day, total):
            self.id, self.invoice_date, self.total_amount = id, day, str(total)
            self.is_deleted, self.category, self.sub_category, self.items_json = False, "TRANSPORT", "油錢", "[]"
    records = [Record(1, "2026-01-03", 500), Record(2, "2026-01-05", 500), Record(3, "2026-01-10", 500)]
    rows = [fuel_import.FuelRow(4, "2026-01-05", "", 500, 100, 10), fuel_import.FuelRow(5, "2026-01-04", "", 500, 100, 10),
            fuel_import.FuelRow(6, "2026-01-04", "", 500, 100, 10)]
    result = fuel_import.plan(rows, records, recorded=set(), can_edit=lambda record: True)
    assert [(match.row.row, match.record.id) for match in result.matched] == [(4, 2), (5, 1)]
    assert [row.row for row in result.unmatched] == [6] and [record.id for record in result.missing] == [3]


def test_parse_values_keeps_only_template_fields():
    assert trackers.parse_values("fuel", {"liters": "35.123456", "evil": "<script>", "full_tank": "false"}) == {
        "liters": 35.123, "full_tank": False}
    with pytest.raises(RecordError):
        trackers.parse_values("fuel", ["liters"])
