# services/invoice_item_service.py
"""
發票明細：把 OCR 文字 / QR 內容拆成逐項明細，並逐項分類。

每一筆明細：
    {"品名": str, "數量": float, "單價": float, "金額": float, "分類": "飲食", "細分類": "菜錢"}
"""
import re

CATEGORIES = {
    "FOOD": "飲食",
    "CLOTHING": "衣物",
    "MEDICAL": "醫藥/衛生",
    "HOUSING": "住(租金/房貸)",
    "HOUSEHOLD_GOODS": "生活物品",
    "TRANSPORT": "行(交通費/油錢)",
    "EDUCATION": "教育(學費)",
    "ENTERTAINMENT": "娛樂(場地門票)",
    "FINANCE": "理財",
    "OTHER": "其它",
}

# (主分類, 細分類, 關鍵字)。要新增品項時，把關鍵字加在這裡即可。
RULES = [
    ("FOOD", "菜錢", "菜 蔬 甘藍 花椰 蘿蔔 番茄 馬鈴薯 地瓜 洋蔥 蔥 薑 蒜 蒜頭 椒 菇 筍 瓜 豆腐 玉米 "
                     "水果 蘋果 香蕉 芭樂 葡萄 橘子 柳丁 檸檬 鳳梨 奇異果 草莓 "
                     "肉 牛排 豬 雞 雞腿 雞胸 魚 鮭魚 蝦 蛋 雞蛋 米 白米 麵 麵條 麵粉 醬油 沙拉油 鹽 "
                     "蛋餅 蛋餅皮 水餃 吐司 麵包 vegetable fruit beef pork chicken fish egg rice bread"),
    ("FOOD", "飲料", "飲料 可樂 汽水 咖啡 拿鐵 美式 茶 紅茶 綠茶 奶茶 果汁 豆漿 豆奶 牛奶 鮮奶 鮮乳 優酪乳 "
                     "礦泉水 啤酒 酒 coffee latte tea juice milk cola coke beer water"),
    ("FOOD", "零食", "零食 餅乾 鬆餅 蘇打餅 派 蛋糕 巧克力 糖果 糖 洋芋片 堅果 冰淇淋 布丁 果凍 "
                     "cookie cookies chocolate candy chips cake"),
    ("FOOD", "餐廳", "便當 餐 套餐 飯 火鍋 漢堡 披薩 飯糰 三明治 壽司 burger pizza sandwich meal"),
    ("HOUSEHOLD_GOODS", "衛生紙", "衛生紙 面紙 紙巾 濕紙巾 tissue"),
    ("HOUSEHOLD_GOODS", "雜貨", "清潔劑 清潔 洗碗精 洗衣精 洗衣粉 洗髮精 洗髮乳 沐浴乳 香皂 牙膏 牙刷 "
                                "垃圾袋 購物袋 塑膠袋 袋 杯 盤 電池 毛巾 shampoo soap detergent battery"),
    ("HOUSEHOLD_GOODS", "電器品", "電器 電扇 電鍋 吹風機 燈泡 充電器"),
    ("MEDICAL", None, "藥 藥膏 感冒藥 口罩 酒精 維他命 維生素 益生菌 魚油 OK繃 掛號費 mask vitamin"),
    ("CLOTHING", None, "衣 上衣 外套 褲 襪 鞋 帽 內衣 shirt pants shoes socks jacket"),
    ("TRANSPORT", "油錢", "汽油 柴油 無鉛 加油 gasoline diesel"),
    ("TRANSPORT", "停車費", "停車 停車費 parking"),
    ("TRANSPORT", "悠遊卡", "悠遊卡 一卡通 加值"),
    ("TRANSPORT", "高鐵票", "高鐵"),
    ("TRANSPORT", "台鐵票", "台鐵 臺鐵"),
    ("TRANSPORT", "計程車", "計程車 taxi"),
    ("TRANSPORT", "eTag", "etag"),
    ("HOUSING", "水電", "水費 電費"),
    ("HOUSING", "瓦斯", "瓦斯"),
    ("HOUSING", "電視網路", "網路費 第四台"),
    ("HOUSING", "管理費", "管理費"),
    ("EDUCATION", None, "學費 書 書籍 教材 文具 筆 筆記本 book pen"),
    ("ENTERTAINMENT", "電影票", "電影 電影票 movie"),
    ("ENTERTAINMENT", "設施入場券", "門票 入場券 ticket"),
    ("FINANCE", "保險", "保險 保費"),
]
_KEYWORDS = [(kw.lower(), code, sub) for code, sub, kws in RULES for kw in kws.split()]

# OCR 偶爾把繁體認成對應的簡體 / 異體字。只收一對一、不會誤傷的字。
_TRADITIONAL = str.maketrans(
    "税额随总计单价数销铅别无号码张发买卖条鸡鱼虾猪饼纸饮乐红绿苹黄卫",
    "稅額隨總計單價數銷鉛別無號碼張發買賣條雞魚蝦豬餅紙飲樂紅綠蘋黃衛",
)

_MONEY = r"\d{1,3}(?:[,.]\d{3})+|\d+(?:\.\d{1,2})?"
_TAX = r"\s*(?:TX|T|元)?"
_CJK_OR_WORD = re.compile(r"[\u4e00-\u9fff]|[A-Za-z]{3,}")
# 只有數字的明細列： [貨號] 數量[x] 單價 金額 [TX]
_DETAIL = re.compile(rf"(?:(?P<code>\d{{4,}})\s+)?(?P<qty>\d+(?:\.\d+)?)\s*[xX×*]?\s+"
                     rf"\$?(?P<price>{_MONEY})\s+\$?(?P<amount>{_MONEY}){_TAX}")
# 同一列： 品名 數量[x] 單價 金額 [TX]
_INLINE = re.compile(rf"(?P<name>.*?\S)\s+(?P<qty>\d+(?:\.\d+)?)\s*[xX×*]?\s+"
                     rf"\$?(?P<price>{_MONEY})\s+\$?(?P<amount>{_MONEY}){_TAX}")
# 同一列、沒有單價： 品名 1Q 65TX（Q 常被認成 0）
_NO_PRICE = re.compile(rf"(?P<name>.*?\S)\s+(?P<qty>\d+)(?:Q|0|個|入|x|X)\s+\$?(?P<amount>{_MONEY})\s*TX?")
_NOT_ITEM = re.compile(r"總計|合計|小計|總金額|稅額|銷售額|應付|實付|找零|現金|信用卡|禮券|發票|統編|賣方|買方|"
                       r"隨機碼|會員|累計|扣點|電話|日期|時間|單價|序號?\d|\d:\d\d")


def to_traditional(text):
    return text.translate(_TRADITIONAL)


def to_amount(value):
    """ '1,420' / '3.346'（逗號被認成句點）→ 1420 / 3346 """
    value = str(value).strip()
    if re.fullmatch(r"\d{1,3}(?:[,.]\d{3})+", value):
        value = re.sub(r"[,.]", "", value)
    number = float(value.replace(",", ""))
    return int(number) if number.is_integer() else number


def classify_item(name):
    """
    回傳 (主分類代碼, 細分類)。
    中文品名的主體在後面（葡萄乾「鬆餅」、蛋黃「派」），所以取位置最後的關鍵字；同位置取較長者。
    """
    text = name.lower()
    best, result = (-1, 0), ("OTHER", None)
    for keyword, code, sub in _KEYWORDS:
        if keyword.isascii():
            found = [m.end() for m in re.finditer(rf"(?<![a-z]){re.escape(keyword)}(?![a-z])", text)]
            end = found[-1] if found else -1
        else:
            start = text.rfind(keyword)
            end = start + len(keyword) if start >= 0 else -1
        if end >= 0 and (end, len(keyword)) > best:
            best, result = (end, len(keyword)), (code, sub)
    return result


def _item(name, qty, price, amount):
    code, sub = classify_item(name)
    return {"品名": name, "數量": qty, "單價": price, "金額": amount,
            "分類": CATEGORIES[code], "細分類": sub}


def _consistent(qty, price, amount):
    return abs(qty * price - amount) <= max(1, amount * 0.01)


def parse_text(text):
    """ OCR 文字（一列一行）→ 明細 """
    items, previous = [], ""
    for row in to_traditional(text).splitlines():
        row = re.sub(r"\s+", " ", row).strip()
        name = previous
        previous = row
        if m := _DETAIL.fullmatch(row):
            if not _CJK_OR_WORD.search(name) or _NOT_ITEM.search(name):
                continue
        elif _NOT_ITEM.search(row):
            continue
        elif m := _INLINE.fullmatch(row) or _NO_PRICE.fullmatch(row):
            name = m["name"]
            if not _CJK_OR_WORD.search(name):
                continue
        else:
            continue
        qty, amount = to_amount(m["qty"]), to_amount(m["amount"])
        if not qty:
            continue
        price = to_amount(m["price"]) if "price" in m.groupdict() else to_amount(round(amount / qty, 2))
        if _consistent(qty, price, amount):
            items.append(_item(name, qty, price, amount))
    return items or _parse_fuel(to_traditional(text))


def _parse_fuel(text):
    """ 加油站的標籤式明細：油品:95無鉛汽油 / 原單價:28.2元 數量:45.51公升 / 金額:1283元 """
    name = re.search(r"油品\s*[:：]\s*(\S+)", text)
    price = re.search(r"單價\s*[:：]\s*(\d+(?:\.\d+)?)", text)
    qty = re.search(r"數量\s*[:：]\s*(\d+(?:\.\d+)?)", text)
    amount = re.search(rf"金額\s*[:：]\s*({_MONEY})", text)
    if not (name and price and qty and amount):
        return []
    return [_item(name[1], float(qty[1]), float(price[1]), to_amount(amount[1]))]


def parse_qr(after77):
    """ 電子發票 QR 第 77 碼之後（:自用區:筆數:總筆數:編碼:品名:數量:單價:...）→ 明細 """
    parts = [p.strip() for p in str(after77 or "").strip(":").split(":")][4:]
    items = []
    for name, qty, price in zip(parts[0::3], parts[1::3], parts[2::3]):
        try:
            qty, price = float(qty), float(price)
        except ValueError:
            continue
        amount = round(qty * price)
        items.append(_item(name, to_amount(qty), to_amount(price), amount))
    return items


def summarize(items):
    """ 依主分類加總，格式對應前端 landing.js 的 renderCategories，金額大的在前 """
    groups = {}
    for item in items:
        group = groups.setdefault(item["分類"], {"category": item["分類"], "amount": 0, "item": []})
        group["amount"] += item["金額"]
        group["item"].append(item["品名"])
    result = sorted(groups.values(), key=lambda g: -g["amount"])
    return [{**g, "item": "、".join(g["item"])} for g in result]


def format_items(items):
    """ 存進 InvoiceRecord.items_detail 的文字，一項一行，在編輯頁也看得懂 """
    return "\n".join(
        " | ".join(str(item.get(key) if item.get(key) is not None else "")
                   for key in ("品名", "數量", "單價", "金額", "分類", "細分類"))
        for item in items
    )
