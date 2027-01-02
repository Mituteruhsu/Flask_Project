# database/models/family/family_invitation.py
import hashlib
import hmac
import secrets
import unicodedata
from datetime import datetime

from flask import current_app

from core.database import db
from database.mixins import TimestampMixin

# 家庭代碼用的字：去掉容易看錯的 0 O 1 I L U
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 8


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def normalize_code(code: str) -> str:
    """ 大小寫不拘，全形轉半形，忽略空白和「-」 """
    code = unicodedata.normalize("NFKC", code or "").upper()
    return "".join(char for char in code if not char.isspace() and char not in "-‐‑‒–—―")


def format_code(code: str) -> str:
    """ K7QM3XPA → K7QM-3XPA，比較好唸、好抄 """
    return f"{code[:4]}-{code[4:]}"


def hash_code(code: str) -> str:
    """
    代碼只有 8 碼，單純雜湊可以被暴力還原，所以用 SECRET_KEY 做 HMAC：
    只拿到資料庫、沒有金鑰的人算不出代碼
    """
    key = current_app.config["SECRET_KEY"]
    key = key.encode() if isinstance(key, str) else key
    return hmac.new(key, normalize_code(code).encode(), hashlib.sha256).hexdigest()


class FamilyInvitation(db.Model, TimestampMixin):
    """
    主人產生的邀請，一個邀請只能給一個人用：可以打開連結（QR 碼裡就是連結），也可以輸入家庭代碼。
    用過或取消就刪除，連結和代碼一起失效；資料庫只存雜湊值，看到資料庫也無法還原連結或代碼。
    """
    __tablename__ = 'family_invitations'
    id = db.Column(db.Integer, primary_key=True)
    family_id = db.Column(db.Integer, db.ForeignKey("families.id"), nullable=False)
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    code_hash = db.Column(db.String(64), unique=True, nullable=True, index=True)
    relation = db.Column(db.String(20), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    code_expires_at = db.Column(db.DateTime, nullable=True)      # 代碼比連結早到期

    family = db.relationship("Family", back_populates="invitations")

    @property
    def is_expired(self) -> bool:
        return self.expires_at <= datetime.now()

    @property
    def code_is_expired(self) -> bool:
        return self.code_expires_at is None or self.code_expires_at <= datetime.now() or self.is_expired
