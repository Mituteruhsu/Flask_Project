"""
資料搬移：資料表結構改好以後（database/sync.py），把舊資料搬到新欄位。
每一支都有名稱，跑完會記在 data_migrations 資料表，之後啟動不會再跑；失敗時整支還原，下次啟動再試。
"""
import json

from sqlalchemy.exc import SQLAlchemyError

from core.database import db
from database.models.data_migration import DataMigration
from database.models.invoice import InvoiceRecord
from services.invoice_fields import to_number

IMPORT_METHOD = "試算表匯入"      # 和 services/sheet_import.IMPORT_METHOD 相同


def imported_sub_items_to_sub_category():
    """
    2027-01 第一版匯入把試算表的「分類小項」存成一個品項（數量 1、單價等於總金額）。
    改成存在 sub_category，分類放回整張，品項清空，編輯頁才看得到、改得到。
    """
    for invoice in db.session.scalars(db.select(InvoiceRecord).where(
            InvoiceRecord.method == IMPORT_METHOD, InvoiceRecord.sub_category.is_(None))):
        try:
            items = json.loads(invoice.items_json or "[]")
        except ValueError:
            continue
        if len(items) != 1:
            continue
        [item] = items
        if item.get("quantity") != 1 or to_number(item.get("price")) != to_number(invoice.total_amount):
            continue
        invoice.sub_category = str(item.get("name") or "")[:40] or None
        invoice.category = item.get("category") or invoice.category
        invoice.items_json = "[]"


def solo_family_for_everyone():
    """
    2027-01 起每個人一開始就是自己一個人的家庭。還沒有家庭的人補一個，
    還沒記在任何家庭的單據記進去，就能新增、查找、修改自己的單據；在以前家庭存的不動
    """
    from database.models.family.family_member import FamilyMember
    from database.models.user import User
    from database.services.CRUD.services import family_service

    has_member = db.select(FamilyMember.user_id)
    for user in db.session.scalars(db.select(User).where(User.is_deleted.is_(False), User.id.not_in(has_member))).all():
        family_service.ensure_solo(user, commit=False)


def imported_utilities_to_auto_debit():
    """
    2027-01 使用者決定：試算表匯入的水電、瓦斯（原本寫「自動扣款-月繳」）改成自動扣繳，
    帳單上的期間都是兩個月一期，所以填每兩個月。農會代收款的電視網路維持轉帳（使用者決定）
    """
    from services.payment import AUTO_DEBIT, TRANSFER
    db.session.execute(db.update(InvoiceRecord).where(
        InvoiceRecord.method == IMPORT_METHOD, InvoiceRecord.payment_method == TRANSFER,
        InvoiceRecord.sub_category.in_(("水電", "瓦斯")),
    ).values(payment_method=AUTO_DEBIT, billing_cycle="bimonthly"))


MIGRATIONS = [
    ("2027-01-imported-sub-items", imported_sub_items_to_sub_category),
    ("2027-01-solo-families", solo_family_for_everyone),
    ("2027-01-imported-utilities-auto-debit", imported_utilities_to_auto_debit),
]


def run_data_migrations():
    done = set(db.session.scalars(db.select(DataMigration.name)))
    for name, migrate in MIGRATIONS:
        if name in done:
            continue
        try:
            migrate()
            db.session.add(DataMigration(name=name))
            db.session.commit()
            print(f"✅ 資料搬移完成：{name}")
        except SQLAlchemyError as error:
            db.session.rollback()
            print(f"⚠️ 資料搬移沒有完成，下次啟動再試：{name}（{error}）")
