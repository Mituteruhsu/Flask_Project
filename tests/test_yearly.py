"""每年花費（/user/?year=）測試。執行方式：python -m pytest tests/test_yearly.py"""
import re
from datetime import date

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database  # noqa: F401
from test_stats import add, text, user_id
from core.database import db  # noqa: F401
from database.models.family.family_member import FamilyRole
from database.models.user import User
from database.services.CRUD.services import invoice_service
from services import stats_service
from services.stats_service import parse_year, year_report

TODAY = date(2026, 6, 15)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(stats_service, "today", lambda: TODAY)


@pytest.fixture
def mom():
    return add_user("mom", "許家", FamilyRole.PARENT)


def report(year=None, family_of="mom", now=None):
    with app.app_context():
        family_id = User.query.filter_by(username=family_of).one().family_memberships[0].family_id
        return year_report(invoice_service.get_family_invoices(family_id), year, now)


def months(result):
    return {month[5:]: (amount, state) for month, amount, _, state in result.months}


# ==================== 金額 ====================
def test_year_total_adds_up_by_month_and_category(mom):
    add("mom", "2025-01-10", "100", category="FOOD")
    add("mom", "2025-03-01", "250", category="EDUCATION")
    add("mom", "2025-03-20", "50", "鮮奶:1:50")
    add("mom", "2025-12-31", "1000", category="HOUSING")
    add("mom", "2024-12-31", "7", category="FOOD")             # 別年的不算
    add("mom", "2026-01-01", "9", category="FOOD")
    result = report(2025)
    assert (result.total, result.count) == (1400, 4)
    assert len(result.months) == 12
    assert sum(amount for _, amount, _, _ in result.months) == result.total
    assert sum(amount for _, amount in result.categories) == result.total
    assert sum(amount for _, amount, _ in result.for_whom) == result.total
    assert months(result)["03"] == (300, "data") and months(result)["02"] == (0, "empty")
    assert result.categories == [("居住", 1000), ("教育", 250), ("飲食", 150)]
    assert result.is_complete and result.average == round(1400 / 12)


def test_refund_is_taken_off_its_own_category(mom):
    add("mom", "2025-07-01", "1000", category="EDUCATION")
    add("mom", "2025-07-05", "-400", category="EDUCATION")
    add("mom", "2025-08-01", "300", category="HOUSEHOLD_GOODS")
    add("mom", "2025-08-02", "-20", category="HOUSEHOLD_GOODS")
    result = report(2025)
    assert dict(result.categories) == {"教育": 600, "生活用品": 280}
    assert (result.refund_count, result.refund_total) == (2, -420)
    page = text(mom.get("/user/?year=2025"))
    assert "含2筆退款，共−NT$420" in page


def test_only_this_familys_existing_invoices_are_counted(mom):
    other = add_user("other", "林家", FamilyRole.PARENT)
    add("mom", "2025-05-01", "100")
    add("mom", "2025-05-02", "777", deleted=True)
    add("other", "2025-05-03", "888")
    assert report(2025).total == 100
    page = text(mom.get("/user/?year=2025"))
    assert "NT$100" in page and "777" not in page and "888" not in page
    assert "888" in text(other.get("/user/?year=2025"))


# ==================== 年份沒過完、平均 ====================
def test_running_year_lists_months_still_to_come(mom):
    add("mom", "2026-02-01", "600")
    add("mom", "2026-06-10", "600")
    result = report(2026)
    assert result.is_current and not result.is_complete
    assert months(result)["06"] == (600, "data") and months(result)["07"] == (0, "future")
    assert result.months_so_far == 6 and result.average == 200
    page = text(mom.get("/user/?year=2026"))
    assert "今年到目前為止，家裡花了NT$1,200（2張）" in page
    assert "今年還沒過完，1–6月平均每月NT$200" in page
    assert "7月還沒到NT$0" in page


def test_past_year_without_december_says_so(mom):
    add("mom", "2025-01-05", "300")
    add("mom", "2025-11-24", "800")
    result = report(2025)
    assert (result.last_month, result.months_so_far, result.average) == (11, 11, 100)
    page = text(mom.get("/user/?year=2025"))
    assert "只有1–11月的紀錄，12月還沒有資料。1–11月平均每月NT$100" in page
    assert "12月沒有紀錄NT$0" in page


# ==================== 和去年比 ====================
def test_no_comparison_when_last_year_is_too_thin(mom):
    add("mom", "2025-04-01", "300")
    for month in range(1, 12):
        add("mom", f"2026-{month:02d}-05", "1000")
    result = report(2026, now=date(2027, 1, 2))
    assert result.comparison is None
    assert "去年的紀錄不夠，還不能比較" in text(mom.get("/user/?year=2025"))


def test_comparison_covers_only_the_same_months(mom):
    for month in range(1, 12):
        add("mom", f"2025-{month:02d}-05", "100", category="FOOD")
    add("mom", "2025-12-20", "5000", category="FOOD")          # 今年還沒有 12 月，不比
    for month in range(1, 12):
        add("mom", f"2026-{month:02d}-05", "150", category="FOOD")
    comparison = report(2026, now=date(2027, 1, 2)).comparison
    assert (comparison.year, comparison.last_month, comparison.total) == (2025, 11, 1100)
    assert comparison.difference == 550 and comparison.top_category == "飲食"


def test_running_year_is_compared_up_to_the_same_day(mom):
    for month in range(1, 7):
        add("mom", f"2025-{month:02d}-01", "100")
    add("mom", "2025-06-20", "999")                              # 去年 6/20，今天才 6/15
    add("mom", "2026-03-01", "500")
    comparison = report(2026).comparison
    assert (comparison.until, comparison.total, comparison.difference) == ("06-15", 600, -100)
    assert "去年同期（2025年1月1日到6月15日）花了NT$600" in text(mom.get("/user/?year=2026"))


# ==================== 給誰用、分類小項 ====================
def test_blank_for_whom_counts_as_whole_family(mom):
    add("mom", "2025-01-01", "100")
    add("mom", "2025-01-02", "50", for_whom="全家")
    add("mom", "2025-01-03", "300", for_whom="小孩")
    add("mom", "2025-01-04", "20", for_whom="阿公")
    assert report(2025).for_whom == [("小孩", 300, 1), ("全家", 150, 2), ("阿公", 20, 1)]


def test_top_ten_sub_categories_and_the_blank_ones(mom):
    for number in range(12):
        add("mom", "2025-02-01", str(100 + number), sub_category=f"小項{number:02d}")
    add("mom", "2025-02-02", "5000", sub_category="菜錢")
    add("mom", "2025-02-03", "1", sub_category="菜錢")
    add("mom", "2025-02-04", "70")
    add("mom", "2025-02-05", "70", sub_category="  ")
    result = report(2025)
    assert len(result.sub_categories) == 10
    assert result.sub_categories[0] == ("菜錢", 5001, 2)
    assert result.sub_categories[-1][0] == "小項03"
    assert result.no_sub_category_count == 2
    page = text(mom.get("/user/?year=2025"))
    assert "分類小項前10名" in page and "另外有2張單據沒有填分類小項" in page


# ==================== 年份選擇、沒有資料 ====================
@pytest.mark.parametrize("text_in, expected", [("2025", 2025), ("115", 2026), (" 2024 ", 2024),
                                               ("abc", None), ("", None), (None, None), ("99999", None)])
def test_parse_year(text_in, expected):
    assert parse_year(text_in) == expected


def test_years_menu_lists_only_years_with_records(mom):
    add("mom", "2024-05-01", "10")
    add("mom", "2026-05-01", "10")
    result = report(2025, now=date(2027, 1, 2))
    assert result.years == [2026, 2025, 2024]                   # 選的年份也放進去，但不會自動加今年 2027
    assert (result.previous_year, result.next_year) == (2024, 2026)
    assert report(2026, now=date(2027, 1, 2)).years == [2026, 2024]
    latest = report(2026, now=date(2027, 1, 2))
    assert latest.next_year is None and latest.previous_year == 2025


def test_year_without_records(mom):
    add("mom", "2024-05-01", "10")
    result = report(2027, now=date(2027, 1, 2))
    assert (result.count, result.total, result.comparison, result.next_year) == (0, 0, None, None)
    assert result.month_to_show == "2027-01"
    page = text(mom.get("/user/?year=2030"))
    assert "2030年還沒有可以計算的單據" in page and "最近一次有紀錄的是2024年" in page
    assert "每個月花了多少" not in page


def test_unknown_year_falls_back_to_this_year(mom):
    add("mom", "2026-05-01", "10")
    assert "今年到目前為止" in text(mom.get("/user/?year=abc"))
    assert report("115").year == 2026


# ==================== 頁面 ====================
def switch(response):
    nav = response.text.split('class="switch period-switch"')[1].split("</nav>")[0]
    return dict(re.findall(r'href="([^"]+)"[^>]*>([^<]+)<', nav)), re.findall(r'aria-current="true">([^<]+)<', nav)


def test_month_and_year_switch(mom):
    add("mom", "2025-09-01", "10")
    links, current = switch(mom.get("/user/?year=2025"))
    assert current == ["每年"] and links["/user/?month=2025-09"] == "每月"
    links, current = switch(mom.get("/user/?month=2025-09"))
    assert current == ["每月"] and links["/user/?year=2025"] == "每年"
    assert "2025年9月" in text(mom.get("/user/?month=2025-09&year=2025"))       # ?month= 照舊是單月


def test_year_page_links(mom):
    add("mom", "2025-09-01", "10", category="FOOD")
    page = mom.get("/user/?year=2025").text
    assert "/user/invoices?start=2025-01-01&amp;end=2025-12-31" in page
    assert "/invoice/export.csv?start=2025-01-01&amp;end=2025-12-31" in page
    assert "/user/?month=2025-09" in page and "/user/?month=2025-02" in page
    assert "category=%E9%A3%B2%E9%A3%9F" in page                                  # 飲食
    viewer = add_user("viewer", "許家", FamilyRole.VIEWER)
    assert "匯出這一年" not in viewer.get("/user/?year=2025").text
    assert "看這一年的單據" in viewer.get("/user/?year=2025").text


def test_person_without_family_sees_own_year():
    solo = add_user("solo")
    assert solo.get("/user/?year=2025").status_code == 200           # 沒有家庭的人直接有自己一個人的家庭
    with app.app_context():
        assert User.query.filter_by(username="solo").one().family_memberships[0].family.name == "solo的家"
    add("solo", "2025-03-01", "42")
    page = text(solo.get("/user/?year=2025"))
    assert "花了NT$42（1張）" in page and "匯出這一年" in page
    assert user_id("solo")
