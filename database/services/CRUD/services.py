# database/models/CRUD/services.py
from database.services.CRUD.base_service import BaseService
from database.models.user import User
from database.models.RBAC.role import Role
from database.models.RBAC.permission import Permission
from database.models.RBAC.capability import Capability
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.family.family import Family
from database.models.invoice import InvoiceRecord
from database.models.payment_card import PaymentCard
from database.models.correctiondictionary import CorrectionDictionary
from database.models.family.family_invitation import (CODE_ALPHABET, CODE_LENGTH, FamilyInvitation, hash_code,
                                                      hash_token, new_code, normalize_code)
from database.models.family.family_member import RELATIONS
from core.database import db
from services.document_kinds import INVOICE
from services.invoice_fields import NO_NUMBER, to_iso_date, to_number
from datetime import datetime, timedelta
import secrets
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

# User 專用 Service，直接繼承所有 CRUD 功能
class UserService(BaseService):
    def __init__(self):
        super().__init__(User)

    # 如果需要特殊查詢（例如用 email 登入），再額外擴充專屬於 User 的方法
    def get_by_email(self, email):        
        return db.session.scalar(db.select(User).filter_by(email=email))

    def get_by_identifier(self, identifier):
        """ 用帳號或 Email 尋找使用者，已刪除的不算 """
        identifier = (identifier or "").strip()
        stmt = db.select(User).where(
            (User.username == identifier) | (User.email == identifier), User.is_deleted.is_(False))
        return db.session.scalars(stmt).first()

    def is_taken(self, exclude_id: int = None, **field) -> bool:
        """ 帳號或 Email 是否已被使用，大小寫視為相同，避免 Admin 冒充 admin """
        [(name, value)] = field.items()
        stmt = db.select(User.id).where(db.func.lower(getattr(User, name)) == value.strip().lower(),
                                         User.id != (exclude_id or 0))
        return db.session.scalars(stmt).first() is not None

    def register(self, username: str, email: str, password: str, commit: bool = True):
        """ 建立一般使用者；兩人同時搶同一個帳號時，後到的人得到 None """
        user = User(username=username, email=email, password_hash=generate_password_hash(password))
        db.session.add(user)
        try:
            db.session.commit() if commit else db.session.flush()
        except IntegrityError:
            db.session.rollback()
            return None
        return user

    def update_account(self, user: User, username: str, email: str) -> bool:
        """ 改帳號與 Email；剛好被別人搶先用掉時回傳 False """
        try:
            self.update(user.id, username=username, email=email)
        except IntegrityError:
            db.session.rollback()
            return False
        return True

    # 使用 BaseService 的 get_all 方法，傳入自訂的 stmt 這裡 "依照 id 升冪排序"
    def get_all_users(self):
        stmt = db.select(User).order_by(User.id.asc())
        return self.get_all(stmt=stmt)  

# Role 專用 Service
class RoleService(BaseService):
    def __init__(self):
        super().__init__(Role)

# Permission 專用 Service
class PermissionService(BaseService):
    def __init__(self):
        super().__init__(Permission)

# Capability 專用 Service
class CapabilityService(BaseService):   
    def __init__(self):
        super().__init__(Capability)

# FamilyMember 專用 Service
class FamilyMemberService(BaseService):
    def __init__(self):
        super().__init__(FamilyMember)

    def has_family(self, user_id: int) -> bool:
        """ 使用者是否已屬於任何家庭；停用中的成員也算，避免重新啟用後同時屬於兩個家庭 """
        return bool(self.filter_by(user_id=user_id))

    def solo_membership(self, user_id: int):
        """ 使用者自己一個人的家庭（他是主人、家裡只有他）；沒有時回傳 None """
        members = self.filter_by(user_id=user_id)
        if len(members) == 1 and members[0].is_active and members[0].is_owner and members[0].family.is_solo:
            return members[0]
        return None

    def blocks_joining(self, user_id: int) -> bool:
        """ 歸附到別的家庭前：只有「自己一個人的家庭」可以直接帶著單據加入，其他情況要先離開 """
        return self.has_family(user_id) and self.solo_membership(user_id) is None

    def is_last_active_parent(self, member: FamilyMember) -> bool:
        """ 是否為家庭中最後一位啟用中的家長 """
        parents = self.filter_by(family_id=member.family_id, family_role=FamilyRole.PARENT, is_active=True)
        return [parent.id for parent in parents] == [member.id]

    def leave(self, member: FamilyMember) -> str | None:
        """
        離開家庭；沒有別人時整個家庭一起刪除，單據回到存的人身上。
        家庭還在時，在這個家庭存的單據是家裡已經發生的花費，留在家庭；離開的人只看得到自己存的。
        不能離開時回傳原因
        """
        if len(member.family.members) == 1:
            return "這是你自己的家庭，不能離開。要加入家人的家庭，請對方給你邀請連結"
        elif member.is_owner:
            if not any(other.is_active for other in member.family.members if other is not member):
                return "其他家人都已停用，沒有人可以當主人。請先在家庭成員把家人改回啟用中，或移除他們"
            return "你是主人，請先把主人交給另一位家人，再離開"
        elif self.is_last_active_parent(member):
            return "家庭至少要有一位啟用中的家長，請主人先指定另一位家長"
        else:
            InvoiceService().keep_in_family(member.user_id, member.family_id)
            user = member.user
            db.session.delete(member)
            db.session.flush()
            FamilyService().ensure_solo(user, commit=False)   # 回到自己一個人的家庭
        db.session.commit()
        return None

    def hand_over(self, member: FamilyMember):
        """ 把家庭的主人交給另一位成員；主人一定是啟用中的家長 """
        member.family.owner_user_id = member.user_id
        member.family_role = FamilyRole.PARENT
        db.session.commit()

# FamilyRole 專用 Service
class FamilyRoleService(BaseService):
    def __init__(self):
        super().__init__(FamilyRole)

# Family 專用 Service
class FamilyService(BaseService):
    def __init__(self):
        super().__init__(Family)

    def create_with_owner(self, name: str, owner: User, plan_id: int = None, nickname: str = None) -> Family:
        """ 建立家庭，並讓擁有者成為第一位家長 """
        parent = FamilyMember(user_id=owner.id, nickname=nickname or owner.username[:50], family_role=FamilyRole.PARENT)
        return self.create(name=name, owner_user_id=owner.id, plan_id=plan_id, members=[parent])

    @staticmethod
    def solo_name(user: User) -> str:
        return f"{user.username}的家"[:100]

    def ensure_solo(self, user: User, commit: bool = True):
        """
        每個人一開始就是自己一個人的家庭（主人、家長），可以新增、查找、修改自己的單據。
        已經有成員資料（含被停用）的人不動。還沒記在任何家庭的單據記到這個家庭。回傳成員資料或 None
        """
        if FamilyMember.query.filter_by(user_id=user.id).first():
            return None
        parent = FamilyMember(user_id=user.id, nickname=user.username[:50], family_role=FamilyRole.PARENT)
        family = Family(name=self.solo_name(user), owner_user_id=user.id, members=[parent])
        db.session.add(family)
        db.session.flush()
        db.session.execute(db.update(InvoiceRecord).where(
            InvoiceRecord.user_id == user.id, InvoiceRecord.family_id.is_(None)).values(family_id=family.id))
        db.session.commit() if commit else db.session.flush()
        return parent

    def dissolve(self, family: Family):
        """ 刪除家庭：單據回到存的人身上，每位原成員回到自己一個人的家庭；由呼叫的人 commit """
        from services import trackers
        users = [member.user for member in family.members]
        InvoiceService().release_family(family.id)
        trackers.release_family(family.id)        # 追蹤項目跟著建立的人回到他自己的家庭
        db.session.delete(family)
        db.session.flush()
        for user in users:
            member = self.ensure_solo(user, commit=False)
            if member:
                trackers.settle(user.id, member.family_id)

# 邀請連結專用 Service
class InvitationService(BaseService):
    VALID_DAYS = 7
    CODE_HOURS = 24
    MAX_PENDING = 10

    def __init__(self):
        super().__init__(FamilyInvitation)

    def pending(self, family_id: int):
        """ 還沒使用也還沒過期的邀請，順便清掉過期的 """
        FamilyInvitation.query.filter(FamilyInvitation.expires_at <= datetime.now()).delete()
        db.session.commit()
        return self.filter_by(family_id=family_id)

    def invite(self, family_id: int, relation: str) -> tuple[str, str]:
        """
        建立邀請並回傳（連結用的 token, 8 碼家庭代碼）；兩個都只有這時候拿得到。
        連結 7 天有效，代碼會被唸出來、被旁人看到，所以只有 24 小時
        """
        token, now = secrets.token_urlsafe(24), datetime.now()
        while True:
            code = new_code()
            if not FamilyInvitation.query.filter_by(code_hash=hash_code(code)).first():
                break
        self.create(family_id=family_id, relation=relation, token_hash=hash_token(token), code_hash=hash_code(code),
                    expires_at=now + timedelta(days=self.VALID_DAYS),
                    code_expires_at=now + timedelta(hours=self.CODE_HOURS))
        return token, code

    def find_valid(self, token: str):
        invitation = FamilyInvitation.query.filter_by(token_hash=hash_token(token)).first()
        return invitation if invitation and not invitation.is_expired else None

    def find_by_code(self, code: str):
        """ 家庭代碼對應的邀請；打錯、過期、用過、被取消都回傳 None """
        code = normalize_code(code)
        if len(code) != CODE_LENGTH or any(char not in CODE_ALPHABET for char in code):
            return None
        invitation = FamilyInvitation.query.filter_by(code_hash=hash_code(code)).first()
        return invitation if invitation and not invitation.code_is_expired else None

    def accept(self, invitation: FamilyInvitation, user: User, nickname: str) -> int | None:
        """
        用掉邀請並加入家庭。先刪除邀請，刪得到的人才算數，所以同時點也只有一個人能加入。
        回傳因為家人已經存過而放進垃圾桶的發票張數；沒有加入成功時回傳 None
        """
        family_id, relation = invitation.family_id, invitation.relation
        claimed = db.session.execute(db.delete(FamilyInvitation).where(FamilyInvitation.id == invitation.id))
        if claimed.rowcount != 1:
            db.session.rollback()
            return None
        solo = family_member_service.solo_membership(user.id) if user.id else None
        if solo:
            # 歸附：自己一個人的家庭收起來，單據跟著人算進新的家庭
            from services import trackers
            old_family = solo.family
            invoice_service.release_family(old_family.id)
            trackers.release_family(old_family.id)
            db.session.delete(old_family)
            db.session.flush()
            trackers.settle(user.id, family_id)      # 自己建立的追蹤項目也帶到新的家庭
        db.session.add(FamilyMember(family_id=family_id, user_id=user.id, nickname=nickname,
                                    relation=relation, family_role=RELATIONS[relation][1]))
        db.session.flush()
        moved = invoice_service.trash_duplicates(user.id)
        db.session.commit()
        return moved

# 發票專用服務層，繼承 BaseService 並擴充業務方法
class InvoiceService(BaseService):
    def __init__(self):
        super().__init__(InvoiceRecord)

    @staticmethod
    def visible_in_family(family_id: int):
        """
        家庭看得到的單據：記在這個家庭的，加上還沒記在任何家庭、而存的人是這個家庭成員的。
        被移除或離開的家人存的單據已經記在家庭裡，所以還在；對方加入別的家庭時，這些單據不會跟過去
        """
        members = db.select(FamilyMember.user_id).where(FamilyMember.family_id == family_id)
        visible = (InvoiceRecord.family_id == family_id) | (
            InvoiceRecord.family_id.is_(None) & InvoiceRecord.user_id.in_(members))
        member_ids = db.session.scalars(members).all()
        if len(member_ids) == 1:
            # 自己一個人的家庭：以前在別的家庭存的也看得到（只能看，見 FamilyMember.can_edit_record）
            visible = visible | (InvoiceRecord.user_id == member_ids[0])
        return visible

    def keep_in_family(self, user_id: int, family_id: int):
        """ 家人被移除或離開前呼叫：對方在這個家庭存的單據（含垃圾桶）留在家庭；由呼叫的人 commit """
        db.session.execute(db.update(InvoiceRecord).where(
            InvoiceRecord.user_id == user_id, InvoiceRecord.family_id.is_(None)).values(family_id=family_id))

    def release_family(self, family_id: int):
        """ 刪除家庭前呼叫：記在這個家庭的單據回到存的人身上；由呼叫的人 commit """
        db.session.execute(db.update(InvoiceRecord).where(
            InvoiceRecord.family_id == family_id).values(family_id=None))

    def get_family_invoices(self, family_id: int, is_deleted: bool = False, limit: int = None):
        """ 家庭的單據，新存的在前；哪些算家庭的見 visible_in_family """
        stmt = (
            db.select(InvoiceRecord)
            .filter(self.visible_in_family(family_id), InvoiceRecord.is_deleted == is_deleted)
            .order_by(InvoiceRecord.created_at.desc())
        )
        if limit:
            stmt = stmt.limit(limit)
        return db.session.scalars(stmt).all()

    def get_visible_invoices(self, user_id: int, membership: FamilyMember = None):
        """ 使用者看得到的發票：有家庭時是全家的，沒有家庭時是自己的 """
        if membership:
            return self.get_family_invoices(membership.family_id)
        return self.get_own_invoices(user_id)

    def get_own_invoices(self, user_id: int):
        """ 自己存過的單據（不在任何家庭時看的），新存的在前；在以前家庭存的也包含在內 """
        return db.session.scalars(
            db.select(InvoiceRecord)
            .filter(InvoiceRecord.user_id == user_id, InvoiceRecord.is_deleted.is_(False))
            .order_by(InvoiceRecord.created_at.desc())
        ).all()

    def find_duplicate(self, user_id: int, document_kind: str, invoice_num: str, invoice_date: str,
                       exclude_id: int = None):
        """
        自己或家人是否已有號碼與日期相同的發票，避免全家重複計算；用 exclude_id 排除自己這張。
        只有發票的號碼不會重複，其他單據和沒有號碼的 (NA) 不能這樣判斷，見 find_similar
        """
        if document_kind != INVOICE or invoice_num == NO_NUMBER:
            return None
        family_id = db.session.scalar(db.select(FamilyMember.family_id).where(FamilyMember.user_id == user_id))
        mine = (InvoiceRecord.user_id == user_id) & InvoiceRecord.family_id.is_(None)
        stmt = db.select(InvoiceRecord).where(
            (mine | self.visible_in_family(family_id)) if family_id else mine,
            InvoiceRecord.document_kind == INVOICE,
            InvoiceRecord.invoice_num == invoice_num, InvoiceRecord.invoice_date == invoice_date,
            InvoiceRecord.is_deleted.is_(False), InvoiceRecord.id != (exclude_id or 0))
        return db.session.scalars(stmt).first()

    def trash_duplicates(self, user_id: int) -> int:
        """ 剛加入家庭的人和家人存過同一張發票時，把這個人的那張放進垃圾桶，回傳張數；由呼叫的人 commit """
        moved = 0
        for invoice in self.filter_by(user_id=user_id, is_deleted=False, family_id=None):   # 留在以前家庭的不算
            if self.find_duplicate(user_id, invoice.document_kind, invoice.invoice_num, invoice.invoice_date,
                                   exclude_id=invoice.id):
                invoice.is_deleted, invoice.deleted_at = True, datetime.now()
                db.session.flush()
                moved += 1
        return moved

    def find_similar(self, user_id: int, membership: FamilyMember, document_kind: str, invoice_num: str,
                     invoice_date: str, total_amount: str):
        """
        看得到的單據裡，同金額、日期相差一天以內的一張；可能是同一筆花費（例如刷卡單和它的發票），要由使用者決定。
        刷卡單的日期常是請款日，會比發票晚一天，所以不同種類的單據前後一天都算；
        同一種單據（例如兩張收據）只看同一天，不然每天買一樣的早餐也會被問。同一天的優先。
        兩張都是發票而且號碼不同時，一定是兩次花費
        """
        def is_another_invoice(record):
            return (record.document_kind == document_kind == INVOICE
                    and NO_NUMBER not in (record.invoice_num, invoice_num) and record.invoice_num != invoice_num)

        def days_apart(record):
            other = to_iso_date(record.invoice_date)
            if not (other and invoice_date):
                return None
            return abs((datetime.fromisoformat(other) - datetime.fromisoformat(invoice_date)).days)

        candidates = [(days_apart(record), record) for record in self.get_visible_invoices(user_id, membership)
                      if to_number(record.total_amount) == to_number(total_amount) and not is_another_invoice(record)]
        close = sorted(((gap, record) for gap, record in candidates
                        if gap == 0 or (gap == 1 and record.document_kind != document_kind)),
                       key=lambda pair: pair[0])
        return close[0][1] if close else None

    def count_saved(self, user_id: int) -> int:
        """ 這個人存過幾張單據，不含垃圾桶 """
        return db.session.scalar(db.select(db.func.count(InvoiceRecord.id)).where(
            InvoiceRecord.user_id == user_id, InvoiceRecord.is_deleted.is_(False)))

    def soft_delete(self, invoice_id: int) -> bool:
        """ 軟刪除：標記 is_deleted 並寫入刪除時間 """
        invoice = self.get_by_id(invoice_id)
        if not invoice:
            return False
        invoice.is_deleted = True
        invoice.deleted_at = datetime.now()
        db.session.commit()
        return True

    def restore_from_trash(self, invoice_id: int) -> bool:
        """ 還原：取消 is_deleted 標記 """
        invoice = self.get_by_id(invoice_id)
        if not invoice:
            return False
        invoice.is_deleted = False
        invoice.deleted_at = None
        db.session.commit()
        return True

# 信用卡清單
class PaymentCardService(BaseService):
    def __init__(self):
        super().__init__(PaymentCard)

    def visible(self, user_id: int, membership: FamilyMember = None):
        """ 可以選的信用卡：有家庭時是全家的，沒有家庭時是自己的 """
        owners = {member.user_id for member in membership.family.members} if membership else {user_id}
        return self.get_all(db.select(PaymentCard).where(PaymentCard.user_id.in_(owners))
                            .order_by(PaymentCard.name, PaymentCard.last4))

    def find_or_add(self, user_id: int, membership: FamilyMember, last4: str, name: str) -> PaymentCard:
        """ 已經有同一張卡就用原本的；沒有填名稱時，只看末四碼。由呼叫的人 commit """
        same = [card for card in self.visible(user_id, membership)
                if card.last4 == last4 and (not name or card.name == name)]
        if len(same) == 1:
            return same[0]
        card = next((card for card in same if card.name == name), None)
        if card is None:
            card = PaymentCard(user_id=user_id, last4=last4, name=name)
            db.session.add(card)
        return card

class CorrectionDictionaryService(BaseService):
    def __init__(self):
        super().__init__(CorrectionDictionary)

# ============================
# 初始化 CRUD.Service 實例
# ============================
user_service = UserService()
role_service = RoleService()
permission_service = PermissionService()
capability_service = CapabilityService()
invitation_service = InvitationService()
family_member_service = FamilyMemberService()
family_role_service = FamilyRoleService()
family_service = FamilyService()
invoice_service = InvoiceService()
payment_card_service = PaymentCardService()
correction_dictionary_service = CorrectionDictionaryService()
