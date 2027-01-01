from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from core.database import db


class DataMigration(db.Model):
    """ 跑過的資料搬移（見 database/data_migrations.py），每個名稱只跑一次 """
    __tablename__ = 'data_migrations'

    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
