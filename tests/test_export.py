"""執行方式：python -m pytest tests"""
import csv
import io
import os
import sys
import tempfile
from dataclasses import asdict
from datetime import date
from pathlib import Path

import pytest

# run.py 一載入就會初始化資料庫，因此要先指定測試用的資料庫
os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.database import db
from database.models.family.family import Family
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.payment_card import PaymentCard
from database.models.user import User
from run import app
from services import stats_service
from services.export_service import items_from_qr
from services.invoice_fields import to_iso_date, to_number
from services.qr_service import QRService

app.config["WTF_CSRF_ENABLED"] = False


def qr_invoice(number="AB12345678", items="鮮 奶:2:90:衛生紙:1:199:", total_items="2", total="0000017b"):
    """依財政部格式組出左方 QR 的內容，總金額是十六進位（17b = 379）"""
    head = f"{number}115010612340000000{0}{total}0000000012345678" + "A" * 24
    assert len(head) == 77
    return QRService.to_dict(QRService.reInfo(f"{head}:**********:2:{total_items}:1:{items}"))


@pytest.fixture(autouse=True)
def clean_database(monkeypatch):
    # 日期超過一年會先問，固定今天，測試資料才不會變舊
    monkeypatch.setattr(stats_service, "today", lambda: date(2026, 12, 31))
    with app.app_context():
        for model in (InvoiceRecord, PaymentCard, FamilyMember, Family):
            db.session.query(model).delete()
        db.session.query(User).filter(User.username != "admin").delete()
        db.session.commit()
    yield


def add_user(name, family=None, role=None):
    with app.app_context():
        user = User(username=name, email=f"{name}@example.com")
        db.session.add(user)
        db.session.flush()
        if family:
            record = Family.query.filter_by(name=family).first()
            if not record:
                record = Family(name=family, owner_user_id=user.id)
                db.session.add(record)
                db.session.flush()
            db.session.add(FamilyMember(family_id=record.id, user_id=user.id, nickname=name, family_role=role))
        db.session.commit()
        user_id = user.id
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True
    return client


def save(client, **changes):
    """送出掃描後的表單；沒有另外指定品項時，就是 QR Code 讀到的那些"""
    data = {"單據種類": "invoice", **qr_invoice(), **changes}
    data.setdefault("品項", [asdict(item) for item in items_from_qr(data["77個字元後的資料"])])
    return client.post("/invoice/api/save_invoice", json=data)


def download(client, **conditions):
    """整張表；沒有符合的發票時不會有檔案"""
    response = client.get("/invoice/export.csv", query_string=conditions)
    if response.status_code == 302:
        assert not response.location.startswith("/auth/login")
        return []
    assert response.status_code == 200
    assert response.data.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))


def export(client, part):
    """part 是 invoices（每張發票的第一列）或 items（有品項的列，不含差額）"""
    rows = download(client)
    if part == "items":
        return [row for row in rows if row["品項"] and row["品項"] != "（和總金額的差額）"]
    return list({row["發票編號"]: row for row in reversed(rows)}.values())[::-1]


def test_whole_table_has_every_item_and_counts_each_total_once():
    amy = add_user("amy")
    assert save(amy).status_code == 200
    save(amy, **{"發票號碼": "CD12345678", "推算總金額": "50", "77個字元後的資料": ""})     # 沒有品項
    rows = download(amy)
    assert [(r["發票號碼"], r["發票總金額"], r["品項"], r["小計"], r["分類"]) for r in rows] == [
        ("CD12345678", "50", "", "50", "未分類"),       # 依分類加總時不會漏掉
        ("AB12345678", "379", "鮮 奶", "180", "飲食"), ("AB12345678", "", "衛生紙", "199", "生活用品")]
    assert {(r["日期"], r["月份"], r["記錄人"]) for r in rows} == {("2026-01-06", "2026-01", "amy")}


def test_export_follows_the_chosen_dates_and_conditions():
    mom, kid = add_user("mom", "許家", FamilyRole.PARENT), add_user("kid", "許家", FamilyRole.CHILD)
    for client, number, day in ((mom, "AA00000001", "2026-01-31"), (mom, "AA00000002", "2026-02-01"),
                                (kid, "AA00000003", "2026-02-28"), (kid, "AA00000004", "2026-03-01")):
        assert save(client, 發票號碼=number, 開立日期=day).status_code == 200

    def numbers(**conditions):
        return sorted({row["發票號碼"][-1] for row in download(mom, **conditions)})
    assert numbers() == ["1", "2", "3", "4"]
    assert numbers(start="2026-02-01", end="2026-02-28") == numbers(month="2026-02") == ["2", "3"]
    assert numbers(start="2026-02-28") == ["3", "4"]
    assert numbers(end="2026-01-31", month="", category="", number="") == ["1"]
    assert numbers(number="0003") == ["3"]
    name = mom.get("/invoice/export.csv?month=2026-02").headers["Content-Disposition"]
    assert name.endswith("invoices_2026-02-01_2026-02-28.csv")


def test_export_is_not_limited_to_one_page():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    for n in range(25):
        save(mom, 發票號碼=f"AA{n:08d}")
    assert len(export(mom, "invoices")) == 25


def test_empty_export_explains_itself_instead_of_downloading():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    save(mom)
    response = mom.get("/invoice/export.csv?start=2020-01-01&end=2020-01-31")
    assert response.location == "/user/invoices?start=2020-01-01&end=2020-01-31"
    assert "沒有下載檔案" in mom.get(response.location).get_data(as_text=True)


def test_export_button_is_on_the_invoice_list_only_for_those_who_can_use_it():
    mom, ama = add_user("mom", "許家", FamilyRole.PARENT), add_user("ama", "許家", FamilyRole.VIEWER)
    assert "匯出 CSV" in mom.get("/user/invoices").get_data(as_text=True)
    assert "匯出 CSV" not in ama.get("/user/invoices").get_data(as_text=True)
    assert "匯出 CSV" not in mom.get("/invoice/upload").get_data(as_text=True)


def test_formula_in_item_name_is_exported_as_text():
    amy = add_user("amy")
    evil = '=HYPERLINK("http://x")'
    save(amy, **{"77個字元後的資料": f":**********:1:1:1:{evil.replace(':', '')}:1:10:"})
    assert export(amy, "items")[0]["品項"].startswith("'=")


def test_invoice_with_ten_or_more_items_is_parsed():
    assert qr_invoice(total_items="12")["品項總筆數"] == "12"


def test_same_invoice_is_saved_once():
    amy = add_user("amy")
    save(amy)
    assert save(amy, 發票號碼="AB-12345678").status_code == 409
    assert len(export(amy, "invoices")) == 1


@pytest.mark.parametrize("field", ["單據種類", "開立日期", "推算總金額"])
def test_incomplete_invoice_is_rejected(field):
    amy = add_user("amy")
    assert save(amy, **{field: ""}).status_code == 400
    assert export(amy, "invoices") == []


def test_users_without_a_family_see_only_their_own_invoices():
    amy, bob = add_user("amy"), add_user("bob")
    save(amy)
    assert export(bob, "invoices") == []


def test_family_members_share_an_export_but_other_families_do_not():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    kid = add_user("kid", "許家", FamilyRole.CHILD)
    other = add_user("other", "林家", FamilyRole.PARENT)
    save(kid)
    assert [r["記錄人"] for r in export(mom, "invoices")] == ["kid"]
    assert export(other, "invoices") == []


def test_viewer_can_neither_save_nor_export():
    viewer = add_user("viewer", "許家", FamilyRole.VIEWER)
    assert save(viewer).status_code == 403
    assert viewer.get("/invoice/export.csv").status_code == 403


def test_login_is_required():
    anonymous = app.test_client()
    assert save(anonymous).status_code == 302
    assert anonymous.get("/invoice/export.csv").status_code == 302


def test_parent_can_delete_only_invoices_of_their_own_family():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    other = add_user("other", "林家", FamilyRole.PARENT)
    save(mom)
    invoice_id = export(mom, "invoices")[0]["發票編號"]
    assert other.post(f"/user/invoices/{invoice_id}/delete").status_code == 403
    assert len(export(mom, "invoices")) == 1
    assert mom.post(f"/user/invoices/{invoice_id}/delete").status_code == 302
    assert export(mom, "invoices") == []


def test_pages_open_after_login():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    save(mom)
    for url in ("/user/", "/user/invoices/trash", "/family/members", "/invoice/upload"):
        assert mom.get(url).status_code == 200, url
    amy = add_user("amy")
    assert amy.get("/dashboard/").location == "/start"


@pytest.mark.parametrize("sample, total, first", [
    ("sample_family.webp", "780", {"品項": "青花菜", "數量": 1, "小計": 45, "分類": "飲食"}),
    ("sample_office.webp", "398", {"品項": "美式咖啡", "數量": 2, "小計": 110, "分類": "飲食"})])
def test_landing_page_samples_are_recognized(sample, total, first):
    path = Path(app.static_folder) / "images" / sample
    response = app.test_client().post("/demo/scan", data={"file": (io.BytesIO(path.read_bytes()), sample)})
    data = response.get_json()
    assert (response.status_code, data["推算總金額"], data["開立日期"]) == (200, total, "2026-01-06")
    assert data["品項列表"][0] == first
    assert sum(item["小計"] for item in data["品項列表"]) == int(total)


def test_unreadable_image_gets_a_clear_error():
    amy = add_user("amy")
    response = amy.post("/invoice/scan", data={"file": (io.BytesIO(b"not an image"), "a.jpg")})
    assert response.status_code == 400
    assert response.get_json()["success"] is False


@pytest.mark.parametrize("text, expected", [
    ("1150106", "2026-01-06"), ("20260106", "2026-01-06"), ("2026/1/6", "2026-01-06"),
    ("115年1月6日", "2026-01-06"), ("1151340", None), ("未偵測到", None), (None, None)])
def test_dates(text, expected):
    assert to_iso_date(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("NT$ 3,346", 3346), ("90.0", 90), ("1.5", 1.5), (0, 0), ("未偵測到", None), (None, None)])
def test_numbers(text, expected):
    assert to_number(text) == expected
