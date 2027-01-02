# database/models/tracker.py
"""
追蹤項目（特殊記帳）：例如「我的車」的加油紀錄、「電表一」的每期度數。

- trackers：家庭的一個追蹤項目，template 是 services/trackers.py 的範本（fuel 車輛加油 / utility 水電瓦斯帳單），
  欄位、單位、算法都寫在範本裡，使用者只取名字。名字不要放車牌或地址。
- tracker_entries：一次紀錄（一次加油、一期帳單）。數字放在 values（JSON 文字），
  金額不重存，一律取自連到的單據 total_amount，兩邊才不會對不上。

family_id 是 NULL 代表家庭剛被刪除或併到別的家庭（見 services/trackers.release_family），
跟著 owner_user_id 這個人，之後會記到他的新家庭（settle）。
"""
from core.database import db
from database.mixins import TimestampMixin


class Tracker(db.Model, TimestampMixin):
    __tablename__ = "trackers"
    id = db.Column(db.Integer, primary_key=True)
    family_id = db.Column(db.Integer, db.ForeignKey("families.id"), nullable=True, index=True)
    owner_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    template = db.Column(db.String(20), nullable=False)           # fuel | utility
    name = db.Column(db.String(40), nullable=False)
    settings = db.Column(db.Text, nullable=True)                  # JSON，例如 {"kind": "電"}
    is_archived = db.Column(db.Boolean, nullable=False, default=False)

    entries = db.relationship("TrackerEntry", back_populates="tracker", lazy=True)

    def __repr__(self):
        return f"<Tracker {self.template}:{self.name}>"


class TrackerEntry(db.Model, TimestampMixin):
    __tablename__ = "tracker_entries"
    id = db.Column(db.Integer, primary_key=True)
    tracker_id = db.Column(db.Integer, db.ForeignKey("trackers.id"), nullable=False, index=True)
    # 一張單據最多記一次；單據被真的刪掉（後台清垃圾桶）時留下數字，沒有金額
    invoice_record_id = db.Column(db.Integer, db.ForeignKey("invoice_records.id", ondelete="SET NULL"),
                                  nullable=True, unique=True)
    entry_date = db.Column(db.String(10), nullable=True)          # YYYY-MM-DD，跟著單據的日期
    values = db.Column(db.Text, nullable=False, default="{}")     # JSON，key 見範本的欄位
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    is_deleted = db.Column(db.Boolean, nullable=False, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)

    tracker = db.relationship("Tracker", back_populates="entries")
    record = db.relationship("InvoiceRecord", lazy="joined")

    def __repr__(self):
        return f"<TrackerEntry {self.tracker_id}:{self.entry_date}>"
