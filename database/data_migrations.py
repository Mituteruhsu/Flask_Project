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


def trackers_from_records():
    """
    2027-01 重做車輛、水電瓦斯：畫面從主帳單據衍生，不用先建立「追蹤項目」。
    - 第一版的「車輛加油」改成車（vehicle）、「水電瓦斯帳單」改成地點（place），已經記的數字留著（source=user）
    - 每個家庭有油錢、保養單據的，補一台「我的車」；水電瓦斯帳單依交易內容括號裡的地點分好（services/trackers.sync_family）
    主帳單據的文字一個字都不改
    """
    from database.models.family.family import Family
    from database.models.tracker import Tracker
    from services import trackers

    for tracker in Tracker.query.filter(Tracker.template.in_(("fuel", "utility"))).all():
        old_kind = trackers.settings_of(tracker).get("kind")
        is_fuel = tracker.template == "fuel"
        tracker.template = trackers.VEHICLE if is_fuel else trackers.PLACE
        for entry in tracker.entries:
            entry.kind = entry.kind or (trackers.FUEL if is_fuel else trackers.BILL)
            entry.source = entry.source or trackers.USER
            values = trackers.values_of(entry)
            if not is_fuel and old_kind in trackers.UTILITY_KINDS and "kind" not in values:
                values["kind"] = old_kind
                entry.values = json.dumps(values, ensure_ascii=False)
    db.session.flush()
    for family in Family.query.order_by(Family.id).all():
        trackers.sync_family(family.id, owner_user_id=family.owner_user_id)


MIGRATIONS = [
    ("2027-01-imported-sub-items", imported_sub_items_to_sub_category),
    ("2027-01-solo-families", solo_family_for_everyone),
    ("2027-01-imported-utilities-auto-debit", imported_utilities_to_auto_debit),
    ("2027-01-trackers-from-records", trackers_from_records),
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
