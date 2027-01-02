"""用 8 碼家庭代碼或 QR 碼加入家庭。執行方式：python -m pytest tests"""
import hashlib
import hmac
import re
from datetime import datetime, timedelta

import pytest
import zxingcpp
from PIL import Image

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, save  # noqa: F401
from test_join import count, fresh_limits, member  # noqa: F401
from test_solo_family import records_of, solo_user
from core.database import db
from database.models.family.family import Family
from database.models.family.family_invitation import (CODE_ALPHABET, FamilyInvitation, format_code, hash_code,
                                                      new_code, normalize_code)
from database.models.family.family_member import FamilyRole
from routes.join_bp import WRONG_CODE
from utils import rate_limit

CODE = re.compile(r'id="familyCode"[^>]*>([^<]+)</span>')
LINK = re.compile(r'value="(http://localhost/join/[\w-]+)"')


def invite(owner, relation="son"):
    """ 產生邀請，回傳（顯示的代碼, 完整連結, 整頁） """
    page = owner.post("/family/invite", data={"relation": relation}, follow_redirects=True).get_data(as_text=True)
    return CODE.search(page).group(1), LINK.search(page).group(1), page


def enter(client, code):
    return client.post("/join/code", data={"code": code})


def join_by_code(client, code, nickname="小美"):
    entered = enter(client, code)
    assert entered.status_code == 302 and entered.location == "/join/code/confirm"
    return client.post("/join/code/confirm", data={"nickname": nickname})


def invitation():
    with app.app_context():
        return FamilyInvitation.query.one()


def set_code_expiry(moment):
    with app.app_context():
        row = FamilyInvitation.query.one()
        row.code_expires_at = moment
        db.session.commit()


# ==================== 代碼格式 ====================
def test_code_uses_eight_unambiguous_characters():
    assert not set("0O1ILU") & set(CODE_ALPHABET) and len(CODE_ALPHABET) == 30
    codes = {new_code() for _ in range(500)}
    assert len(codes) == 500
    assert all(len(code) == 8 and set(code) <= set(CODE_ALPHABET) for code in codes)
    assert format_code("K7QM3XPA") == "K7QM-3XPA"
    # 大小寫、空白、「-」、全形都可以
    for typed in ("K7QM-3XPA", "k7qm3xpa", " k7qm - 3xpa ", "ｋ７ＱＭ－３ＸＰＡ", "K7QM 3XPA"):
        assert normalize_code(typed) == "K7QM3XPA"


def test_invite_page_shows_code_qr_and_link_only_once():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    code, link, page = invite(mom, "daughter")
    assert re.fullmatch(f"[{CODE_ALPHABET}]{{4}}-[{CODE_ALPHABET}]{{4}}", code)
    assert "給女兒的邀請做好了" in page and "<svg" in page.split('class="qr-box"')[1] and "24 小時" in page and "7 天" in page
    assert '<meta name="referrer" content="same-origin">' in page and '<meta name="robots" content="noindex">' in page
    again = mom.get("/family/invite")
    assert again.headers["Cache-Control"] == "no-store"
    text = again.get_data(as_text=True)
    assert code not in text and link not in text and 'class="qr-box"' not in text      # 離開後就看不到了
    assert re.search(r"女兒｜代碼 \d+ 月 \d+ 日 \d\d:\d\d 到期｜連結 \d{4}-\d\d-\d\d 到期", text)


def test_code_is_stored_only_as_a_keyed_hash():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    code, _, _ = invite(mom)
    plain = normalize_code(code)
    row = invitation()
    key = app.config["SECRET_KEY"]
    key = key.encode() if isinstance(key, str) else key
    assert row.code_hash == hmac.new(key, plain.encode(), hashlib.sha256).hexdigest()
    assert row.code_hash != hashlib.sha256(plain.encode()).hexdigest()       # 不是單純雜湊，沒有金鑰算不出來
    values = [str(getattr(row, column.name)) for column in FamilyInvitation.__table__.columns]
    assert not any(plain in value or code in value for value in values)
    with app.app_context():
        assert hash_code(code.lower()) == row.code_hash


# ==================== 用代碼加入 ====================
@pytest.mark.parametrize("relation, role", [("son", FamilyRole.CHILD), ("spouse", FamilyRole.PARENT)])
def test_solo_person_joins_by_code_and_brings_their_records(relation, role):
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    save(mom)                                                   # AB12345678
    amy = solo_user("amy")
    save(amy)                                                   # 同一張，加入後放進垃圾桶
    save(amy, 發票號碼="CD12345678", 已確認=True)
    code, link, _ = invite(mom, relation)

    entered = enter(amy, " " + code.lower().replace("-", " ") + " ")
    assert entered.location == "/join/code/confirm"
    token = link.rsplit("/", 1)[1]
    assert token not in entered.location and code not in entered.location
    confirm = amy.get("/join/code/confirm").get_data(as_text=True)
    assert "加入「許家」" in confirm and "你自己的帳本有 2 張單據" in confirm and token not in confirm
    assert '<meta name="robots" content="noindex">' in confirm
    assert member("amy")[0] == "amy的家"                       # 按「加入家庭」前不會加入

    joined = amy.post("/join/code/confirm", data={"nickname": "小美"}, follow_redirects=True)
    assert "歡迎加入「許家」" in joined.text and "1 張發票家人已經存過" in joined.text
    assert member("amy") == ("許家", relation, role, "小美")
    assert count(Family) == 1
    assert records_of("amy") == {"AB12345678": (None, True), "CD12345678": (None, False)}
    assert "CD12345678" in mom.get("/user/invoices").text


def test_code_and_link_are_one_invitation_used_once():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    code, link, _ = invite(mom)
    assert join_by_code(solo_user("amy"), code).location == "/user/"
    assert app.test_client().get(link).status_code == 404       # 用代碼之後連結也失效
    assert WRONG_CODE in enter(solo_user("bob"), code).text
    assert member("bob")[0] == "bob的家"

    code, link, _ = invite(mom)
    assert solo_user("cat").post(link, data={"nickname": "小貓"}).location == "/user/"
    assert WRONG_CODE in enter(solo_user("dan"), code).text       # 用連結之後代碼也失效
    assert member("cat")[0] == "許家" and member("dan")[0] == "dan的家"


def test_code_confirmed_but_used_by_someone_else_first():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    code, link, _ = invite(mom)
    amy = solo_user("amy")
    enter(amy, code)
    assert solo_user("bob").post(link, data={"nickname": "小寶"}).location == "/user/"
    late = amy.post("/join/code/confirm", data={"nickname": "小美"}, follow_redirects=True)
    assert WRONG_CODE in late.text and member("amy")[0] == "amy的家"


def test_code_expires_after_a_day_but_the_link_still_works():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    code, link, _ = invite(mom)
    row = invitation()
    assert timedelta(hours=23, minutes=59) < row.code_expires_at - datetime.now() <= timedelta(hours=24)
    assert timedelta(days=6, hours=23) < row.expires_at - datetime.now() <= timedelta(days=7)

    set_code_expiry(datetime.now() - timedelta(seconds=1))
    amy = solo_user("amy")
    assert WRONG_CODE in enter(amy, code).text
    assert "代碼已過期" in mom.get("/family/invite").text
    assert amy.get(link).status_code == 200
    assert amy.post(link, data={"nickname": "小美"}).location == "/user/"
    assert member("amy")[0] == "許家"


def test_code_that_expires_on_the_confirm_page_is_refused():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    code, _, _ = invite(mom)
    amy = solo_user("amy")
    enter(amy, code)
    set_code_expiry(datetime.now() - timedelta(seconds=1))
    refused = amy.post("/join/code/confirm", data={"nickname": "小美"})
    assert refused.location == "/join/code" and member("amy")[0] == "amy的家"


def test_wrong_code_says_the_same_thing_and_reveals_no_family():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    add_user("dad", "許家", FamilyRole.PARENT)
    used, _, _ = invite(mom, "daughter")
    join_by_code(solo_user("amy"), used)
    cancelled, _, _ = invite(mom, "daughter")
    with app.app_context():
        mom_client_id = FamilyInvitation.query.one().id
    mom.post(f"/family/invite/{mom_client_id}/cancel")
    expired, _, _ = invite(mom, "daughter")
    set_code_expiry(datetime.now() - timedelta(minutes=1))

    guesser = solo_user("bob")
    pages = [enter(guesser, typed) for typed in ("ZZZZ-ZZZZ", used, cancelled, expired, "K7QM-3XP", "0OIL1U00")]
    assert {page.status_code for page in pages} == {200}
    for page in pages:
        text = page.get_data(as_text=True)
        assert "代碼不對或已過期" in text
        assert "許家" not in text and "女兒" not in text and "媽媽" not in text
    # 沒有先輸入正確代碼，不能直接打開確認頁
    assert guesser.get("/join/code/confirm").location == "/join/code"
    assert member("bob")[0] == "bob的家"


def test_member_of_a_bigger_family_cannot_join_by_code():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    dad = add_user("dad", "林家", FamilyRole.PARENT)
    add_user("sis", "林家", FamilyRole.CHILD)
    code, _, _ = invite(mom)
    enter(dad, code)
    assert "不能再加入別的家庭" in dad.post("/join/code/confirm", data={"nickname": "x"}).text
    assert member("dad")[0] == "林家"
    assert join_by_code(solo_user("amy"), code).location == "/user/"       # 代碼沒有用掉


# ==================== 猜錯的次數限制 ====================
def test_ten_wrong_codes_lock_that_person_for_fifteen_minutes():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    code, _, _ = invite(mom)
    amy = solo_user("amy")
    for _ in range(10):
        assert WRONG_CODE in enter(amy, "ZZZZ-ZZZZ").text
    blocked = enter(amy, code)                                  # 正確的也先擋下
    assert blocked.status_code == 429 and "試太多次了，請 15 分鐘後再試" in blocked.text
    assert "許家" not in blocked.text and member("amy")[0] == "amy的家"
    assert join_by_code(solo_user("bob"), code).location == "/user/"      # 別人不受影響
    # 猜錯不影響同一個來源的登入
    login = app.test_client().post("/auth/login", data={"identifier": "admin", "password": "admin123"})
    assert login.location == "/dashboard/"


def test_two_hundred_wrong_codes_an_hour_pause_codes_for_everyone():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    code, link, _ = invite(mom)
    for index in range(20):                                     # 20 個人各猜錯 10 次
        guesser = add_user(f"g{index}")
        for _ in range(10):
            enter(guesser, "ZZZZ-ZZZZ")
    amy = solo_user("amy")
    blocked = enter(amy, code)
    assert blocked.status_code == 429 and "人太多" in blocked.text and member("amy")[0] == "amy的家"
    assert amy.post(link, data={"nickname": "小美"}).location == "/user/"     # 連結不受影響


def test_site_wide_count_survives_a_flood_of_other_keys(monkeypatch):
    monkeypatch.setattr(rate_limit, "MAX_KEYS", 50)
    with app.test_request_context():
        for _ in range(200):
            rate_limit.record("join_code", key=rate_limit.SITE)
        for index in range(60):                                 # 很多不同的來源
            rate_limit.record("join_code", key=f"user:{index}")
        assert rate_limit.is_blocked("join_code", 200, 3600, key=rate_limit.SITE)
        assert len(rate_limit._attempts) <= 52
        # 原本以來源 IP 計算的用法不變
        for _ in range(3):
            rate_limit.record("login")
        assert rate_limit.is_blocked("login", 3, 900) and not rate_limit.is_blocked("login", 4, 900)


# ==================== QR 碼 ====================
def decode_svg(svg):
    """ 把內嵌的 SVG 畫成圖片，用 zxing 讀出 QR 碼內容 """
    size = int(re.search(r'viewBox="0 0 (\d+) \d+"', svg).group(1))
    scale = 8
    image = Image.new("L", (size * scale, size * scale), 255)
    for x, y, run in re.findall(r"M(\d+) (\d+)h(\d+)v1h-\d+z", svg):
        x, y, run = int(x), int(y), int(run)
        image.paste(0, (x * scale, y * scale, (x + run) * scale, (y + 1) * scale))
    return [result.text for result in zxingcpp.read_barcodes(image)]


def test_qr_code_on_the_invite_page_opens_the_join_link():
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    code, link, page = invite(mom)
    svg = re.search(r'<div class="qr-box">(<svg.*?</svg>)</div>', page, re.S).group(1)
    assert 'aria-label="邀請連結的 QR 碼"' in svg and "http" not in svg.replace("http://www.w3.org/2000/svg", "")
    assert decode_svg(svg) == [link]                            # QR 碼裡是完整連結，不是代碼
    assert app.test_client().get(link.replace("http://localhost", "")).status_code == 200


# ==================== 誰能產生、在哪裡輸入 ====================
@pytest.mark.parametrize("role", [FamilyRole.CHILD, FamilyRole.VIEWER])
def test_children_and_viewers_cannot_create_invites(role):
    add_user("mom", "許家", FamilyRole.PARENT)
    other = add_user("kid", "許家", role)
    assert other.get("/family/invite").status_code == 403
    assert other.post("/family/invite", data={"relation": "son"}).status_code == 403
    assert count(FamilyInvitation) == 0
    assert 'action="/join/code"' not in other.get("/family/members").text


def test_code_box_is_offered_to_people_who_can_join():
    amy = solo_user("amy")
    for path in ("/family/members", "/family/settings", "/account"):
        assert 'action="/join/code"' in amy.get(path).text, path
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    add_user("dad", "許家", FamilyRole.PARENT)
    for path in ("/family/members", "/family/settings", "/account"):
        assert 'action="/join/code"' not in mom.get(path).text, path
    page = amy.get("/join/code").text
    assert 'autocapitalize="characters"' in page and '<meta name="robots" content="noindex">' in page


def test_logged_out_person_logs_in_or_registers_then_comes_back_to_the_code_page():
    guest = app.test_client()
    sent = guest.get("/join/code")
    assert sent.status_code == 302 and sent.location.startswith("/auth/login?next=%2Fjoin%2Fcode")
    login_page = guest.get(sent.location).text
    assert "/auth/register?next=/join/code" in login_page
    registered = guest.post("/auth/register?next=/join/code", data={
        "username": "newbie", "email": "newbie@example.com", "password": "long-password", "confirm": "long-password"})
    assert registered.location == "/join/code"
    mom = add_user("mom", "許家", FamilyRole.PARENT)
    code, _, _ = invite(mom)
    assert join_by_code(guest, code).location == "/user/" and member("newbie")[0] == "許家"
    # 註冊後導回的網址只接受站內路徑
    other = app.test_client().post("/auth/register?next=//evil.example", data={
        "username": "other", "email": "other@example.com", "password": "long-password", "confirm": "long-password"})
    assert other.location == "/user/"
