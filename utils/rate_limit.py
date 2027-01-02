# utils/rate_limit.py
"""
限制短時間內的嘗試次數，擋下大量亂註冊、猜密碼和猜家庭代碼。
預設以來源 IP 計算；也可以傳 key 改用別的計數，例如每位使用者（"user:5"）或全站共用（SITE）。
次數記在記憶體，重新啟動會歸零；若以後用多個程序或放在代理伺服器後面，要改用共用的儲存方式。
"""
import os
import time
from collections import defaultdict

from flask import request

SITE = "site"            # 全站共用的計數
LONGEST_WINDOW = 3600    # 用到的時間範圍最長一小時，更早的紀錄可以丟掉
MAX_KEYS = 10000         # 避免大量不同來源把記憶體用完

_attempts = defaultdict(list)


def client_ip():
    """
    使用者的 IP。Render 上流量先經過 Cloudflare 和 Render 的負載平衡器，remote_addr 是代理的位址，
    大家會共用同一組次數；這時用 Cloudflare 設定的 CF-Connecting-IP。
    X-Forwarded-For 最左邊的值使用者可以自己填，所以不用。不在 Render 上時照舊用 remote_addr
    """
    if os.environ.get("RENDER"):
        forwarded = request.headers.get("CF-Connecting-IP", "").strip()
        if forwarded:
            return forwarded[:64]
    return request.remote_addr


def _key(action, key):
    return action, client_ip() if key is None else key


def _recent(action, seconds, key=None):
    name, now = _key(action, key), time.monotonic()
    _attempts[name] = [moment for moment in _attempts[name] if now - moment < seconds]
    return _attempts[name]


def is_blocked(action, limit, seconds, key=None):
    return len(_recent(action, seconds, key)) >= limit


def _make_room():
    """ 先丟掉過期的紀錄；還是太多時才清掉其他計數，但保留全站計數，換很多來源也清不掉它 """
    now = time.monotonic()
    for name in [name for name, moments in _attempts.items() if not moments or now - moments[-1] >= LONGEST_WINDOW]:
        del _attempts[name]
    if len(_attempts) > MAX_KEYS:
        for name in [name for name in _attempts if name[1] != SITE]:
            del _attempts[name]


def record(action, key=None):
    if len(_attempts) > MAX_KEYS:
        _make_room()
    _attempts[_key(action, key)].append(time.monotonic())


def reset():
    _attempts.clear()
