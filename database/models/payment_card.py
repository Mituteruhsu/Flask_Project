from core.database import db
from database.mixins import TimestampMixin
from services.payment import card_label
from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, backref, mapped_column, relationship


class PaymentCard(db.Model, TimestampMixin):
    """ 選付款方式用的信用卡，全家共用；只存末四碼，不存完整卡號 """
    __tablename__ = 'payment_cards'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey('users.id'), nullable=False, index=True)  # 加入這張卡的人
    last4: Mapped[str] = mapped_column(String(4), nullable=False)
    name: Mapped[str] = mapped_column(String(20), nullable=False, default="")                         # 例如「中信秀泰」

    user = relationship("User", backref=backref("cards", cascade="all, delete-orphan"))

    @property
    def label(self) -> str:
        return card_label(self.last4, self.name)
