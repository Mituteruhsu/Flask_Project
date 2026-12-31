# services/document_kinds.py
"""單據種類。表單、查詢、統計與匯出都讀這一份；用紙上印的字分辨，不需要懂稅務。"""
from dataclasses import dataclass


@dataclass(frozen=True)
class DocumentKind:
    label: str
    hint: str           # 寫在選擇按鈕上，告訴使用者怎麼分辨


INVOICE = "invoice"

# 順序就是畫面上的順序；key 會存進資料庫，不可以改名
DOCUMENT_KINDS = {
    INVOICE: DocumentKind("發票", "有 2 英文 8 數字"),               # 電子發票、收銀機、二聯式、三聯式統一發票
    "receipt": DocumentKind("收據", "寫著收據或繳費單"),             # 免用統一發票收據、醫療收據、學費、停車、水電
    "triplicate": DocumentKind("三聯單", "送貨、維修等複寫單"),      # 送貨單、維修單、請款單、估價單
    "other": DocumentKind("其他單據", "刷卡單、訂單等"),
}
