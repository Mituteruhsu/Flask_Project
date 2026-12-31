from core.database import db
from flask_login import UserMixin
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy import Integer, String
from database.mixins import TimestampMixin, SoftDeleteMixin
from database.models.RBAC.role import Role
from database.models.invoice import InvoiceRecord
from database.models.RBAC.user_roles import user_roles

# ====================
#      資料表定義
# ====================
# 使用者資料表
class User(UserMixin,TimestampMixin, SoftDeleteMixin, db.Model):
    __tablename__ = 'users'
    
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(200), nullable=True)
    google_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=True)
    avatar: Mapped[str] = mapped_column(String(255), nullable=True)
    google_credentials: Mapped[str] = mapped_column(String(2000), nullable=True)
    target_sheet_id: Mapped[str] = mapped_column(String(100), nullable=True)
    
    # 一對多關聯：一個使用者擁有多筆發票紀錄
    invoices: Mapped[list["InvoiceRecord"]] = relationship("InvoiceRecord", backref="owner", lazy=True)

    # 多對多關聯：一個使用者可以有多個角色，一個角色也可以給多個使用者
    roles: Mapped[list["Role"]] = relationship("Role", secondary=user_roles, back_populates="users")

    @property
    def is_admin(self) -> bool:
        """ 是否為平台管理員（畫面用來決定顯示「管理後台」） """
        return any(role.name == "admin" for role in self.roles)
