# database/models/tracker.py
"""
車輛、水電瓦斯：畫面上的資料一律從主帳單據衍生（services/trackers.py），這裡只存主帳沒有的東西。

- trackers：家裡的一台車（template="vehicle"）或一個地點（template="place"，水電瓦斯帳單的地點）。
  名字使用者可以改；settings（JSON）記比對用的代號，例如交通內容最後一段的車輛代號、帳單括號裡的表名，只比對不顯示。
- tracker_entries：一張單據的明細（一次加油、一次保養、一期帳單）。一張單據最多一筆。
  kind 是 fuel / maint / bill；source 是 text（只是從交易內容讀的，values 空的）/ sheet（試算表匯入）/ user（表單填的）。
  values（JSON）只存交易內容裡沒有、或使用者改過的數字；交易內容讀得到的數字每次重新讀，金額一律用單據的。
- vehicle_passes / vehicle_pass_uses：洗車之類的套票。剩幾次＝總次數 − 用掉的次數加起來；
  使用者改剩下的次數時寫一筆「調整」（count 可以是負的），看得到怎麼改的。
  記洗車單據時勾「用洗車套票」會寫一筆連著那張單據的使用（invoice_record_id）；改單據、刪單據會跟著改。
- vehicle_loan_installments：車貸每一期（應繳日、金額、繳了沒）。不是單據，不算進花費總覽，只算進車子的總成本。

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
    template = db.Column(db.String(20), nullable=False)           # vehicle | place（第一版的 fuel | utility 會被搬移）
    name = db.Column(db.String(40), nullable=False)
    settings = db.Column(db.Text, nullable=True)                  # JSON，例如 {"aliases": [...]} / {"labels": [...]}
    is_archived = db.Column(db.Boolean, nullable=False, default=False)

    entries = db.relationship("TrackerEntry", back_populates="tracker", lazy=True)

    def __repr__(self):
        return f"<Tracker {self.template}:{self.name}>"


class TrackerEntry(db.Model, TimestampMixin):
    __tablename__ = "tracker_entries"
    id = db.Column(db.Integer, primary_key=True)
    tracker_id = db.Column(db.Integer, db.ForeignKey("trackers.id"), nullable=False, index=True)
    # 一張單據最多一筆；單據被真的刪掉（後台清垃圾桶）時留下數字，沒有金額
    invoice_record_id = db.Column(db.Integer, db.ForeignKey("invoice_records.id", ondelete="SET NULL"),
                                  nullable=True, unique=True)
    entry_date = db.Column(db.String(10), nullable=True)          # YYYY-MM-DD，跟著單據的日期
    kind = db.Column(db.String(10), nullable=True)                # fuel | maint | bill
    source = db.Column(db.String(10), nullable=True)              # text | sheet | user
    values = db.Column(db.Text, nullable=False, default="{}")     # JSON，只有主帳沒有的數字
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    is_deleted = db.Column(db.Boolean, nullable=False, default=False)
    deleted_at = db.Column(db.DateTime, nullable=True)

    tracker = db.relationship("Tracker", back_populates="entries")
    record = db.relationship("InvoiceRecord", lazy="joined")

    def __repr__(self):
        return f"<TrackerEntry {self.kind}:{self.tracker_id}:{self.entry_date}>"


class VehiclePass(db.Model, TimestampMixin):
    __tablename__ = "vehicle_passes"
    id = db.Column(db.Integer, primary_key=True)
    tracker_id = db.Column(db.Integer, db.ForeignKey("trackers.id"), nullable=False, index=True)
    name = db.Column(db.String(40), nullable=False)               # 例如「洗車」
    total = db.Column(db.Integer, nullable=False)                 # 買了幾次
    bought_on = db.Column(db.String(10), nullable=True)
    # 買套票的那張單據（可以沒有）；單據被真的刪掉時留下套票
    bought_record_id = db.Column(db.Integer, db.ForeignKey("invoice_records.id", ondelete="SET NULL"), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    is_archived = db.Column(db.Boolean, nullable=False, default=False)

    uses = db.relationship("VehiclePassUse", back_populates="vehicle_pass", lazy=True,
                           order_by="VehiclePassUse.id")


class VehiclePassUse(db.Model, TimestampMixin):
    __tablename__ = "vehicle_pass_uses"
    id = db.Column(db.Integer, primary_key=True)
    pass_id = db.Column(db.Integer, db.ForeignKey("vehicle_passes.id"), nullable=False, index=True)
    used_on = db.Column(db.String(10), nullable=False)
    count = db.Column(db.Integer, nullable=False, default=1)       # 用了幾次；調整時可以是負的（加回去）
    is_adjustment = db.Column(db.Boolean, nullable=False, default=False)
    note = db.Column(db.String(80), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # 記洗車單據時勾「用洗車套票」扣的：跟著那張單據（單據進垃圾桶就不算，復原又算；被真的刪掉也不算）
    invoice_record_id = db.Column(db.Integer, db.ForeignKey("invoice_records.id", ondelete="SET NULL"),
                                  nullable=True, index=True)
    from_record = db.Column(db.Boolean, nullable=False, default=False)

    vehicle_pass = db.relationship("VehiclePass", back_populates="uses")
    record = db.relationship("InvoiceRecord", lazy="joined")

    @property
    def counts(self):
        """算不算進用掉的次數"""
        if not self.from_record:
            return True
        return self.record is not None and not self.record.is_deleted


class VehicleLoanInstallment(db.Model, TimestampMixin):
    __tablename__ = "vehicle_loan_installments"
    id = db.Column(db.Integer, primary_key=True)
    tracker_id = db.Column(db.Integer, db.ForeignKey("trackers.id"), nullable=False, index=True)
    number = db.Column(db.Integer, nullable=False)                 # 第幾期；0 可以當頭期款
    due_date = db.Column(db.String(10), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    paid_on = db.Column(db.String(10), nullable=True)
    note = db.Column(db.String(80), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
