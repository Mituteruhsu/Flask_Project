# utils/rate_limit.py
"""
限制同一個來源短時間內的嘗試次數，擋下大量亂註冊和猜密碼。
次數記在記憶體，重新啟動會歸零；若以後用多個程序或放在代理伺服器後面，要改用共用的儲存方式。
"""
import time
from collections import defaultdict

from flask import request

_attempts = defaultdict(list)


def _recent(action, seconds):
    key, now = (action, request.remote_addr), time.monotonic()
    _attempts[key] = [moment for moment in _attempts[key] if now - moment < seconds]
    return _attempts[key]


def is_blocked(action, limit, seconds):
    return len(_recent(action, seconds)) >= limit


def record(action):
    if len(_attempts) > 10000:      # 避免大量不同來源把記憶體用完
        _attempts.clear()
    _attempts[(action, request.remote_addr)].append(time.monotonic())


def reset():
    _attempts.clear()
