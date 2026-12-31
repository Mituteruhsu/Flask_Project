# services/invoice_service.py
import os
import tempfile
from services.image_service import ImageService
from services.qr_service import QRService
from services.ocr_service import OCRService
from services.ai_parser_service import AIParserService
from services.correction_service import CorrectionService
from services.export_service import category_label, parse_items
from services.invoice_fields import to_number

class InvoiceService:
    @classmethod
    def recognize(cls, image_file):
        """
        負責整合 QR Code 辨識與 AI-OCR 辨識的流程
        1. 先進行圖片預處理
        2. 嘗試 QR Code 辨識
        3. 若失敗，啟動 AI-OCR 辨識
        """
        if not image_file:
            return {"error": "未提供圖片檔案"}

        # 先進行圖片預處理
        # process_image = ImageService.preprocess_image(image_file)
        process_image = cls._preprocess(image_file)

        # 1. 嘗試 QR Code 辨識
        qr_data = QRService.decode_qrcode(process_image)
        if qr_data:
            result = AIParserService.parse(qr_data)
            result["成功"] = True
            return result

        # 2. 若失敗，啟動 AI-OCR 辨識
        if not qr_data:
            print("❌ QR Code 辨識失敗，啟動 AI-OCR 辨識")
            ocr_data = OCRService.ocr_process(process_image)
            if not ocr_data:
                return {
                "成功": False,
                "文件類型": "unknown",
                "分類": "OTHER",
                "細分類": "UNKNOWN",
                "訊息": "無法辨識圖片",
                }
            ocr_data = CorrectionService.correct_text(ocr_data)
            result = AIParserService.parse(ocr_data)
            result["成功"] = True
            return result

    @staticmethod
    def _preprocess(file_storage):
        """
        將上傳的檔案轉換為臨時檔案，並返回其路徑
        """
        suffix = os.path.splitext(file_storage.filename or ".jpg")[1]
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                suffix=suffix, delete=False
            ) as temp:
                file_storage.save(temp)
                temp_path = temp.name
            return ImageService.preprocess_image(temp_path)
        finally:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)

    @staticmethod
    def describe(after77, total_amount, sales_amount, total_item_count, right_qr_read=None):
        """
        整理成畫面要顯示的明細，掃描結果與已儲存的發票共用。
        right_qr_read：剛掃描時是否讀到右方 QR Code；已儲存的發票不知道，傳入 None
        """
        items = [
            {"品項": name, "數量": quantity, "單價": price, "小計": subtotal, "分類": category_label(name)}
            for name, quantity, price, subtotal in parse_items(after77)
        ]
        total, sales = to_number(total_amount), to_number(sales_amount)
        # 店家的系統無法分開稅額時，銷售額會記成 0，不是真的 0 元
        sales = sales or None
        tax = total - sales if total and sales else None
        # 超過 5% 代表總金額被改過或讀錯，寧可不顯示（多容許 1 元的進位差）
        if tax is not None and not 0 < tax <= sales * 0.05 + 1:
            tax = None

        reminders = []
        expected = to_number(total_item_count) or 0
        missing = expected - len(items)
        if missing > 0:
            reason = {
                True: "發票的 QR Code 放不下所有品項，其餘請看紙本。",
                False: "右邊的 QR Code 沒有讀到，請把兩個 QR Code 都拍清楚再試一次；不重拍也可以儲存。",
                None: "其餘品項請看紙本。",
            }[right_qr_read]
            reminders.append(f"這張發票共有 {expected} 項，還有 {missing} 項沒有讀到。{reason}")

        subtotals = [item["小計"] for item in items if item["小計"] is not None]
        if len(subtotals) < len(items):
            reminders.append(f"有 {len(items) - len(subtotals)} 項的數量或單價沒有讀到，請看紙本。")
        items_total = to_number(round(sum(subtotals), 2)) if subtotals else None
        # 有些店家的單價未稅，品項合計會等於銷售額
        if subtotals and total is not None and all(
                abs(items_total - amount) >= 1 for amount in (total, sales) if amount is not None):
            reminders.append(f"品項小計加起來是 {items_total:,} 元，總金額是 {total:,} 元。"
                             "可能是折扣、稅額或有品項沒讀到，不一定是錯誤，請對照紙本。")

        return {
            "品項": items,
            "品項合計": items_total,
            "總金額": total,
            "銷售額": sales,
            "稅額": tax,
            "整張分類": category_label(" ".join(item["品項"] for item in items)) if items else None,
            "提醒": reminders,
        }
