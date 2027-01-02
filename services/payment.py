# services/payment.py
"""
付款方式。單據上存的就是畫面看到的文字，例如「現金」、「刷卡-2483中信」；
信用卡清單 (PaymentCard) 只用來選擇，之後刪掉卡片，存過的單據不會改變。
"""
import re
import unicodedata

CASH, E_PAY, TRANSFER, AUTO_DEBIT, CREDIT_CARD = "現金", "電子支付", "轉帳", "自動扣繳", "信用卡"
METHODS = {
    CASH: "現金",
    E_PAY: "電子支付（悠遊卡、LINE Pay 等）",
    TRANSFER: "轉帳（自己轉）",
    AUTO_DEBIT: "自動扣繳（銀行代扣）",
    CREDIT_CARD: "信用卡（不記是哪一張）",
}

# 繳費週期（invoice_records.billing_cycle）：固定帳單多久繳一次，跟用什麼付無關；NULL 是「不是固定帳單」
BILLING_CYCLES = {
    "monthly": ("每月", 1),
    "bimonthly": ("每兩個月", 2),
    "quarterly": ("每季", 3),
    "halfyear": ("每半年", 6),
    "yearly": ("每年", 12),
}
NOT_A_BILL = "不是固定帳單"


def cycle_label(cycle):
    """'monthly' → 每月；沒有或看不懂時回傳 None"""
    return BILLING_CYCLES[cycle][0] if cycle in BILLING_CYCLES else None


def cycle_months(cycle):
    """一期有幾個月；沒有或看不懂時回傳 None"""
    return BILLING_CYCLES[cycle][1] if cycle in BILLING_CYCLES else None
NEW_CARD = "新增信用卡"        # 表單選這個時，另外填末四碼和名稱
UNKNOWN = "沒有記"

BANKS = {name: re.compile(pattern, re.I) for name, pattern in {
    "中信": r"中國信託|中信|CTBC", "富邦": r"富邦|FUBON", "國泰": r"國泰|CATHAY", "玉山": r"玉山|E\.? ?SUN",
    "台新": r"[台臺]新|TAISHIN", "永豐": r"永豐|SINOPAC", "聯邦": r"聯邦(?:銀行|商業)|UNION BANK",
    "第一": r"第一(?:銀行|商業)|FIRST BANK", "華南": r"華南", "彰銀": r"彰化(?:銀行|商業)|彰銀", "兆豐": r"兆豐",
    "合庫": r"合作金庫|合庫", "台銀": r"[台臺]灣銀行|[台臺]銀", "土銀": r"土地銀行|土銀", "遠東": r"遠東(?:國際|商業|銀行)|遠銀",
    "星展": r"星展|DBS", "滙豐": r"[匯滙]豐|HSBC", "新光": r"新光(?:銀行|商業)", "元大": r"元大", "凱基": r"凱基|KGI",
    "樂天": r"樂天(?:信用卡|國際|銀行)", "上海": r"上海(?:商業|商銀|銀行)", "台企": r"[台臺]灣企銀|[台臺]灣中小企業",
}.items()}
BRANDS = {name: re.compile(pattern, re.I) for name, pattern in {
    "JCB": r"(?<![A-Z])JCB", "VISA": r"(?<![A-Z])VISA", "Mastercard": r"(?<![A-Z])MASTER", "美國運通": r"美國運通|AMEX|AMERICAN EXPRESS",
    "銀聯": r"銀聯|UNION ?PAY",
}.items()}

_CARD_WORD = re.compile(r"信用卡|刷卡|簽帳|卡號|授權碼|[末後][四4]碼|\bCARD\b|VISA|MASTER|JCB|AMEX", re.I)
_OTHER_NUMBER = re.compile(r"會員|貴賓|電話|手機|載具|點數|訂單|悠遊|一卡通|ICASH|愛金|禮[物券]卡|禮券|統[一編]|身[分份]證", re.I)
_CARD_LABEL = re.compile(r"卡號|[末後][四4]碼|CARD ?(?:NO|NUMBER)", re.I)
_LAST_FOUR = [re.compile(pattern, re.I) for pattern in (
    # ****-****-****-2483、5432 10** **** 2483，連接線常被讀成底線或點；後面不可以再接一組卡號數字
    r"[X*•●#·]{2,}[X*•●#·_. \-]*(\d{4})(?!-?\d)(?! \d{4}(?![\d/.\-年]))",
    r"[末後][四4]碼\D{0,8}(\d{4})(?!\d)",
    r"(?:信用卡|刷卡)(?:-|\()(\d{4})(?!\d)",
)]
_FULL_NUMBER = re.compile(r"(?:卡號|CARD ?(?:NO|NUMBER))[^\dX*]{0,6}((?:\d[ -]?){12,15}\d|\d{4})(?! ?[-\dX*•●#·])", re.I)

_AMOUNT = r"[^\d\n]{0,8}[1-9]\d*"
_USED = {
    CASH: re.compile(rf"(?:現金|CASH){_AMOUNT}|找[零錢]{_AMOUNT}", re.I),
    E_PAY: re.compile(rf"(?:悠遊卡|一卡通|ICASH|愛金卡|LINE ?PAY|街口|全支付|全盈|[台臺]灣PAY|電子支付|行動支付){_AMOUNT}", re.I),
    CREDIT_CARD: re.compile(rf"(?:信用卡|刷卡){_AMOUNT}", re.I),
    TRANSFER: re.compile(rf"(?:轉帳|匯款){_AMOUNT}"),
    AUTO_DEBIT: re.compile(rf"(?:自動扣繳|自動扣款){_AMOUNT}"),
}
_NAMED = {
    CASH: re.compile(r"現金|CASH", re.I),
    E_PAY: re.compile(r"悠遊卡|一卡通|ICASH|愛金卡|LINE ?PAY|街口|全支付|全盈|[台臺]灣PAY|電子支付|行動支付", re.I),
    CREDIT_CARD: re.compile(r"信用卡|刷卡", re.I),
    TRANSFER: re.compile(r"轉帳|匯款"),
    AUTO_DEBIT: re.compile(r"自動扣繳|自動扣款"),
}
_PAYMENT_LABEL = re.compile(r"(?:付款|支付|結帳|付費|交易)(?:方式|工具|別|類別)")
# 廣告、餘額和退款說明，不是這次怎麼付錢
_NOT_THIS_TIME = re.compile(r"滿|享|優惠|回饋|贈|折[扣抵價]|活動|辦卡|餘額|加值|退[款貨]|請勿|恕不|無法|□|☐")


def card_label(last4, name):
    """2483、中信秀泰 → 刷卡-2483中信秀泰；名稱是英文時中間空一格"""
    return f"刷卡-{last4}{' ' if name and name[0].isascii() else ''}{name}"


def read_payment(text, is_card_slip=False):
    """
    從單據文字判斷付款方式，回傳 {"方式", "末四碼", "卡名"}；沒有把握時方式是 None。
    卡名是單據上的銀行或卡別，有可能是店家刷卡機的銀行，要讓使用者確認。
    """
    lines = unicodedata.normalize("NFKC", text or "").split("\n")
    # 標籤和號碼有時分成兩行
    lines = [f"{line} {after}" if _CARD_LABEL.search(line) and not re.search(r"\d", line) else line
             for line, after in zip(lines, [*lines[1:], ""])]
    mentions_card = any(_CARD_WORD.search(line) and not _NOT_THIS_TIME.search(line) for line in lines)
    last_fours = {found for line in lines if not _OTHER_NUMBER.search(line) for found in _last_fours(line)}

    ways = {way for line in lines if not _NOT_THIS_TIME.search(line) for way in METHODS
            if _USED[way].search(line) or (_PAYMENT_LABEL.search(line) and _NAMED[way].search(line))}
    if is_card_slip or (last_fours and mentions_card):
        ways.add(CREDIT_CARD)
    if len(ways) != 1:                                      # 沒有寫，或同時有好幾種，讓使用者選
        return {"方式": None, "末四碼": None, "卡名": None}
    [way] = ways
    is_known = way == CREDIT_CARD and len(last_fours) == 1
    return {"方式": way, "末四碼": last_fours.pop() if is_known else None,
            "卡名": _card_name(lines) if way == CREDIT_CARD else None}


def _last_fours(line):
    found = [number for pattern in _LAST_FOUR for number in pattern.findall(line)]
    return found or [number[-4:] for number in _FULL_NUMBER.findall(line)]


def _card_name(lines):
    """單據上唯一的銀行；沒有就用唯一的卡別。寫明發卡銀行的那一行優先"""
    issuer = [line for line in lines if re.search(r"發卡", line)]
    usable = [line for line in lines if not _NOT_THIS_TIME.search(line)]
    for names, where in ((BANKS, issuer), (BANKS, usable), (BRANDS, usable)):
        found = [name for name, pattern in names.items() if any(pattern.search(line) for line in where)]
        if len(found) == 1:
            return found[0]
    return None


def choose_payment(clue, cards):
    """read_payment 的結果對照信用卡清單，回傳表單要先填好的內容；清單裡沒有的卡，先填在「新增信用卡」"""
    last4 = clue["末四碼"]
    if not last4:
        return {"付款方式": clue["方式"]}
    same = [card for card in cards if card.last4 == last4]
    if len(same) > 1:                                       # 剛好有兩張末四碼相同，用銀行分辨
        same = [card for card in same if clue["卡名"] and clue["卡名"] in card.name]
    if len(same) == 1:
        return {"付款方式": same[0].label}
    if any(card.last4 == last4 for card in cards):
        return {"付款方式": None}
    return {"付款方式": NEW_CARD, "新卡末四碼": last4, "新卡名稱": clue["卡名"]}
