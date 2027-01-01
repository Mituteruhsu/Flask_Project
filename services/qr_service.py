# services/qr_service.py
import base64
import binascii
import itertools
import re
import time
from PIL import Image, ImageOps
from pyzbar.pyzbar import ZBarSymbol, decode
try:
    import zxingcpp         # 第二套解碼器：zbar 讀不到時再試，對模糊、歪斜的照片比較有辦法
except ImportError:
    zxingcpp = None
from models.data_models.qr_model import QRCodeInfo
from services.invoice_fields import to_number

class QRService:
    """
    台灣電子發票有左右兩個 QR Code：
    - 左方：77 碼固定欄位 + :營業人使用區:品項筆數:品項總筆數:編碼: + 前面幾個品項
    - 右方：以 ** 開頭，接續左方放不下的內容
    """
    # 左方的 77 碼：號碼 10、日期 7、隨機碼 4、銷售額與總計額（十六進位）各 8、買賣方統編各 8、加密資訊 24
    HEADER = re.compile(r'[A-Z]{2}\d{8}\d{7}.{4}[0-9A-Fa-f]{16}.{40}')
    # 77 碼之後的開頭：:營業人使用區:品項筆數:品項總筆數:編碼:
    ITEM_HEADER = re.compile(r':([^:]*):(\d+):(\d+):(\d)(?::|$)')
    RIGHT_MARK = "**"
    CODE_TYPES = {"0": "Big5", "1": "UTF-8", "2": "Base64"}
    # 重試時放大後的長邊上限；一般手機照片（4032）放大 1.5 倍，小照片仍然放大 2 倍
    ENLARGE_LIMIT = 6000

    @staticmethod
    def decode_qrcode(img):
        """ 讀取照片中的發票 QR Code，沒有左方 QR Code 時回傳 None """
        lefts, rights = QRService._read_codes(img)
        if not lefts or not rights:
            # 收據上的 QR Code 很小，少讀到一個時放大再試一次
            # 先轉灰階再放大（zbar 本來就只看灰階），記憶體只要彩色的三分之一；長邊最多放大到 ENLARGE_LIMIT
            scale = min(2.0, QRService.ENLARGE_LIMIT / max(img.size))
            gray = img.convert("L")
            bigger = gray.resize((round(img.width * scale), round(img.height * scale)), Image.BICUBIC) if scale > 1 else gray
            del gray
            retried = QRService._read_codes(bigger)
            del bigger
            lefts, rights = lefts or retried[0], rights or retried[1]
        if (not lefts or not rights) and zxingcpp is not None:
            retried = QRService._read_harder(img, need_left=not lefts)
            lefts, rights = lefts or retried[0], rights or retried[1]
        print(f"QR Code：左方 {len(lefts)} 個，右方 {len(rights)} 個")
        if not lefts:
            return None

        # 照片裡有多張發票時，無法確定哪個右方屬於哪張，寧可不合併
        right = rights[0] if len(lefts) == 1 and len(rights) == 1 else None
        result = QRService.to_dict(QRService.reInfo(lefts[0], right))
        result["已讀右方QR"] = right is not None
        result["照片中發票數"] = max(len(lefts), len(rights))
        return result

    @staticmethod
    def _read_codes(img):
        """ 回傳 (左方內容, 右方內容)。偵測到的先後順序不固定，因此依內容判斷左右 """
        texts = []
        for barcode in decode(img, symbols=[ZBarSymbol.QRCODE]):
            try:
                text = barcode.data.decode("utf-8").rstrip()
            except UnicodeDecodeError:
                continue
            if text not in texts:
                texts.append(text)
        return ([text for text in texts if QRService.HEADER.match(text)],
                [text for text in texts if text.startswith(QRService.RIGHT_MARK)])

    # ==========================
    # zxing：zbar 讀不到時再試
    # ==========================
    # 找左方 QR Code 的時間上限（秒）；大部分照片幾次就找到，找不到時不要讓使用者等太久
    SEARCH_SECONDS = 8

    @staticmethod
    def _read_harder(img, need_left):
        """
        用 zxing 再讀一次。熱感紙上的 QR Code 常印得糊、照片也常有點斜，
        讀到右方卻讀不到左方時，照著右方的位置與大小，到它左邊把那一塊拉正再讀
        """
        gray = img.convert("L")
        found = zxingcpp.read_barcodes(ImageOps.autocontrast(gray, cutoff=2), formats=zxingcpp.BarcodeFormat.QRCode)
        texts = [QRService._zxing_text(code) for code in found]
        lefts = [text for text in texts if QRService.HEADER.match(text)]
        rights = [text for text in texts if text.startswith(QRService.RIGHT_MARK)]
        if need_left and not lefts:
            for code, text in zip(found, texts):
                if text.startswith(QRService.RIGHT_MARK):
                    left = QRService._left_of(gray, code.position)
                    if left:
                        lefts.append(left)
                        break
        return lefts, rights

    @staticmethod
    def _zxing_text(code):
        """ 跟 zbar 一樣交回文字；不是 UTF-8 時先用 latin-1 保留原始位元組，之後 _fix_text 會再還原 """
        try:
            return code.bytes.decode("utf-8").rstrip()
        except UnicodeDecodeError:
            return code.bytes.decode("latin-1").rstrip()

    @staticmethod
    def _left_of(gray, position):
        """
        左右兩個 QR Code 一樣大、並排印在同一列。把右方的四個角往左平移（中間空隙的比例不固定，逐一嘗試），
        再把左右兩邊的角稍微挪動，補回照片斜拍造成的變形，每次都拉成正方形後解碼
        """
        point = lambda p: (float(p.x), float(p.y))
        tl, tr, br, bl = (point(p) for p in (position.top_left, position.top_right,
                                              position.bottom_right, position.bottom_left))
        side = ((tr[0] - tl[0]) ** 2 + (tr[1] - tl[1]) ** 2) ** 0.5
        nudge = side * 0.015
        deadline = time.monotonic() + QRService.SEARCH_SECONDS
        for gap in (0.3, 0.25, 0.35, 0.2, 0.4, 0.15, 0.45):
            top = ((tr[0] - tl[0]) * (1 + gap), (tr[1] - tl[1]) * (1 + gap))
            bottom = ((br[0] - bl[0]) * (1 + gap), (br[1] - bl[1]) * (1 + gap))
            corners = [(tl[0] - top[0], tl[1] - top[1]), (tr[0] - top[0], tr[1] - top[1]),
                       (br[0] - bottom[0], br[1] - bottom[1]), (bl[0] - bottom[0], bl[1] - bottom[1])]
            for shifts in itertools.product((0, -nudge, nudge), repeat=4):
                if time.monotonic() > deadline:
                    return None
                moved = [(x + dx, y) for (x, y), dx in zip(corners, shifts)]
                cx, cy = sum(x for x, _ in moved) / 4, sum(y for _, y in moved) / 4
                # 四周留一點空白；Image.QUAD 的順序是左上、左下、右下、右上
                quad = [(cx + (x - cx) * 1.1, cy + (y - cy) * 1.1) for x, y in (moved[0], moved[3], moved[2], moved[1])]
                square = gray.transform((410, 410), Image.QUAD, tuple(v for xy in quad for v in xy), Image.BICUBIC)
                for code in zxingcpp.read_barcodes(ImageOps.autocontrast(square, cutoff=2),
                                                   formats=zxingcpp.BarcodeFormat.QRCode):
                    text = QRService._zxing_text(code)
                    if QRService.HEADER.match(text):
                        return text
        return None

    # ==========================
    # 文字編碼
    # ==========================
    @staticmethod
    def _fix_text(text, code):
        """
        QR Code 沒有註明編碼，解碼工具 (zbar) 只能用猜的，常把中文猜成日文或其他編碼而變成亂碼。
        這裡還原成原本的位元組，再用正確的編碼讀一次；無法確定時保留原文。
        """
        def reread(encoding, guesses=("shift_jis", "cp932", "latin-1")):
            for guess in guesses:
                try:
                    fixed = text.encode(guess).decode(encoding)
                    fixed.encode("cp950")       # 還原後必須是繁體中文會用到的字
                    return fixed
                except UnicodeError:
                    continue
            return None

        if text.isascii():
            return text
        if code == "0":
            try:
                text.encode("cp950")
                return text                     # 都是 Big5 的字，代表沒有猜錯
            except UnicodeError:
                return reread("cp950") or text
        return reread("utf-8", ("shift_jis", "cp932", "latin-1", "big5", "cp950")) or text

    @staticmethod
    def _decode_base64(text):
        """ 還原 Base64 的品項內容；不是 Base64 (例如已經還原過) 時原樣回傳 """
        compact = re.sub(r"\s", "", text).rstrip("=")
        if not compact or not re.fullmatch(r"[A-Za-z0-9+/]+", compact):
            return text
        # 只讀到左方時，內容可能斷在一半，捨去最後不完整的部分
        if len(compact) % 4 == 1:
            compact = compact[:-1]
        try:
            raw = base64.b64decode(compact + "=" * (-len(compact) % 4))
        except binascii.Error:
            return text
        for encoding in ("utf-8", "cp950"):
            for cut in range(4):
                try:
                    decoded = raw[:len(raw) - cut].decode(encoding)
                except UnicodeDecodeError:
                    continue
                return decoded if ":" in decoded else text
        return text

    # ==========================
    # 品項內容
    # ==========================
    @staticmethod
    def _triples(body):
        parts = [part.strip() for part in body.split(":")]
        return list(zip(parts[0::3], parts[1::3], parts[2::3]))

    @staticmethod
    def _score(body):
        """ 數量與單價都是數字的品項數，減去對不齊的品項數 """
        rows = [row for row in QRService._triples(body) if any(row)]
        good = sum(bool(name) and None not in (to_number(quantity), to_number(price))
                   for name, quantity, price in rows)
        return good - (len(rows) - good)

    @staticmethod
    def _merge_body(left, right, code):
        """ 接上右方 QR Code 的內容。右方無法辨識時，仍保留左方的品項 """
        right = right[len(QRService.RIGHT_MARK):].strip()
        if code == "2":
            joined = QRService._decode_base64(left + right)
            if joined != left + right:
                return joined
            left, right = QRService._decode_base64(left), QRService._decode_base64(right)
        else:
            left, right = QRService._fix_text(left, code), QRService._fix_text(right, code)
        if not right:
            return left
        # 左方可能斷在品項之間，也可能斷在品名或數字中間；選擇最對得齊的接法
        candidates = (left + right, left.rstrip(":") + ":" + right.lstrip(":"), left)
        return max(candidates, key=QRService._score)

    @staticmethod
    def split_items(after77):
        """ 將 77 碼之後的原始資料拆成 [(品名, 數量, 單價)]，品名可包含空格 """
        header = QRService.ITEM_HEADER.match(after77 or "")
        if not header:
            return []
        body, code = after77[header.end():], header.group(4)
        # 以前儲存的發票可能還是 Base64 或亂碼，讀取時一併還原
        body = QRService._decode_base64(body) if code == "2" else QRService._fix_text(body, code)
        return [row for row in QRService._triples(body) if row[0]]

    @staticmethod
    def reInfo(main_qr, right_qr=None):
        """ 解析左方 QR Code 的固定格式，並接上右方 QR Code 的品項 """
        x = main_qr
        after77 = x[77:]
        free_usage = item_count = total_count = code = ""
        header = QRService.ITEM_HEADER.match(after77)
        if header:
            free_usage, item_count, total_count, code = header.groups()
            body = QRService._merge_body(after77[header.end():], right_qr or QRService.RIGHT_MARK, code)
            after77 = f":{free_usage}:{item_count}:{total_count}:{code}:{body}"
        items = QRService.split_items(after77)
        buyer = x[37:45]
        return QRCodeInfo(
            recieve=x[:10],
            recieve_date=x[10:17],
            recieve_randam=x[17:21],
            recieve_sale=str(int(x[21:29], 16)),
            recieve_total_sale=str(int(x[29:37], 16)),
            recieve_buyer_invoice_num="一般消費者" if buyer == "00000000" else buyer,
            recieve_seller_invoice_num=x[45:53],
            recieve_AESencode=x[53:77],
            after77=after77,
            recieve_free_usage=free_usage,
            recieve_Item=item_count,
            recieve_totle_Item=total_count,
            codetype=QRService.CODE_TYPES.get(code, code),
            items=' '.join(name for name, _, _ in items),
            item_quantity=' '.join(quantity for _, quantity, _ in items),
            items_price=' '.join(price for _, _, price in items),
        )

    # ==========================
    # QRCodeInfo → API Data
    # ==========================
    @staticmethod
    def to_dict(info: QRCodeInfo):
        # 將 QRCodeInfo 物件的屬性，轉換成「前端直接可以拿來跑迴圈」的中文欄位字典
        return {"發票號碼": info.recieve,
                "開立日期": info.recieve_date,
                "隨機碼": info.recieve_randam,
                "銷售額": info.recieve_sale,
                "推算總金額": info.recieve_total_sale,
                "買方統編": info.recieve_buyer_invoice_num,
                "賣方統編": info.recieve_seller_invoice_num,
                "AES加密": info.recieve_AESencode,
                "77個字元後的資料": info.after77,
                "營業人使用區": info.recieve_free_usage,
                "品項筆數": info.recieve_Item,
                "品項總筆數": info.recieve_totle_Item,
                "編碼類型": info.codetype,
                "品項明細": info.items,
                "品項數量": info.item_quantity,
                "品項單價": info.items_price,
                "辨識方法": "QR Code",
                }
