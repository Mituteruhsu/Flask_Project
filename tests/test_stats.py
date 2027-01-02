"""花費總覽、常買品項與發票查詢測試。執行方式：python -m pytest tests"""
import re
from datetime import date

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database  # noqa: F401
from test_ledger import edit_invoice
from core.database import db
from database.models.family.family_member import FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.user import User
from database.services.CRUD.services import invoice_service
from services import stats_service
from services.stats_service import InvoiceFilter, month_report, search_invoices, shift_month

TODAY = date(2026, 6, 15)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(stats_service, "today", lambda: TODAY)


@pytest.fixture
def mom():
    return add_user("mom", "許家", FamilyRole.PARENT)


def user_id(name):
    with app.app_context():
        return User.query.filter_by(username=name).one().id


def add(owner, day, total, items="", number=None, deleted=False, **columns):
    """直接寫入資料庫，才能放進舊格式或讀不到的內容。items 例如 '鮮奶:2:90:吐司:1:45'"""
    with app.app_context():
        count = db.session.query(InvoiceRecord).count()
        record = InvoiceRecord(
            invoice_num=number or f"AB{count:08d}", invoice_date=day, total_amount=total, is_deleted=deleted,
            after77_data=f":**********:1:1:1:{items}:" if items else None,
            user_id=User.query.filter_by(username=owner).one().id, **columns)
        db.session.add(record)
        db.session.commit()
        return record.id


def report(month=None, family_of="mom", **options):
    with app.app_context():
        family_id = User.query.filter_by(username=family_of).one().family_memberships[0].family_id
        return month_report(invoice_service.get_family_invoices(family_id), month, **options)


def search(page=1, family_of="mom", **args):
    from werkzeug.datastructures import MultiDict
    with app.app_context():
        family_id = User.query.filter_by(username=family_of).one().family_memberships[0].family_id
        result = search_invoices(invoice_service.get_family_invoices(family_id),
                                 InvoiceFilter.from_args(MultiDict(args)), page)
        return result, [entry.invoice.invoice_num for entry, _ in result.rows]


def text(response):
    """畫面上的文字，去掉標籤與空白"""
    assert response.status_code == 200
    body = response.get_data(as_text=True).split("<main", 1)[1]
    return re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", body))


# ==================== 分類金額 ====================
@pytest.mark.parametrize("total, items, expected", [
    ("225", "鮮奶:2:90:吐司:1:45", {"飲食": 225}),
    ("379", "鮮奶:2:90:衛生紙:1:199", {"飲食": 180, "生活用品": 199}),
    ("300", "", {"未分類": 300}),                                              # 沒有品項
    ("300", "鮮奶:1:90", {"飲食": 90, "未分類": 210}),                          # 品項不完整
    ("300", "鮮奶:1:不明", {"未分類": 300}),                                    # 沒有單價
    ("80", "鮮奶:1:90", {"飲食": 90, "折扣與差額": -10}),                       # 整張折扣
    ("80", "鮮奶:1:90:折價券:1:-10", {"飲食": 90, "折扣與差額": -10}),
    ("881", "95無鉛汽油:30.5:28.9", {"交通": 881}),                             # 四捨五入
    ("NT$ 1,250", "鮮奶:1:1250", {"飲食": 1250}),
    ("0", "", {}),
])
def test_categories_add_up_to_the_invoice_total(mom, total, items, expected):
    add("mom", "2026-06-01", total, items)
    result = report()
    assert dict(result.categories) == expected
    assert sum(expected.values()) == result.total


def test_discount_does_not_hide_uncategorized_spending(mom):
    add("mom", "2026-06-01", "80", "鮮奶:1:90")
    add("mom", "2026-06-02", "10")
    assert report().categories == [("飲食", 90), ("未分類", 10), ("折扣與差額", -10)]
    page = text(mom.get("/user/"))
    assert "折扣與差額−NT$10合計NT$90" in page


def test_every_part_of_the_report_shows_the_same_total(mom):
    add_user("kid", "許家", FamilyRole.CHILD)
    add("mom", "2026-06-01", "379", "鮮奶:2:90:衛生紙:1:199")
    add("mom", "2026-06-02", "95.5", "鮮奶:1:120")
    add("kid", "1150603", "300", document_kind="receipt")
    result = report()
    assert result.total == 774.5
    for parts in (result.categories, result.payers):
        assert sum(amount for _, amount in parts) == result.total
    assert result.trend[-1] == ("2026-06", result.total)
    assert result.payers == [(user_id("mom"), 474.5), (user_id("kid"), 300)]
    assert result.kinds == [("invoice", 474.5, 2), ("receipt", 300, 1)]
    page = text(mom.get("/user/"))
    assert "momNT$474.5kidNT$300合計NT$774.5" in page
    assert "發票2張NT$474.5收據1張NT$300合計NT$774.5" in page


# ==================== 哪些發票算進來 ====================
def test_only_existing_invoices_of_this_family_are_counted(mom):
    other = add_user("other", "林家", FamilyRole.PARENT)
    add("mom", "2026-06-01", "100", "鮮奶:1:100")
    add("mom", "2026-06-02", "777", "吐司:1:777", number="ZZ00000001", deleted=True)
    add("other", "2026-06-03", "888", "蛋糕:1:888", number="ZZ00000002")
    result = report()
    assert (result.total, result.trend[-1][1], [item.name for item in result.items]) == (100, 100, ["鮮奶"])
    assert search()[0].count == 1
    for url in ("/user/", "/user/?view=items", "/user/invoices", f"/user/invoices?member={user_id('other')}"):
        page = text(mom.get(url))
        for hidden in ("ZZ0000", "777", "888", "蛋糕", "吐司"):
            assert hidden not in page, (url, hidden)
    assert "888" in text(other.get("/user/"))


def test_month_boundaries_and_date_formats(mom):
    for day, total in (("2026-05-31", "1"), ("1150601", "10"), ("115/6/30", "100"), ("2026-07-01", "1000")):
        add("mom", day, total)
    assert [report(month).total for month in ("2026-05", "2026-06", "2026-07")] == [1, 110, 1000]
    assert report("115/6").month == "2026-06"


def test_unreadable_invoices_are_reported(mom):
    add("mom", "2026-06-01", "100")
    add("mom", "未偵測到", "200", number="CC00000001")
    add("mom", "2026-06-02", "看不清楚", number="CC00000002")
    add("mom", "2026-05-02", None)
    result = report()
    assert (result.total, result.count, result.undated_count, result.unpriced_count) == (100, 1, 1, 1)
    page = text(mom.get("/user/"))
    assert "這個月有1張單據的金額讀不到" in page and "有1張單據的日期讀不到" in page
    found, numbers = search(unreadable="1")
    assert found.count == 3 and {"CC00000001", "CC00000002"} <= set(numbers)
    assert "讀不到（未偵測到）" in text(mom.get("/user/invoices?unreadable=1"))


# ==================== 摘要與比較 ====================
def test_running_month_is_compared_with_the_same_days(mom):
    add("mom", "2026-05-15", "100", "鮮奶:1:100")
    add("mom", "2026-05-16", "5000", "鮮奶:1:5000")
    add("mom", "2026-06-03", "250", "鮮奶:1:150:公車:1:100")
    comparison = report().comparison
    assert (comparison.until, comparison.total, comparison.difference) == (15, 100, 150)
    page = text(mom.get("/user/"))
    assert "這個月到目前為止，家裡花了NT$250。比上個月同期多NT$150，變化最多的是交通，多NT$100。" in page
    assert "這個月還沒過完，所以只和上個月1日到15日比（當時花了NT$100）" in page
    assert "只計算已經存進來的1張單據，沒有存進來的花費不包含在內" in page


def test_comparison_covers_invoices_dated_after_today(mom):
    add("mom", "2026-05-20", "100")
    add("mom", "2026-06-20", "300")
    comparison = report().comparison
    assert (comparison.until, comparison.difference) == (20, 200)


def test_finished_month_is_compared_with_the_whole_previous_month(mom):
    add("mom", "2026-04-30", "500", "鮮奶:1:500")
    add("mom", "2026-05-31", "200", "鮮奶:1:200")
    comparison = report("2026-05").comparison
    assert (comparison.month, comparison.until, comparison.difference) == ("2026-04", None, -300)
    page = text(mom.get("/user/?month=2026-05"))
    assert "2026年5月，家裡花了NT$200。比前一個月少NT$300，變化最多的是飲食，少NT$300。" in page
    assert "這個月還沒過完" not in page


def test_no_comparison_without_earlier_records(mom):
    add("mom", "2026-05-20", "100")      # 上個月有紀錄，但不在同期內
    add("mom", "2026-06-01", "300")
    assert report().comparison is None
    assert "上個月同期沒有紀錄，所以還不能比較" in text(mom.get("/user/"))


def test_uncategorized_spending_is_not_named_as_the_biggest_change(mom):
    add("mom", "2026-05-01", "100")
    add("mom", "2026-06-01", "900")
    assert report().comparison.top_category is None
    assert "變化最多" not in text(mom.get("/user/"))


# ==================== 月份切換與趨勢 ====================
def test_trend_covers_six_months_across_a_year(mom):
    add("mom", "2025-12-31", "50")
    add("mom", "2026-02-01", "70")
    assert report(now=date(2026, 3, 1)).trend == [
        ("2025-10", 0), ("2025-11", 0), ("2025-12", 50), ("2026-01", 0), ("2026-02", 70), ("2026-03", 0)]
    # 更早的月份：改成到那個月為止
    assert report("2025-08", now=date(2026, 3, 1)).trend[-1][0] == "2025-08"
    # 選 6 個月內的月份時，趨勢圖不移動
    assert report("2026-01", now=date(2026, 3, 1)).trend[-1][0] == "2026-03"


def test_months_can_be_browsed_within_the_records(mom):
    add("mom", "2026-04-01", "50")
    result = report("2026-04")
    assert (result.previous_month, result.next_month) == (None, "2026-05")
    assert (report().previous_month, report().next_month) == ("2026-05", None)
    assert [shift_month("2026-01", -1), shift_month("2025-12", 1)] == ["2025-12", "2026-01"]


@pytest.mark.parametrize("month", ["abc", "2026-13", "", "0000-00"])
def test_unknown_month_falls_back_to_this_month(mom, month):
    assert "2026年6月還沒有" in text(mom.get(f"/user/?month={month}"))


@pytest.mark.parametrize("view, empty", [
    ("spending", "這個月還沒有花費可以分類"), ("items", "存進有品項的單據後")])
def test_empty_month_points_to_the_latest_records(mom, view, empty):
    page = text(mom.get(f"/user/?view={view}"))
    assert "存進第一張單據後" in page and empty in page and "新增單據" in page
    add("mom", "2026-04-01", "50")
    response = mom.get(f"/user/?view={view}")
    assert "最近一次有紀錄的是2026年4月" in text(response) and empty in text(response)
    assert f"month=2026-04&amp;view={view}" in response.text


def test_viewer_is_not_invited_to_scan():
    viewer = add_user("viewer", "許家", FamilyRole.VIEWER)
    assert ">新增單據<" not in viewer.get("/user/").text


# ==================== 兩種分析的切換 ====================
SPENDING, ITEMS = "各分類花了多少", "常買的東西"


def current_view(response):
    switch = response.text.split('class="switch"')[1].split("</nav>")[0]
    return re.findall(r'aria-current="true">([^<]+)<', switch)


def test_default_view_is_spending(mom):
    response = mom.get("/user/")
    assert current_view(response) == ["錢花在哪裡"]
    page = text(response)
    assert SPENDING in page and "6個月的變化" in page and ITEMS not in page


def test_items_view_shows_only_items_and_keeps_the_summary(mom):
    add("mom", "2026-06-01", "90", "鮮奶:1:90")
    response = mom.get("/user/?view=items")
    assert current_view(response) == ["常買哪些東西"]
    page = text(response)
    assert ITEMS in page and "家裡花了NT$90" in page
    assert SPENDING not in page and "6個月的變化" not in page and "誰付了多少" not in page


def test_changing_month_keeps_the_view(mom):
    add("mom", "2026-05-01", "90", "鮮奶:1:90")
    page = mom.get("/user/?view=items").text
    assert "/user/?month=2026-05&amp;view=items" in page
    assert '<input type="hidden" name="view" value="items">' in page
    assert current_view(mom.get("/user/?month=2026-05&view=items")) == ["常買哪些東西"]


def test_last_view_is_remembered(mom):
    mom.get("/user/?view=items")
    assert current_view(mom.get("/user/")) == ["常買哪些東西"]
    mom.get("/user/?view=spending")
    assert current_view(mom.get("/user/")) == ["錢花在哪裡"]


def test_unknown_view_falls_back_to_the_default(mom):
    mom.get("/user/?view=items")
    assert current_view(mom.get("/user/?view=budget")) == ["錢花在哪裡"]
    assert current_view(mom.get("/user/")) == ["常買哪些東西"]       # 看不懂的值不會蓋掉記住的選擇


# ==================== 常買的東西 ====================
def test_items_are_ranked_by_number_of_purchases(mom):
    add("mom", "2026-06-01", "280", "鮮奶 :2:90:鮮奶:1:100")       # 同一張發票算一次，前後空白不影響
    add("mom", "2026-06-02", "990", "鮮奶:1:90:蛋糕:1:900")
    add("mom", "2026-06-03", "50", "鮮奶936ml:1:60:折價券:1:-10")
    add("mom", "2026-06-04", "70")
    add("mom", "2026-05-04", "70", "蛋糕:1:70")
    result = report()
    assert [(i.name, i.times, i.quantity, i.amount) for i in result.items] == [
        ("鮮奶", 2, 4, 370), ("蛋糕", 1, 1, 900), ("鮮奶936ml", 1, 1, 60)]
    assert result.itemless_count == 1
    page = text(mom.get("/user/?view=items"))
    assert "鮮奶2次4NT$370" in page
    assert "這個月有1張單據沒有品項，沒有列進來" in page


def test_items_without_a_price_are_marked(mom):
    add("mom", "2026-06-01", "90", "鮮奶:1:不明")
    assert "有幾次沒讀到數量或單價" in text(mom.get("/user/?view=items"))


def test_items_view_explains_when_no_invoice_has_items(mom):
    add("mom", "2026-06-01", "90")
    assert "這個月的單據都沒有品項" in text(mom.get("/user/?view=items"))


# ==================== 查詢發票 ====================
def test_filters(mom):
    add_user("kid", "許家", FamilyRole.CHILD)
    add("mom", "2026-05-31", "379", "鮮奶:2:90:衛生紙:1:199", number="AA11112222")
    add("kid", "1150601", "50", "鮮奶:1:50", number="BB11113333")
    add("mom", "2026-06-30", "300", number="CC44445555")
    add("mom", None, "20", number="DD00000000")
    expected = {
        (): ["CC44445555", "BB11113333", "AA11112222", "DD00000000"],       # 日期新到舊，讀不到的在最後
        (("month", "2026-06"),): ["CC44445555", "BB11113333"],
        (("start", "2026-05-31"), ("end", "2026-06-01")): ["BB11113333", "AA11112222"],
        (("start", "2026-06-01"), ("end", "2026-05-31")): ["BB11113333", "AA11112222"],
        (("start", "2026-06-02"),): ["CC44445555"],
        (("category", "飲食"),): ["BB11113333", "AA11112222"],
        (("category", "未分類"),): ["CC44445555", "DD00000000"],
        (("member", str(user_id("kid"))),): ["BB11113333"],
        (("number", "bb-1111"),): ["BB11113333"],
        (("number", "1111"), ("category", "生活用品")): ["AA11112222"],
        (("number", "99999999"),): [],
        (("category", "不存在"), ("start", "abc"), ("member", "x")): ["CC44445555", "BB11113333", "AA11112222", "DD00000000"],
    }
    for conditions, numbers in expected.items():
        assert search(**dict(conditions))[1] == numbers, conditions
    assert search(month="2026-06")[0].left_out_count == 1
    assert "另外有1張的日期或金額讀不到" in text(mom.get("/user/invoices?month=2026-06"))
    assert "沒有符合條件的單據" in text(mom.get("/user/invoices?number=99999999"))


def test_category_amount_in_the_list_matches_the_report(mom):
    add("mom", "2026-06-01", "379", "鮮奶:2:90:衛生紙:1:199")
    add("mom", "2026-06-02", "50", "吐司:1:50")
    found, _ = search(month="2026-06", category="飲食")
    assert found.category_total == dict(report().categories)["飲食"] == 230
    assert "找到2張單據，合計NT$429，其中飲食NT$230" in text(mom.get("/user/invoices?month=2026-06&category=飲食"))


def test_every_invoice_can_be_reached_by_paging(mom):
    for index in range(45):
        add("mom", "2026-06-01", "1", number=f"PG{index:08d}")
    pages = [search(page)[1] for page in (1, 2, 3)]
    assert [len(page) for page in pages] == [20, 20, 5]
    assert len({number for page in pages for number in page}) == 45
    for page, shown in (("0", "第1頁"), ("99", "第3頁"), ("abc", "第1頁")):
        assert shown in text(mom.get(f"/user/invoices?page={page}"))
    second = mom.get("/user/invoices?page=2&month=2026-06&number=PG").text
    assert "page=3&amp;start=2026-06-01&amp;end=2026-06-30&amp;number=PG" in second     # 換頁保留條件
    assert "找到45張單據，合計NT$45" in text(mom.get("/user/invoices?page=2"))


# ==================== 權限與返回 ====================
@pytest.mark.parametrize("role, own, others", [
    (FamilyRole.PARENT, True, True), (FamilyRole.CHILD, True, False), (FamilyRole.VIEWER, True, False)])
def test_list_offers_only_permitted_changes(mom, role, own, others):
    actor = add_user("actor", "許家", role)
    ids = {"actor": add("actor", "2026-06-01", "1"), "mom": add("mom", "2026-06-01", "2")}
    page = actor.get("/user/invoices?manage=1").text          # 列表平常不放按鈕，按「整理」才有
    for name, allowed in (("actor", own), ("mom", others)):
        assert (f"/user/invoices/{ids[name]}/edit" in page) is allowed
        assert (f"/user/invoices/{ids[name]}/delete" in page) is allowed


def test_list_needs_login_and_gives_a_family_of_your_own():
    assert add_user("amy").get("/user/invoices").status_code == 200
    with app.app_context():
        [membership] = User.query.filter_by(username="amy").one().family_memberships
        assert (membership.family.name, membership.family_role) == ("amy的家", FamilyRole.PARENT)
    assert app.test_client().get("/user/invoices").location.startswith("/auth/login")


def test_editing_and_deleting_return_to_the_filtered_list(mom):
    record = add("mom", "2026-06-01", "10", number="AB12345678")
    back = "/user/invoices?month=2026-06&page=2"
    assert edit_invoice(mom, record, back, 推算總金額=20).get_json()["redirect"] == back
    assert edit_invoice(mom, record, "//evil.example/", 推算總金額=21).get_json()["redirect"] == "/user/"
    assert mom.post(f"/user/invoices/{record}/delete", data={"next": "//evil.example/"}).location == "/user/"
    record = add("mom", "2026-06-01", "10")
    assert mom.post(f"/user/invoices/{record}/delete", data={"next": back}).location == back


# ==================== 全部單據的篩選與列表名稱 ====================
def test_whole_month_shows_in_the_month_menu_and_other_conditions_are_counted(mom):
    from werkzeug.datastructures import MultiDict
    criteria = InvoiceFilter.from_args(MultiDict({"month": "2026-02", "kind": "receipt"}))
    assert criteria.whole_month == "2026-02" and criteria.extra_count == 1
    criteria = InvoiceFilter.from_args(MultiDict({"start": "2026-02-01", "end": "2026-02-27"}))
    assert criteria.whole_month is None and criteria.extra_count == 2
    add("mom", "2026-02-10", "100")                                   # 月份選單只列有單據的月份
    page = mom.get("/user/invoices?month=2026-02").text
    assert '<option value="2026-02" selected>' in page and "<details class=\"more-filters\">" in page
    assert "<details class=\"more-filters\" open>" in mom.get("/user/invoices?category=飲食").text


def test_list_names_a_receipt_by_its_shop_or_items(mom):
    add("mom", "2026-06-01", "225", "鮮奶:2:90:吐司:1:45", number="AB12345678")
    add("mom", "2026-06-02", "80", number="NA", shop_name="巷口麵店", document_kind="receipt")
    page = text(mom.get("/user/invoices"))
    assert "鮮奶等2項發票AB12345678" in page and "巷口麵店收據" in page and "收據NA" not in page


def test_read_only_family_is_told_once_and_does_not_see_the_trash(mom):
    viewer = add_user("grandma", "許家", FamilyRole.VIEWER)
    add("mom", "2026-06-01", "100")
    page = viewer.get("/user/invoices").text
    assert "你是唯讀家人" in page and "只能查看" not in page and "/user/invoices/trash" not in page
    kid = add_user("kid", "許家", FamilyRole.CHILD)
    add("kid", "2026-06-02", "50")
    assert "只能查看" not in kid.get("/user/invoices").text                   # 平常整列點進明細，不寫「只能查看」
    assert "只能查看" in kid.get("/user/invoices?manage=1").text              # 整理中，別人存的那列說明為什麼沒有按鈕
