# database/models/admin_audit_log.py
from datetime import datetime

from sqlalchemy import JSON

from core.database import db


class AdminAuditLog(db.Model):
    """
    管理者在後台新增、修改、刪除、還原資料的紀錄（誰、哪張表、哪一筆、改了什麼）。
    機密欄位只記「已遮蔽」，不記內容。只新增、不修改；後台「DB 全表檢視」裡是唯讀的。
    created_at 和其他表一樣是伺服器時間（Render 上是 UTC）。
    """
    __tablename__ = "admin_audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    # 管理者的帳號被刪掉後紀錄還在，所以另外存一份當時的帳號
    admin_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    admin_username = db.Column(db.String(100), nullable=False, default="")
    action = db.Column(db.String(10), nullable=False)                # create / update / delete / restore
    table_name = db.Column(db.String(64), nullable=False, index=True)
    row_id = db.Column(db.String(64), nullable=False)
    # {"欄位": [舊值, 新值]}；刪除時是整筆的舊值
    changes = db.Column(JSON, nullable=False, default=dict)
    created_at = db.Column(db.DateTime, default=datetime.now, nullable=False)

    def __repr__(self):
        return f"<AdminAuditLog {self.action} {self.table_name}#{self.row_id}>"
