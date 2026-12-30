# services/qr_service.py
import re
from pyzbar.pyzbar import decode
from models.data_models.qr_model import QRCodeInfo

class QRService:
    # 77 碼之後的開頭：:營業人使用區:品項筆數:品項總筆數:編碼:
    ITEM_HEADER = re.compile(r':[^:]*:(\d+):(\d+):(\d):')

    @staticmethod
    def decode_qrcode(img):
        # 使用 pyzbar 進行解碼
        barcodes = decode(img)

        # # -- 測試用讀取解碼結果 --
        # for barcode in barcodes:
        #     # 條碼的內容 (型態為 bytes，需以 utf-8 解碼成字串)
        #     barcode_data = barcode.data.rstrip()
        #     # 條碼的類型 (例如: 'QRCODE', 'CODE128')
        #     barcode_type = barcode.type
        #     barcode_rect = barcode.rect
        #     barcode_polygon = barcode.polygon
        #     barcode_points = [(point.x, point.y) for point in barcode_polygon]
        #     barcode_orientation = barcode.orientation
        #     barcode_quality = barcode.quality

        #     print(f"型態: {barcode_type}\n內容: {barcode_data}\n頂點座標: {barcode_points}\n矩形座標: {barcode_rect}\n方向: {barcode_orientation}\n品質: {barcode_quality}")

        # 先使用 UTF-8 嘗試解碼所有 QR Code，並過濾掉太短的資料
        # ----- 1. QR Code 原始資料-----
        raw_qrs = []    
        for obj in barcodes:
            try:
                data = obj.data.decode('utf-8').rstrip()  # 嘗試以 UTF-8 解碼
                # 過濾掉太短的資料
                if len(data) >= 8:
                    raw_qrs.append(data)
            except Exception:
                continue
        print(f"services/qr_service.py QRService.decode() - 解出 {len(raw_qrs)} QR codes")
        print(f"decoded QR codes:\n{raw_qrs}")

        # ----- 2. 找出台灣發票主要 QR Code -----
        # 避免 find_main_qr() 回傳 None 時，直接導致 reInfo() 報錯 
        main_qr = QRService.find_main_qr(raw_qrs)
        if main_qr is None:
            return None

        # ----- 3. 使用既有的台灣發票規則 -----
        info = QRService.reInfo(main_qr)
        if not info:
            return None

        return QRService.to_dict(info)  # 將 QRCodeInfo 物件轉換成前端可用的字典格式

    @staticmethod
    def find_main_qr(raw_qrs):
        # 過濾出符合電子發票格式的 QR Code
        """
        從多個 QR Code 中找出電子發票主資料 QR

        判斷條件：
        - 長度 >= 77
        - 包含電子發票格式
        """
        for qr in raw_qrs:
            if len(qr) >= 77 and re.match(r'^[A-Z]{2}\d{8}', qr):
                return qr.rstrip()  # 去除可能的換行符號
        print("❌ 未偵測到符合電子發票格式的 QR Code")
        return None

    # ==========================
    # 判斷 QR Code 的編碼方式，並進行相應的解碼
    # ==========================
    @staticmethod
    def recode(x):      # 判別 0 , 1 , 2 是否為 Big5, UTF-8, Base64
        print("-----From barcode.data.decode('utf-8')----- \n", x)
        y = int(QRService.ITEM_HEADER.match(x, 77).group(3))
        if y == 0:
            try:
                print('-----big5 decoded!!-----')
                x=x.encode('shift-jis').decode('big5')
                print(x)
                return x
            except:
                print('not decodeable')
            finally:
                return x
        elif y == 1:
            print('-----utf-8 decoded!!-----')
            return x
        elif y == 2:
            print('undefined decode: base64')
            return x

        # ==========================
        # 將 QR Code 的資料解析成 QRCodeInfo 物件，並轉換成前端可用的字典格式
        # ==========================
    @staticmethod
    def reInfo(main_qr):
        # 台灣發票 QR Code 的固定格式解析
        x=QRService.recode(main_qr) # 判別0,1,2 是否為utf-8, base64, big5
        recieve = x[:10]
        recieve_date = x[10:17]
        recieve_randam = x[17:21]
        recieve_sale_Hex = x[21:29]
        recieve_sale = str(int(recieve_sale_Hex, 16))
        recieve_total_sale_Hex = x[29:37]
        recieve_total_sale = str(int(recieve_total_sale_Hex, 16))
        recieve_buyer_invoice_num = x[37:45]
        if recieve_buyer_invoice_num == "00000000":
            recieve_buyer_invoice_num = "一般消費者"
        recieve_seller_invoice_num = x[45:53]
        recieve_AESencode = x[53:77]
        # 第 77碼之後的資料，依照冒號分隔，並將空字串過濾掉
        after77 = x[77:]
        z = [i for i in after77.split(':') if i != ""]
        recieve_free_usage = z[0]
        recieve_Item = z[1]
        recieve_totle_Item = z[2]
        codetype = z[3]
        if codetype == '0': codetype = 'Big5'
        elif codetype == '1': codetype = 'UTF-8'
        elif codetype =='2': codetype = 'Base64'

        # print("發票字軌(10位)    : " + self.recieve)
        # print("發票開立日期 (7位): " + self.recieve_date)
        # print("隨機碼 (4位)      : " + self.recieve_randam)
        # print("銷售額 (8位)      : " + self.recieve_sale + " 元")
        # print("總計額 (8位)      : " + self.recieve_total_sale + " 元")
        # print("買方統一編號 (8位): " + self.recieve_buyer_invoice_num)
        # print("賣方統一編號 (8位): " + self.recieve_seller_invoice_num)
        # print("加密驗證資訊(24位): " + self.recieve_AESencode)
        # print("營業人使用區(10位): " + self.recieve_free_usage)
        # print("品目筆數          : " + self.recieve_Item)
        # print("品目總筆數        : " + self.recieve_totle_Item)
        # =======span 鎖定品目比數後方資料彙整=======
        x = x[QRService.ITEM_HEADER.match(x, 77).end():].split(":")
        # print(x)
        # =======split 將資料變成list一一拆解=======
        # =======將list依照[1, 3, 5]的資料連接=======
        items=' '.join(x[0:len(x):3])
        item_quantity=' '.join(x[1:len(x):3])
        items_price=' '.join(x[2:len(x):3])
        # print(items, item_quantity, items_price)
        return QRCodeInfo(
            recieve,
            recieve_date,
            recieve_randam,
            recieve_sale,
            recieve_total_sale,
            recieve_buyer_invoice_num,
            recieve_seller_invoice_num,
            recieve_AESencode,
            after77,
            recieve_free_usage,
            recieve_Item,
            recieve_totle_Item,
            codetype,
            items,
            item_quantity,
            items_price
            )

    @staticmethod
    def split_items(after77):
        """ 將 77 碼之後的原始資料拆成 [(品名, 數量, 單價)]，品名可包含空格 """
        header = QRService.ITEM_HEADER.match(after77 or "")
        if not header:
            return []
        parts = after77[header.end():].split(":")
        triples = zip(parts[0::3], parts[1::3], parts[2::3])
        return [(name.strip(), quantity, price) for name, quantity, price in triples if name.strip()]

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