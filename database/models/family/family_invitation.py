# database/models/family/family_invitation.py
import hashlib
from datetime import datetime

from core.database import db
from database.mixins import TimestampMixin


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class FamilyInvitation(db.Model, TimestampMixin):
    """
    主人產生的邀請連結，一條只能給一個人用。
    用過或取消就刪除；資料庫只存雜湊值，看到資料庫也無法還原連結。
    """
    __tablename__ = 'family_invitations'
    id = db.Column(db.Integer, primary_key=True)
    family_id = db.Column(db.Integer, db.ForeignKey("families.id"), nullable=False)
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    relation = db.Column(db.String(20), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)

    family = db.relationship("Family", back_populates="invitations")

    @property
    def is_expired(self) -> bool:
        return self.expires_at <= datetime.now()
