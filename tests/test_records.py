"""單據的種類、核對過的品項與重複檢查。執行方式：python -m pytest tests"""
import json

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, download, save  # noqa: F401
from test_stats import add, text
from core.database import db
from database.models.family.family_member import FamilyRole
from database.models.invoice import InvoiceRecord


def table(client, **conditions):
    """匯出檔的 [(品項, 數量, 單價, 小計, 分類)]"""
    return [tuple(row[key] for key in ("品項", "數量", "單價", "小計", "分類")) for row in download(client, **conditions)]


# ==================== 核對過的品項 ====================
def test_confirmed_items_replace_the_original_everywhere():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    record = add("mom", "2026-01-06", "105", "鮮奶:1:105")
    with app.app_context():
        db.session.get(InvoiceRecord, record).items_json = json.dumps([
            {"name": "貓草玩具", "quantity": 2, "price": 60, "category": "ENTERTAINMENT"},
            {"name": "會員折抵", "quantity": 1, "price": -15, "category": None}])
        db.session.commit()
    assert table(mom) == [("貓草玩具", "2", "60", "120", "娛樂"), ("會員折抵", "1", "-15", "-15", "折扣")]
    detail = text(mom.get(f"/invoice/{record}"))
    assert "貓草玩具娛樂260120" in detail and "會員折抵折扣" in detail and "鮮奶" not in detail
    assert "娛樂NT$120折扣與差額−NT$15合計NT$105" in text(mom.get("/user/?month=2026-01"))
    assert "貓草玩具1次2NT$120" in text(mom.get("/user/?month=2026-01&view=items"))


def test_document_without_items_counts_in_its_own_category():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    record = add("mom", "2026-01-06", "350")
    with app.app_context():
        invoice = db.session.get(InvoiceRecord, record)
        invoice.items_json, invoice.category = "[]", "MEDICAL"
        db.session.commit()
    assert table(mom) == [("", "", "", "350", "醫療")]
    assert "分類醫療" in text(mom.get(f"/invoice/{record}"))
    assert "醫療NT$350合計NT$350" in text(mom.get("/user/?month=2026-01"))
    assert table(mom, category="醫療") and table(mom, category="未分類") == []
