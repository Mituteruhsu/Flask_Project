"""付款方式「自動扣繳」與繳費週期（固定帳單）。內容皆為虛構。執行方式：python -m pytest tests"""
import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, download  # noqa: F401
from test_admin_tables import admin, clean_admin_tables  # noqa: F401
from test_ledger import edit_invoice, form_content
from test_records import keep
from test_sheet_import import one
from test_stats import add, report, search, text
from core.database import db
from database.models.family.family_member import FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.user import User
from database.services.CRUD.services import invoice_service
from services import admin_tables, record_form, sheet_import
from services.payment import AUTO_DEBIT, BILLING_CYCLES, METHODS, TRANSFER, read_payment
from services.stats_service import fixed_costs, read_invoices, year_report


@pytest.fixture
def mom():
    return add_user("mom", "許家", FamilyRole.PARENT)


def stored(record_id):
    with app.app_context():
        record = db.session.get(InvoiceRecord, int(record_id))
        return record.payment_method, record.billing_cycle


def record_id(response):
    return response.get_json()["detail_url"].rsplit("/", 1)[1]


def family_year(year, family_of="mom"):
    with app.app_context():
        family_id = User.query.filter_by(username=family_of).one().family_memberships[0].family_id
        return year_report(invoice_service.get_family_invoices(family_id), year)


# ==================== 付款方式 ====================
def test_auto_debit_is_a_method_and_transfer_keeps_its_stored_value(mom):
    assert AUTO_DEBIT == "自動扣繳" and TRANSFER == "轉帳" and {AUTO_DEBIT, TRANSFER} <= set(METHODS)
    page = mom.get("/invoice/upload").text
    assert '<option value="轉帳">轉帳（自己轉）</option>' in page
    assert '<option value="自動扣繳">自動扣繳（銀行代扣）</option>' in page
    assert stored(record_id(keep(mom, 付款方式="自動扣繳"))) == ("自動扣繳", None)
    assert stored(record_id(keep(mom, day="2026-01-07", 付款方式="轉帳"))) == ("轉帳", None)


def test_receipt_text_can_say_auto_debit():
    assert read_payment("自動扣款 1,234")["方式"] == AUTO_DEBIT
    assert read_payment("轉帳 500")["方式"] == TRANSFER


def test_sheet_monthly_auto_debit_becomes_auto_debit_without_guessing_a_cycle():
    assert sheet_import.read_payment_text("自動扣款-月繳") == (AUTO_DEBIT, None)
    assert sheet_import.read_payment_text("某地農會代收款轉帳") == (TRANSFER, None)     # 等使用者決定
    plan = one("2026/03/09 08:10:36,2026/03/03,NA,住(租金/房貸),水電,自動扣款-月繳,虛構水費, $ 500.00 ,,,")
    [(_, record)] = plan.ready
    assert record["payment_method"] == AUTO_DEBIT and "billing_cycle" not in record


# ==================== 表單 ====================
def test_cycle_is_a_nullable_short_column():
    column = InvoiceRecord.__table__.c.billing_cycle
    assert column.nullable and column.type.length == 10
    assert max(map(len, BILLING_CYCLES)) <= 10


@pytest.mark.parametrize("value, expected", [
    (None, None), ("", None), ("monthly", "monthly"), ("bimonthly", "bimonthly"),
    ("quarterly", "quarterly"), ("halfyear", "halfyear"), ("yearly", "yearly"),
])
def test_cycle_choices_are_accepted(value, expected):
    data = {"單據種類": "receipt", "開立日期": "2026-01-06", "推算總金額": 100, "繳費週期": value}
    assert record_form.parse_record(data)["billing_cycle"] == expected


@pytest.mark.parametrize("value", ["weekly", "每月", "MONTHLY", 1, ["monthly"], {"a": 1}, True])
def test_other_cycles_are_refused(value):
    data = {"單據種類": "receipt", "開立日期": "2026-01-06", "推算總金額": 100, "繳費週期": value}
    with pytest.raises(record_form.RecordError, match="繳費週期不正確"):
        record_form.parse_record(data)


def test_cycle_can_be_chosen_for_any_payment_method_saved_edited_and_cleared(mom):
    page = mom.get("/invoice/upload").text
    assert 'data-field="繳費週期"' in page and '<option value="">不是固定帳單</option>' in page
    assert all(f'<option value="{key}">{label}</option>' in page for key, (label, _) in BILLING_CYCLES.items())

    refused = keep(mom, 繳費週期="weekly")
    assert refused.status_code == 400 and "繳費週期不正確" in refused.get_json()["message"]
    card = record_id(keep(mom, 付款方式="信用卡", 繳費週期="yearly"))
    assert stored(card) == ("信用卡", "yearly")

    bill = record_id(keep(mom, day="2026-01-07", 付款方式="自動扣繳", 繳費週期="bimonthly"))
    assert form_content(mom.get(f"/user/invoices/{bill}/edit"))["繳費週期"] == "bimonthly"
    assert edit_invoice(mom, bill, 繳費週期="quarterly").status_code == 200
    assert stored(bill) == ("自動扣繳", "quarterly")
    assert edit_invoice(mom, bill, 繳費週期="").status_code == 200
    assert stored(bill) == ("自動扣繳", None)
    assert edit_invoice(mom, bill, 繳費週期="daily").status_code == 400
    assert form_content(mom.get(f"/user/invoices/{bill}/edit"))["繳費週期"] is None


# ==================== 顯示、匯出、查詢 ====================
def test_cycle_shows_on_the_detail_page_list_csv_and_search(mom):
    bill = record_id(keep(mom, day="2026-12-01", 店名="虛構電信", 付款方式="自動扣繳", 繳費週期="quarterly"))
    keep(mom, day="2026-12-02", 店名="麵店", 付款方式="現金")
    assert "付款方式自動扣繳繳費週期每季（固定帳單）" in text(mom.get(f"/invoice/{bill}"))
    assert "繳費週期" not in text(mom.get(f"/invoice/{int(bill) + 1}"))
    page = text(mom.get("/user/invoices?month=2026-12"))
    assert "自動扣繳・每季繳" in page and "現金・" not in page
    assert sorted((row["店名"], row["繳費週期"]) for row in download(mom)) == [("虛構電信", "每季"), ("麵店", "")]
    found, _ = search(number="每季")
    assert found.count == 1
    assert "找到1張單據" in text(mom.get("/user/invoices?number=每季"))


def test_admin_table_view_labels_and_checks_the_cycle(admin):  # noqa: F811
    assert admin_tables.COLUMN_LABELS["billing_cycle"] == "繳費週期"
    assert "billing_cycle" in admin_tables.POLICIES["invoice_records"].edit
    add_user("amy")
    pk = add("amy", "2026-01-06", "100")
    page = admin.get(f"/admin/db/invoice_records/{pk}/edit").text
    assert 'name="billing_cycle"' in page and "每兩個月" in page
    data = {"document_kind": "receipt", "invoice_num": "NA", "invoice_date": "2026-01-06", "total_amount": "100",
            "category": "", "tags": "", "items_json": "[]"}
    assert admin.post(f"/admin/db/invoice_records/{pk}/edit", data={**data, "billing_cycle": "weekly"}).status_code == 200
    assert admin.post(f"/admin/db/invoice_records/{pk}/edit", data={**data, "billing_cycle": "yearly"}).status_code == 302
    assert stored(pk)[1] == "yearly"
    assert admin.post(f"/admin/db/invoice_records/{pk}/edit", data={**data, "billing_cycle": ""}).status_code == 302
    assert stored(pk)[1] is None


# ==================== 固定支出 ====================
class Bill:
    def __init__(self, day, total, cycle, sub=None, shop=None, number=0):
        self.id, self.invoice_date, self.total_amount, self.billing_cycle = number, day, total, cycle
        self.sub_category, self.shop_name = sub, shop
        self.items_json, self.after77_data, self.category = "[]", None, None


def bills(*rows):
    return read_invoices([Bill(*row, number=position) for position, row in enumerate(rows)])


def test_fixed_costs_use_the_latest_period_divided_by_its_months():
    entries = bills(
        ("2026-01-05", "1200", "bimonthly", "電費"), ("2026-03-05", "1500", "bimonthly", "電費"),
        ("2026-04-10", "900", "bimonthly", "電費"),               # 兩個電號：3、4 月是同一期
        ("2026-03-20", "666", "quarterly", "電視網路"),
        ("2026-06-20", "666", "quarterly", "電視網路"), ("2026-06-21", "666", "quarterly", "電視網路"),
        ("2026-02-01", "12000", "yearly", None, "虛構保險"),        # 沒有小項就用店名
        ("2026-04-01", "300", None, "電費"),                       # 沒有選週期的不算
        ("2026-05-01", "499", "monthly", "電信"), ("2026-06-01", "-50", "monthly", "電信"),   # 最近一期是退款
    )
    fixed = fixed_costs(entries, "2026-01-01", "2026-06-30")
    summary = [(bill.name, bill.cycle_label, bill.amount, bill.count, bill.monthly) for bill in fixed.bills]
    assert summary == [
        ("電費", "每兩個月", 2400, 2, 1200),
        ("虛構保險", "每年", 12000, 1, 1000),
        ("電視網路", "每季", 1332, 2, 444),
        ("電信", "每月", -50, 1, -50),
    ]
    assert fixed.monthly_total == 2594
    assert fixed_costs(entries, "2026-07-01", "2026-12-31") is None


def test_same_name_with_two_cycles_are_two_bills_and_unnamed_bills_still_count():
    fixed = fixed_costs(bills(("2026-01-01", "600", "monthly", "保險"), ("2026-01-02", "6000", "halfyear", "保險"),
                              ("2026-01-03", "120", "monthly")), "2026-01-01", "2026-12-31")
    assert [(bill.name, bill.cycle, bill.monthly) for bill in fixed.bills] == [
        ("保險", "halfyear", 1000), ("保險", "monthly", 600), ("沒有名稱的帳單", "monthly", 120)]


def test_month_and_year_pages_show_the_fixed_costs_card_only_when_a_record_has_a_cycle(mom):
    keep(mom, day="2026-12-03", total=800)
    assert report("2026-12").fixed is None and family_year(2026).fixed is None
    assert "固定支出" not in text(mom.get("/user/?month=2026-12&view=spending"))
    assert "固定支出" not in text(mom.get("/user/?year=2026"))

    keep(mom, day="2026-11-05", total=1800, 細項="水費", 付款方式="自動扣繳", 繳費週期="bimonthly")
    keep(mom, day="2026-12-01", total=2400, 細項="虛構保險", 付款方式="現金", 繳費週期="yearly")
    month = report("2026-12")
    assert month.total == 3200                                     # 實際花費仍算在繳費的月份
    assert month.fixed.monthly_total == 1100 and month.fixed.start == "2026-01-01" and month.fixed.end == "2026-12-31"
    page = text(mom.get("/user/?month=2026-12&view=spending"))
    assert "固定支出平均每月" in page
    assert "水費每兩個月繳，最近一期NT$1,800NT$900" in page and "虛構保險每年繳，最近一期NT$2,400NT$200" in page
    assert "合計NT$1,100" in page and "看的是2026年1月到2026年12月的單據" in page
    html = mom.get("/user/?month=2026-12&view=spending").text
    assert "number=%E6%B0%B4%E8%B2%BB" in html and "start=2026-01-01" in html and "end=2026-12-31" in html
    assert "固定支出" in text(mom.get("/user/?year=2026")) and family_year(2026).fixed.monthly_total == 1100
    assert report("2028-01").fixed is None                          # 超過 12 個月沒繳，當作已經停了
    assert family_year(2025).fixed is None


def test_imported_utilities_become_bimonthly_auto_debit_and_cable_stays_transfer(mom):
    from database.data_migrations import IMPORT_METHOD, imported_utilities_to_auto_debit
    with app.app_context():
        user_id = db.session.query(User.id).filter_by(username="mom").scalar()
        def record(sub, method=IMPORT_METHOD, payment=TRANSFER):
            row = InvoiceRecord(user_id=user_id, invoice_num="NA", invoice_date="2026-03-01", total_amount="900",
                                method=method, payment_method=payment, category="HOUSING", sub_category=sub,
                                items_json="[]")
            db.session.add(row)
            return row
        rows = [record("水電"), record("瓦斯"), record("電視網路"), record("水電", method="手動"),
                record("水電", payment="現金")]
        db.session.commit()
        ids = [row.id for row in rows]
        imported_utilities_to_auto_debit()
        db.session.commit()
        result = [(r.payment_method, r.billing_cycle) for r in (db.session.get(InvoiceRecord, i) for i in ids)]
    assert result == [(AUTO_DEBIT, "bimonthly"), (AUTO_DEBIT, "bimonthly"), (TRANSFER, None),
                      (TRANSFER, None), ("現金", None)]
