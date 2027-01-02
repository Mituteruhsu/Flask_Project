from core.database import db
from database.mixins import TimestampMixin, SoftDeleteMixin
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import Integer, String, DateTime, ForeignKey, Boolean, Text
from datetime import datetime

# ====================
#      資料表定義
# ====================
# 發票紀錄資料表
class InvoiceRecord(db.Model, TimestampMixin, SoftDeleteMixin):
    __tablename__ = 'invoice_records'
    
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    
    # --- 您要求的發票細緻欄位 ---
    invoice_num: Mapped[str] = mapped_column(String(50), nullable=False)                       # 發票號碼
    invoice_date: Mapped[str] = mapped_column(String(20), nullable=True)                       # 開立日期
    random_code: Mapped[str] = mapped_column(String(10), nullable=True)                        # 隨機碼
    sales_amount: Mapped[str] = mapped_column(String(50), nullable=True)                       # 銷售額
    total_amount: Mapped[str] = mapped_column(String(50), nullable=True)                       # 推算總金額
    buyer_invoice_num: Mapped[str] = mapped_column(String(20), nullable=True)                  # 買方統編
    seller_invoice_num: Mapped[str] = mapped_column(String(20), nullable=True)                 # 賣方統編
    aes_encode: Mapped[str] = mapped_column(String(100), nullable=True)                        # AES加密
    after77_data: Mapped[str] = mapped_column(String(500), nullable=True)                      # 77個字元後的資料
    free_usage: Mapped[str] = mapped_column(String(100), nullable=True)                        # 營業人使用區
    item_count: Mapped[str] = mapped_column(String(10), nullable=True)                         # 品項筆數
    total_item_count: Mapped[str] = mapped_column(String(10), nullable=True)                   # 品項總筆數
    code_type: Mapped[str] = mapped_column(String(10), nullable=True)                          # 編碼類型
    items_detail: Mapped[str] = mapped_column(Text, nullable=True)                             # 品項明細 (可能很長，用 Text)
    item_quantity: Mapped[str] = mapped_column(String(50), nullable=True)                      # 品項數量
    items_price: Mapped[str] = mapped_column(String(50), nullable=True)                        # 品項單價
    method: Mapped[str] = mapped_column(String(50), default="QR Code")                         # 辨識方法

    # --- 使用者核對過的內容；上面的掃描原文不會跟著修改 ---
    document_kind: Mapped[str] = mapped_column(String(20), nullable=False, default="invoice")  # 單據種類
    shop_name: Mapped[str] = mapped_column(String(100), nullable=True)                         # 店名，使用者自己填
    items_json: Mapped[str] = mapped_column(Text, nullable=True)                               # 品項，格式見 export_service.read_items；NULL 是還沒核對過的舊資料，[] 是沒有品項
    category: Mapped[str] = mapped_column(String(20), nullable=True)                           # 整張的分類 (CATEGORY_LABELS 的 key)，有品項時是 NULL
    payer_user_id: Mapped[int] = mapped_column(Integer, ForeignKey('users.id'), nullable=True)  # 付錢的人；NULL 是沒有指定的舊資料，見 payer_id
    payment_method: Mapped[str] = mapped_column(String(40), nullable=True)                     # 付款方式的文字，見 services/payment.py；NULL 是沒有記
    # 屬於哪個家庭的紀錄。NULL 是以前的資料或沒有家庭時存的，跟著存的人（存的人在哪個家庭就算哪個家庭）；
    # 有值時留在那個家庭，存的人被移除或離開後也一樣。見 InvoiceService.visible_in_family
    family_id: Mapped[int] = mapped_column(Integer, ForeignKey('families.id'), nullable=True, index=True)
    # 分類小項（細項）：例如「停車費」「菜錢」，沒有品項時才用；NULL 是沒有記
    sub_category: Mapped[str] = mapped_column(String(40), nullable=True)
    # 給誰用：例如「父母」「小孩」，父母多半沒有帳號，所以是文字；NULL 是全家或沒有記
    for_whom: Mapped[str] = mapped_column(String(40), nullable=True)
    # 繳費週期：固定帳單多久繳一次（services/payment.py 的 BILLING_CYCLES，例如 monthly、yearly），
    # 任何付款方式都可以填；NULL 是不是固定帳單或沒有記
    billing_cycle: Mapped[str] = mapped_column(String(10), nullable=True)
    # 標籤，JSON 文字陣列，例如 ["網購取件-全家"]；NULL 是沒有標籤
    tags: Mapped[str] = mapped_column(Text, nullable=True)
    # 從試算表匯入時每一列的編號（services/sheet_import.py），同一列不會匯入兩次；不是匯入的是 NULL
    source_ref: Mapped[str] = mapped_column(String(64), nullable=True, unique=True, index=True)
    
    # --- 系統管理與第三方整合必備欄位 ---
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)               # 本地資料庫建立時間
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey('users.id'), nullable=False)       # 隸屬的使用者 ID
    is_synced_to_sheet: Mapped[bool] = mapped_column(Boolean, default=False)                   # 是否同步至 Google Sheet
    synced_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)                       # 同步時間

    @property
    def payer_id(self) -> int:
        """ 付錢的人；沒有指定時當作記錄的人自己付 """
        return self.payer_user_id or self.user_id

    # --- 軟刪除欄位由 SoftDeleteMixin 提供：is_deleted / deleted_at ---