"""執行方式：python -m pytest tests"""
import csv
import io
import os
import sys
import tempfile
from pathlib import Path

import pytest

# run.py 一載入就會初始化資料庫，因此要先指定測試用的資料庫
os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.database import db
from database.models.family.family import Family
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.user import User
from run import app
from services.invoice_fields import to_iso_date, to_number
from services.qr_service import QRService

app.config["WTF_CSRF_ENABLED"] = False


def qr_invoice(number="AB12345678", items="鮮 奶:2:90:衛生紙:1:199:", total_items="2", total="0000017b"):
    """依財政部格式組出左方 QR 的內容，總金額是十六進位（17b = 379）"""
    head = f"{number}115010612340000000{0}{total}0000000012345678" + "A" * 24
    assert len(head) == 77
    return QRService.to_dict(QRService.reInfo(f"{head}:**********:2:{total_items}:1:{items}"))


@pytest.fixture(autouse=True)
def clean_database():
    with app.app_context():
        for model in (InvoiceRecord, FamilyMember, Family):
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
    return client.post("/invoice/api/save_invoice", json={**qr_invoice(), **changes})


def export(client, table):
    response = client.get(f"/invoice/export/{table}.csv")
    assert response.status_code == 200
    assert response.data.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))


def test_invoice_table_has_one_row_per_invoice():
    amy = add_user("amy")
    assert save(amy).status_code == 200
    [row] = export(amy, "invoices")
    assert (row["發票號碼"], row["日期"], row["月份"]) == ("AB12345678", "2026-01-06", "2026-01")
    assert (row["總金額"], row["已取得品項金額"], row["記錄人"]) == ("379", "379", "amy")


def test_item_table_classifies_each_item():
    amy = add_user("amy")
    save(amy)
    rows = export(amy, "items")
    assert [(r["品項"], r["數量"], r["單價"], r["小計"]) for r in rows] == [
        ("鮮 奶", "2", "90", "180"), ("衛生紙", "1", "199", "199")]
    assert rows[1]["分類"] == "生活用品"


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


@pytest.mark.parametrize("field", ["發票號碼", "開立日期", "推算總金額"])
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
    assert viewer.get("/invoice/export/invoices.csv").status_code == 403


def test_login_is_required():
    anonymous = app.test_client()
    assert save(anonymous).status_code == 302
    assert anonymous.get("/invoice/export/invoices.csv").status_code == 302


def test_parent_can_delete_only_invoices_of_their_own_family():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    other = add_user("other", "林家", FamilyRole.PARENT)
    save(mom)
    invoice_id = export(mom, "invoices")[0]["編號"]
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
    assert amy.get("/dashboard/").location == "/invoice/upload"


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
