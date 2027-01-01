# database/models/family/family_member.py
import enum
from core.database import db
from database.mixins import TimestampMixin

class FamilyRole(enum.Enum):
    PARENT = "parent"   # 家長：可編輯/刪除所有帳目（成員只有主人能管理）
    CHILD = "child"      # 小孩：只能新增/編輯自己的帳目
    VIEWER = "viewer"    # 唯讀家人：只能查看，不能新增；自己以前存的帳目可以編輯

# 稱謂 → (顯示文字, 用邀請連結加入時的預設身份)
RELATIONS = {
    "son": ("兒子", FamilyRole.CHILD),
    "daughter": ("女兒", FamilyRole.CHILD),
    "spouse": ("配偶", FamilyRole.PARENT),
    "elder": ("長輩", FamilyRole.VIEWER),
    "other": ("其他家人", FamilyRole.VIEWER),
}

class FamilyMember(db.Model, TimestampMixin):
    __tablename__ = 'family_members'
    id = db.Column(db.Integer, primary_key=True)
    family_id = db.Column(db.Integer, db.ForeignKey("families.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)

    nickname = db.Column(db.String(50), nullable=False)             # 家庭內顯示用暱稱，避免多個小孩本名混淆
    family_role = db.Column(db.Enum(FamilyRole), default=FamilyRole.CHILD, nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    relation = db.Column(db.String(20), nullable=True)              # RELATIONS 的 key；主人與舊資料是空的

    family = db.relationship("Family", back_populates="members")
    user = db.relationship("User", backref="family_memberships")

    __table_args__ = (
        db.UniqueConstraint("family_id", "user_id", name="uq_family_user"),
    )

    @property
    def is_owner(self) -> bool:
        """ 是否為家庭的主人（建立家庭的人） """
        return self.family.owner_user_id == self.user_id

    @property
    def relation_name(self) -> str:
        if self.is_owner:
            return "主人"
        return RELATIONS[self.relation][0] if self.relation in RELATIONS else "未設定"

    @property
    def can_manage_members(self) -> bool:
        """ 只有主人能邀請、修改、移除家人；舊家庭的主人不在成員裡時，才由家長代為管理 """
        if self.is_owner:
            return True
        owner_is_here = any(member.is_owner and member.is_active for member in self.family.members)
        return self.family_role == FamilyRole.PARENT and not owner_is_here

    def can_edit_record(self, record) -> bool:
        """
        業務層權限判斷：家長可編輯自己家庭的全部，其他人只能編輯自己的（唯讀家人是加入前存的）。
        單據記在別的家庭時（以前待過的家庭），誰都不能在這裡修改；被移除的家人存的單據留在家裡，由家長管理
        """
        family_id = getattr(record, "family_id", None)       # 信用卡沒有這個欄位
        if family_id is not None and family_id != self.family_id:
            return False
        if self.family_role == FamilyRole.PARENT:
            return family_id == self.family_id or any(member.user_id == record.user_id for member in self.family.members)
        return record.user_id == self.user_id

    def __repr__(self):
        return f"<FamilyMember {self.nickname} ({self.family_role.value})>"