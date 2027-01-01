# services/ai_parser_service.py
import re
import unicodedata
from collections import Counter
from datetime import date, timedelta

from services.payment import read_payment

class AIParserService:
    """
    AI / Parser Service

    責任：
    1. QR / OCR 統一格式
    2. 文件大分類
    3. 發票欄位解析
    4. 商品/消費細分類
    """

    # ======================================================
    # 第一層：文件分類（特徵加權）
    # ======================================================
    DOCUMENT_TYPES = {
        "invoice": "發票",
        "receipt": "收據",
        "detail": "明細",
        "triplicate": "三聯單",
        "credit_card": "信用卡刷卡收據",
        "payment": "付款/繳費單",
        "order": "訂單",
        "unknown": "未知文件",
    }

    # 每種文件: [(正則, 權重), ...]，同一特徵只計一次分
    DOCUMENT_RULES = {
        "invoice": [
            (r"(?<![A-Za-z])[A-Z]{2}[- ]?\d{8}(?!\d)", 8),      # 發票號碼；不是 TID 12345678 這種代號
            (r"(?<!免用)(?<!免開)統一發票", 6),
            (r"電子發票", 6),
            (r"[二三]聯式", 6),
            (r"銷售額", 3),
            (r"隨機碼|<GUI>", 4),             # 補充：電子發票特有
        ],
        "receipt": [
            (r"收據", 6),
            (r"免[用開]統一發票", 6),
            (r"receipt", 5),
            (r"合計", 2),
        ],
        "credit_card": [
            (r"授權碼|auth(?:orization)?\.?\s?code", 8),
            (r"卡號|card\s?no", 7),
            (r"刷卡", 6),
            (r"visa|master\s?card|mastercard", 4),
        ],
        "detail": [
            (r"品項|品名", 3),
            (r"數量", 3),
            (r"單價", 3),
            (r"小計", 2),
            (r"商品數小計", 12),
        ],
        "triplicate": [
            (r"三聯單", 10),
            (r"(送貨|出貨|估價|維修|工作|請款|簽收)單", 10),
        ],
        # 以下兩組使用者未提供，是我補的起手值，請依實際單據調整
        "payment": [
            (r"繳費|繳款", 6),
            (r"應繳", 5),
            (r"銷帳編號|虛擬帳號", 6),
            (r"繳費期限|截止日", 3),
        ],
        "order": [
            (r"訂單", 6),
            (r"訂購|訂貨", 4),
            (r"出貨|配送|收件", 3),
        ],
    }

    # 文件類型 → 單據種類 (document_kinds)；unknown 不在裡面，由使用者自己選
    KIND_OF_TYPE = {
        "invoice": "invoice",
        "receipt": "receipt",
        "payment": "receipt",
        "triplicate": "triplicate",
        "credit_card": "other",
        "order": "other",
        "detail": "other",
    }

    QR_INVOICE_SCORE = 10     # 台灣發票 QR
    MIN_SCORE = 6             # 最高分低於此值 → unknown
    # 同分時的優先順序（越前面越優先）
    TIE_PRIORITY = ["invoice", "credit_card", "triplicate", "payment",
                    "order", "receipt", "detail"]

    @staticmethod
    def _extract_text(data):
        """ 把 str / dict 統一轉成可比對的純文字 """
        if isinstance(data, str):
            print("傳入的資料為字串，已自動包裝成 dict")
            return data
        if isinstance(data, dict):
            print("傳入的資料為 dict，已自動轉換成純文字")
            return " ".join(str(v) for v in data.values() if v)
        return str(data)

    @classmethod
    def _score_document(cls, data):
        """ 回傳 {文件類型: 分數}，方便除錯與調整權重 """
        text = cls._extract_text(data).translate(cls.TRADITIONAL)
        scores = {
            doc_type: sum(
                weight for pattern, weight in rules
                if re.search(pattern, text, re.I)
            )
            for doc_type, rules in cls.DOCUMENT_RULES.items()
        }
        # 台灣發票 QR：結構化來源，直接加分
        if isinstance(data, dict) and data.get("辨識方法") == "QR Code":
            scores["invoice"] += cls.QR_INVOICE_SCORE
        return scores

    @classmethod
    def classify_document(cls, data):
        """ 只負責計分與決策，回傳 DOCUMENT_TYPES 的 key """
        if not data:
            return "unknown"

        scores = cls._score_document(data)
        print(f"執行 _score_document，計分結果: {scores}")
        reached = {t: s for t, s in scores.items() if s >= cls.MIN_SCORE}
        # 品名、數量、單價這些欄位標題，收據和送貨單上也有；看得出是別種單據時就不算明細
        if len(reached) > 1:
            reached.pop("detail", None)
        if not reached:
            return "unknown"

        # 取最高分；同分依 TIE_PRIORITY 決定
        best_score = max(reached.values())
        print(f"最高分: {best_score}")
        candidates = [t for t, s in reached.items() if s == best_score]
        candidates.sort(key=cls.TIE_PRIORITY.index)
        print(f"同分候選: {candidates}，依優先順序排序後: {candidates}")
        return candidates[0]

    # ======================================================
    # 第二層：統一資料解析
    # ======================================================

    @classmethod
    def parse(cls, data):
        """
        QR / OCR 統一入口。
        """
        if not data:
            return {
                "文件類型": "unknown",
                "分類": "OTHER",
                "細分類": "UNKNOWN",
                "辨識方法": "NONE",
            }

        if isinstance(data, str):
            data = {"辨識方法": "AI-OCR", "text": data}
            print("傳入的資料為字串，已自動包裝成 dict")

        document_type = cls.classify_document(data)

        # QR 已經由 QRService 按台灣規則解析完畢
        if data.get("辨識方法") == "QR Code":
            result = dict(data)
        else:
            result = cls._parse_ocr(data)

        result["文件類型"] = cls.DOCUMENT_TYPES[document_type]
        # 有發票號碼（QR Code 一定有）就是發票，刷卡買的發票才不會被當成刷卡單
        has_number = result["發票號碼"] != cls.NOT_FOUND
        result["單據種類"] = "invoice" if has_number else cls.KIND_OF_TYPE.get(document_type)

        if result["辨識方法"] == "AI-OCR":
            result["付款線索"] = read_payment(result["OCR文字"], document_type == "credit_card")
            shop = cls.find_shop(result["OCR文字"])
            if shop:
                result["店名"] = shop

        # ==================================================
        # 第三層：細分類
        # ==================================================
        result.update(
            cls.classify_detail(result)
        )

        return result

    # ======================================================
    # OCR → 統一發票資料
    # ======================================================

    @classmethod
    def _parse_ocr(cls, data):
        if isinstance(data, dict):
            text = data.get("text", "")
        else:
            text = str(data)

        invoice_number = cls._parse_invoice_number(text)
        total_amount = cls._parse_amount(text)

        return {
            "發票號碼": invoice_number,
            "開立日期": cls._parse_date(text),
            "推算總金額": total_amount,
            "OCR文字": text,
            "辨識方法": "AI-OCR",
        }

    NOT_FOUND = "未偵測到"

    # 看起來像發票字軌，其實是 "NO 12345678"、"ID 12345678" 這類編號的開頭
    NOT_INVOICE_PREFIX = {"NO", "ID", "SN"}

    @classmethod
    def _parse_invoice_number(cls, text):
        # 前後不可再接英數字，避免 "TEL 22345678" 或更長的編號被截成發票號碼
        text = unicodedata.normalize("NFKC", text).upper()
        numbers = {
            f"{prefix}-{digits}"
            for prefix, digits in re.findall(
                r"(?<![A-Z0-9])([A-Z]{2}) ?-? ?(\d{8})(?!\d)", text)
            if prefix not in cls.NOT_INVOICE_PREFIX
        }
        return cls._only_one(numbers)

    @classmethod
    def _only_one(cls, candidates):
        """ 只有一個候選值才採用；互相矛盾時寧可留空，不猜 """
        return next(iter(candidates)) if len(candidates) == 1 else cls.NOT_FOUND

    # ------------------------------------------------------
    # 日期
    # ------------------------------------------------------
    # 日期後面若緊黏著時間 (2026/01/0613:58)，仍可切開
    _END = r"(?:(?!\d)|(?=\d{2}:\d{2}))"
    # 每個樣式以 y / m / d 命名年月日。
    # 年月日必須寫完整，因此電子發票的期別「115年01-02月」不會被當成日期。
    DATE_PATTERNS = [re.compile(p) for p in (
        # 2026/01/06、115-01-06
        r"(?<![\d/.-])(?P<y>20\d{2}|1\d{2}) ?(?P<s>[-/.]) ?(?P<m>\d{1,2}) ?(?P=s) ?(?P<d>\d{1,2})" + _END,
        # 115年1月6日
        r"(?<!\d)(?P<y>20\d{2}|1\d{2}) ?年 ?(?P<m>\d{1,2}) ?月 ?(?P<d>\d{1,2})(?!\d)",
        # 01/06/2026 (月/日/年)
        r"(?<![\d/.-])(?P<m>\d{1,2}) ?(?P<s>[-/.]) ?(?P<d>\d{1,2}) ?(?P=s) ?(?P<y>20\d{2})" + _END,
        # OCR 常把斜線看成 7 或 1 (0170672026)；後面緊接時間才採用，避免誤認一般編號
        r"(?<!\d)(?P<m>\d{2})[/71](?P<d>\d{2})[/71](?P<y>20\d{2})(?= ?\d{2}:\d{2})",
        r"(?<!\d)(?P<y>20\d{2})[/71](?P<m>\d{2})[/71](?P<d>\d{2})(?= ?\d{2}:\d{2})",
    )]
    # 這些行上的日期不是消費日期
    OTHER_DATE_LINE = re.compile(r"期限|有效|到期|截止|兌換|活動|製造|保固|請於|~")
    # 有時間或日期標籤的行，最可能是消費日期
    PURCHASE_DATE_LINE = re.compile(r"\d{1,2}:\d{2}|日期|時間|交易|開立")

    @classmethod
    def _parse_date(cls, text):
        """ 一律回傳西元 YYYYMMDD """
        labelled, others = set(), set()
        for line in unicodedata.normalize("NFKC", text).split("\n"):
            if cls.OTHER_DATE_LINE.search(line):
                continue
            found = labelled if cls.PURCHASE_DATE_LINE.search(line) else others
            for pattern in cls.DATE_PATTERNS:
                for match in pattern.finditer(line):
                    day = cls._to_valid_date(match["y"], match["m"], match["d"])
                    if day:
                        found.add(day)
        return cls._only_one(labelled or others)

    @staticmethod
    def _to_valid_date(year, month, day):
        """ 不存在的日期、未來的日期都視為辨識錯誤，回傳 None """
        year = int(year) + (1911 if len(year) == 3 else 0)
        try:
            value = date(year, int(month), int(day))
        except ValueError:
            return None
        # 多容許一天，避免伺服器時區比台灣慢
        if value > date.today() + timedelta(days=1):
            return None
        return value.strftime("%Y%m%d")

    # ------------------------------------------------------
    # 總金額
    # ------------------------------------------------------
    # OCR 模型常把繁體標籤認成簡體（「繳」幾乎都認成「缴」）
    TRADITIONAL = str.maketrans("总额计应实缴费统单据发联货请维价订电", "總額計應實繳費統單據發聯貨請維價訂電")

    # 「總計」是含稅後的金額，「合計」在三聯式發票是未稅金額，所以分開
    TOTAL_LABEL = r"總 ?金 ?額|總 ?計(?: ?金 ?額)?|總 ?額|發票金額|應付(?:總額|金額)?|GRAND TOTAL"
    SUM_LABEL = r"合 ?計(?: ?金 ?額)?|(?<![A-Z])TOTAL(?: AMOUNT)?"
    AMOUNT_LABEL = r"^\W*(?:交易|消費|刷卡|付款|支付|結帳|訂單)?金 ?額"
    PAID_LABEL = r"實付(?:金額)?"
    # 標籤前面出現這些字，代表不是這張單據的消費總額
    NOT_TOTAL = re.compile(r"抵|折|優惠|稅|銷售|點數|紅利|累計|累積|數量|件數|找零|餘額|SUB", re.I)
    # 標籤與數字之間只能有標點、幣別與括號註記，不可跨過其他文字
    AMOUNT_GAP = r"(?:\([^)\d\n]{0,10}\)?|NT|TWD|新[台臺]幣|[\s:=*$])*"
    # 台幣沒有小數，「3.346」「3. 346」是千分位逗號被看成句點
    AMOUNT_NUMBER = re.compile(
        r"(?<![\d.,-])([1-9]\d{0,2}(?:[.,] ?\d{3})+|[1-9]\d{0,6})(?:\.0{1,2})?"
        r"(?!\d|\s*[%.,]|[A-SU-Z])", re.I)
    COUNT_UNIT = re.compile(r"\d+ ?[件項個筆點] ?")

    @classmethod
    def _parse_amount(cls, text):
        """ 只採用標籤旁邊的金額；沒有標籤或數字有疑義時不猜 """
        text = unicodedata.normalize("NFKC", text).translate(cls.TRADITIONAL)
        # 由可信到不可信，找到有金額的一級就停止
        labels = [cls.TOTAL_LABEL]
        if not re.search(r"營業稅(?!籍|編)", text):    # 稅額另計時，「合計」是未稅金額
            labels.append(cls.SUM_LABEL)
        labels.append(cls.AMOUNT_LABEL)
        if not re.search(r"抵[扣用]|折抵", text):      # 折抵後的實付，不是消費總額
            labels.append(cls.PAID_LABEL)

        for label in labels:
            amounts = {cls._amount_after_label(label, line) for line in text.split("\n")}
            amounts.discard(None)
            if amounts:
                # 標籤在但數字讀壞時也停在這裡，不改用較不可信的標籤 (可能是折扣前的金額)
                return cls._only_one(amounts - {cls.NOT_FOUND})
        return cls.NOT_FOUND

    @classmethod
    def _amount_after_label(cls, label, line):
        """ 沒有這個標籤回傳 None；有標籤但數字漏讀或有疑義，回傳「未偵測到」 """
        result = None
        for match in re.finditer(rf"(?:{label}){cls.AMOUNT_GAP}", line, re.I):
            # 只看緊鄰標籤的文字，前一個數字之前屬於別的欄位
            if cls.NOT_TOTAL.search(re.split(r"\d", line[:match.start()])[-1]):
                continue
            amount = cls._read_amount(line, match.end())
            if amount:
                return amount
            if re.match(r"[-.,\d]|$", line[match.end():]):
                result = cls.NOT_FOUND
        return result

    @classmethod
    def _read_amount(cls, line, start):
        # 「合計 3項 120」先跳過數量
        count = cls.COUNT_UNIT.match(line, start)
        if count:
            start = re.compile(cls.AMOUNT_GAP, re.I).match(line, count.end()).end()

        number = cls.AMOUNT_NUMBER.match(line, start)
        if not number:
            return None
        # 後面還有另一個數字 (數量欄、旁邊的另一張收據)：只有緊跟幣別符號的才可信，
        # 而且「3   346」可能是一個金額被拆開，仍然不採用
        rest = line[number.end():]
        if re.match(r"\s+[$\d]", rest):
            has_currency = re.search(r"(?:\$|NT|TWD|幣)\s*$", line[:start], re.I)
            maybe_split = len(number.group()) <= 3 and re.match(r"\s+\d{3}(?!\d)", rest)
            if not has_currency or maybe_split:
                return None
        return re.sub(r"[., ]", "", number.group(1))

    # ======================================================
    # 消費分類
    # ======================================================

    @classmethod
    def classify_detail(cls, data):
        """
        第二階段細分類。

        QRService 不做這件事情。
        """

        text = " ".join([
            str(data.get("品項明細", "")),
            str(data.get("OCR文字", "")),
        ]).lower()

        category = cls._classify_category(text)
        if category == "OTHER":
            # 刷卡單和很多收據沒有品名，改看是哪一家店：只看店名和最上面幾行，
            # 不看整張（「富邦好市多聯名卡」「全聯禮券」不代表是在那家店買的）
            top = "\n".join(str(data.get("OCR文字", "")).splitlines()[:4])
            category = cls.shop_category(" ".join([str(data.get("店名") or ""), top]))

        return {
            "分類": category,
            "細分類": cls._classify_subcategory(text, category),
        }

    # 只要列出關鍵字即可，不必在意順序；同一品名符合多個時的取捨見 _classify_name
    CATEGORY_KEYWORDS = {
        "FOOD": [
            "食品", "餐", "便當", "飲料", "咖啡", "拿鐵", "麵", "飯", "粥", "水果",
            "food", "restaurant",
            "鮮奶", "鮮乳", "牛奶", "牛乳", "奶茶", "奶粉", "奶油", "豆奶", "豆漿", "優格", "優酪乳",
            "起司", "乳酪", "茶", "可樂", "汽水", "雪碧", "果汁", "礦泉水", "氣泡水", "啤酒", "紅酒",
            "菜", "菇", "豆腐", "甘藍", "茼蒿", "甜椒", "蒜", "洋蔥", "番茄", "地瓜", "馬鈴薯", "玉米",
            "蘋果", "香蕉", "芭樂", "葡萄", "柳橙", "檸檬", "芒果", "鳳梨", "西瓜", "草莓", "奇異果",
            "肉", "牛排", "豬排", "雞", "蛋", "魚", "蝦", "香腸", "火腿", "熱狗", "培根",
            "白米", "糙米", "吐司", "土司", "三明治", "漢堡", "披薩", "壽司", "水餃", "鍋貼", "包子",
            "饅頭", "關東煮", "火鍋", "湯", "沙拉", "餅", "蛋糕", "布丁", "冰淇淋", "冰棒", "巧克力",
            "洋芋片", "糖果", "奶糖", "砂糖", "喉糖", "口香糖", "堅果", "蜂蜜", "果醬", "醬油", "沙拉油", "橄欖油", "食鹽",
        ],
        "CLOTHING": [
            "衣", "褲", "鞋", "襪", "服飾", "襯衫", "t恤", "外套", "洋裝", "帽",
            "clothing", "shoes",
        ],
        "MEDICAL": [
            "藥", "醫院", "診所", "醫療", "掛號", "口罩", "維他命", "魚油", "益生菌",
            "ok繃", "繃帶", "medical", "pharmacy",
        ],
        "HOUSING": [
            "房租", "租金", "水費", "電費", "瓦斯", "管理費", "housing",
        ],
        "HOUSEHOLD_GOODS": [
            "日用品", "清潔", "家具", "家用品",
            "衛生紙", "面紙", "紙巾", "餐巾紙", "濾紙", "衛生棉", "尿布", "尿褲",
            "洗衣", "洗衣精", "洗衣粉", "衣領精", "柔軟精", "漂白", "去漬", "香氛", "衣架",
            "洗碗", "洗潔", "洗手", "洗髮", "潤髮", "護髮", "沐浴", "洗面", "香皂", "肥皂",
            "牙膏", "牙刷", "牙線", "漱口水", "刮鬍", "棉花棒", "保險套", "酒精",
            "垃圾袋", "購物袋", "塑膠袋", "夾鏈袋", "保鮮膜", "保鮮盒", "鋁箔", "菜瓜布",
            "餐具", "湯匙", "茶杯", "奶瓶", "菜刀", "毛巾", "拖把", "掃把", "殺蟲", "除濕",
            "電池", "燈泡", "雨傘", "雨衣", "瓦斯罐",
            "貓砂", "貓糧", "狗糧", "飼料", "貓罐頭", "狗罐頭",
        ],
        "TRANSPORT": [
            "加油", "汽油", "柴油", "無鉛", "機油", "停車", "捷運", "高鐵", "台鐵", "臺鐵",
            "火車", "公車", "客運", "車票", "計程車", "過路費", "通行費", "youbike",
            "悠遊卡加值", "一卡通加值", "transport",
        ],
        "EDUCATION": [
            "學費", "書籍", "教材", "教育", "課本", "參考書", "文具", "education",
        ],
        "ENTERTAINMENT": [
            "電影", "遊戲", "娛樂", "ktv", "entertainment",
        ],
        # 不列「銀行」：刷卡單都印有銀行名稱，不代表是金融支出
        "FINANCE": [
            "手續費", "保險", "利息", "金融", "finance",
        ],
    }

    # ======================================================
    # 店名：先找常見的連鎖店，再找刷卡單的「商店名稱」，最後看最上面幾行像不像店名
    # ======================================================

    # (寫在單據上的字, 店名, 分類)。量販店和超商什麼都賣，沒有品名時先算飲食，使用者可以改
    KNOWN_SHOPS = [
        (("全聯",), "全聯福利中心", "FOOD"),
        (("家樂福", "carrefour"), "家樂福", "FOOD"),
        (("好市多", "costco"), "好市多", "FOOD"),
        (("統一超商", "7-eleven", "7eleven"), "7-ELEVEN", "FOOD"),     # 不找 7-11：日期 2027-11 也有
        (("全家便利", "familymart"), "全家便利商店", "FOOD"),             # 不找「全家」：全家人也有
        (("萊爾富", "hi-life"), "萊爾富", "FOOD"),
        (("ok超商", "ok mart", "okmart"), "OK超商", "FOOD"),
        (("美廉社",), "美廉社", "FOOD"),
        (("大潤發", "rt-mart"), "大潤發", "FOOD"),
        (("愛買",), "愛買", "FOOD"),
        (("麥當勞", "mcdonald"), "麥當勞", "FOOD"),
        (("肯德基", "kfc"), "肯德基", "FOOD"),
        (("摩斯", "mos burger"), "摩斯漢堡", "FOOD"),
        (("星巴克", "starbucks"), "星巴克", "FOOD"),
        (("路易莎", "louisa"), "路易莎咖啡", "FOOD"),
        (("85度c", "85°c"), "85度C", "FOOD"),
        (("屈臣氏", "watsons"), "屈臣氏", "HOUSEHOLD_GOODS"),
        (("康是美", "cosmed"), "康是美", "HOUSEHOLD_GOODS"),
        (("寶雅", "poya"), "寶雅", "HOUSEHOLD_GOODS"),
        (("ikea", "宜家"), "IKEA", "HOUSEHOLD_GOODS"),
        (("特力屋",), "特力屋", "HOUSEHOLD_GOODS"),
        (("大樹藥局",), "大樹藥局", "MEDICAL"),
        (("杏一",), "杏一", "MEDICAL"),
        (("台灣中油", "中油公司", "中油加油站"), "台灣中油", "TRANSPORT"),     # 不找「中油」：台中油飯也有
        (("台塑石化",), "台塑石化", "TRANSPORT"),
        (("台灣高鐵", "台灣高速鐵路"), "台灣高鐵", "TRANSPORT"),
        (("uniqlo", "優衣庫"), "UNIQLO", "CLOTHING"),
        (("誠品",), "誠品", "EDUCATION"),
        (("金石堂",), "金石堂", "EDUCATION"),
        (("威秀影城", "vieshow"), "威秀影城", "ENTERTAINMENT"),
    ]

    # 看到這些字就知道是什麼店，但不知道店名
    SHOP_TYPE_KEYWORDS = [
        (("超市", "超商", "量販", "餐廳", "小吃", "麵店", "早餐", "咖啡", "飲料店", "便當"), "FOOD"),
        (("藥局", "藥房", "診所", "醫院"), "MEDICAL"),
        (("加油站",), "TRANSPORT"),
        (("服飾",), "CLOTHING"),
        (("書局", "書店"), "EDUCATION"),
    ]

    SHOP_LABELS = ("特約商店名稱", "商店名稱", "特店名稱", "merchant name", "店名", "商店", "店家")
    SHOP_WORDS = ("店", "門市", "商行", "公司", "餐廳", "超市", "小吃", "藥局", "商店", "食堂", "坊")
    NOT_SHOP_WORDS = ("發票", "收據", "證明聯", "統一編號", "統編", "電話", "tel", "地址", "日期", "時間",
                      "交易", "簽名", "卡號", "金額", "合計", "總計", "銀行", "bank", "機號", "序號", "收銀")

    # 有這些字的行是卡片、禮券、廣告，不是在哪裡買的
    NOT_WHERE_WORDS = ("聯名卡", "信用卡", "禮券", "禮卡", "商品卡", "會員卡", "優惠", "贈品")

    @classmethod
    def _known_shop(cls, text):
        lines = [line for line in text.lower().splitlines()
                 if not any(word in line for word in cls.NOT_WHERE_WORDS)]
        lowered = "\n".join(lines)
        return next(((name, category) for words, name, category in cls.KNOWN_SHOPS
                     if any(word in lowered for word in words)), None)

    @classmethod
    def _looks_like_shop(cls, line):
        line = line.strip(" :：\t")
        lowered = line.lower()
        digits = sum(ch.isdigit() for ch in line)
        return (2 <= len(line) <= 24 and digits <= len(line) // 3
                and not any(word in lowered for word in cls.NOT_SHOP_WORDS))

    @classmethod
    def find_shop(cls, text):
        """OCR 文字裡的店名；看不出來就回傳 None，讓使用者自己填，不要亂猜"""
        if not text:
            return None
        lines = [line.replace("\t", " ").strip() for line in text.splitlines() if line.strip()]
        # 常見連鎖店只看最上面幾行和「商店名稱」那一行，避免卡片、禮券、廣告上的店名
        labelled = [line for line in lines if line.lower().startswith(cls.SHOP_LABELS)]
        known = cls._known_shop("\n".join(lines[:4] + labelled))
        if known:
            return known[0]
        for index, line in enumerate(lines):
            lowered = line.lower()
            label = next((label for label in cls.SHOP_LABELS if lowered.startswith(label)), None)
            if label:
                rest = line[len(label):].strip(" :：")
                candidate = rest or (lines[index + 1] if index + 1 < len(lines) else "")
                if cls._looks_like_shop(candidate):
                    return candidate.strip(" :：")
        for line in lines[:4]:                    # 店名通常印在最上面
            if any(word in line for word in cls.SHOP_WORDS) and cls._looks_like_shop(line):
                return line.strip(" :：")
        return None

    @classmethod
    def shop_category(cls, text):
        """沒有品名時，從店名或店的種類判斷分類；看不出來是 OTHER"""
        known = cls._known_shop(text)
        if known:
            return known[1]
        lowered = text.lower()
        return next((category for words, category in cls.SHOP_TYPE_KEYWORDS
                     if any(word in lowered for word in words)), "OTHER")

    @classmethod
    def _classify_name(cls, name):
        """
        中文品名的主體在最後面 (咖啡濾紙是濾紙、洗衣精是清潔用品)，
        因此取位置最靠後的關鍵字；位置相同時取較長的 (紙尿褲：尿褲 > 褲)。
        """
        matches = [
            (name.rfind(keyword) + len(keyword), len(keyword), category)
            for category, keywords in cls.CATEGORY_KEYWORDS.items()
            for keyword in keywords if keyword in name
        ]
        return max(matches)[2] if matches else None

    @classmethod
    def _classify_category(cls, text):
        """ 逐一判斷每個品名，取最多的分類；同票時依 CATEGORY_KEYWORDS 的順序 """
        # 發票會把短品名印成「鮮 奶」，先把單字合併
        text = re.sub(r"(?<!\S)(\S) +(?=\S(?!\S))", r"\1", text)
        votes = Counter(filter(None, map(cls._classify_name, text.split())))
        return max(cls.CATEGORY_KEYWORDS, key=lambda c: votes[c]) if votes else "OTHER"

    @staticmethod
    def _classify_subcategory(text, category):

        subcategories = {
            "FOOD": {
                "咖啡": "COFFEE",
                "飲料": "DRINK",
                "便當": "MEAL",
                "餐": "RESTAURANT",
            },
            "TRANSPORT": {
                "加油": "FUEL",
                "停車": "PARKING",
                "捷運": "METRO",
                "高鐵": "HSR",
            },
            "MEDICAL": {
                "藥": "MEDICINE",
                "醫院": "HOSPITAL",
                "診所": "CLINIC",
            },
        }

        for keyword, subcategory in subcategories.get(
            category,
            {}
        ).items():

            if keyword.lower() in text:
                return subcategory

        return "OTHER"