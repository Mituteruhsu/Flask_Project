"""照真正的使用者 IP 和帳號計算登入次數"""
import pytest

from utils import rate_limit


@pytest.fixture(autouse=True)
def clean():
    rate_limit.reset()
    yield
    rate_limit.reset()


def test_render_uses_cloudflare_ip_not_the_proxy(monkeypatch):
    from run import app
    monkeypatch.setenv("RENDER", "true")
    with app.test_request_context("/", headers={"CF-Connecting-IP": "203.0.113.5", "X-Forwarded-For": "1.2.3.4, 10.0.0.1"},
                                  environ_base={"REMOTE_ADDR": "10.0.0.2"}):
        assert rate_limit.client_ip() == "203.0.113.5"


def test_outside_render_keeps_remote_addr(monkeypatch):
    from run import app
    monkeypatch.delenv("RENDER", raising=False)
    with app.test_request_context("/", headers={"CF-Connecting-IP": "203.0.113.5"},
                                  environ_base={"REMOTE_ADDR": "10.0.0.2"}):
        assert rate_limit.client_ip() == "10.0.0.2"


def test_people_behind_one_proxy_have_separate_counts(monkeypatch):
    from run import app
    from routes.auth_bp import LOGIN_LIMIT
    monkeypatch.setenv("RENDER", "true")
    with app.test_request_context("/", headers={"CF-Connecting-IP": "203.0.113.5"}, environ_base={"REMOTE_ADDR": "10.0.0.2"}):
        for _ in range(LOGIN_LIMIT[1]):
            rate_limit.record("login")
        assert rate_limit.is_blocked(*LOGIN_LIMIT)
    with app.test_request_context("/", headers={"CF-Connecting-IP": "198.51.100.7"}, environ_base={"REMOTE_ADDR": "10.0.0.2"}):
        assert not rate_limit.is_blocked(*LOGIN_LIMIT)


def test_one_account_is_limited_even_from_many_places(monkeypatch):
    from run import app
    from routes.auth_bp import ACCOUNT_LIMIT
    client = app.test_client()
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", False)
    for number in range(ACCOUNT_LIMIT[1]):
        client.post("/auth/login", data={"identifier": "nobody-here", "password": "wrong"},
                    environ_base={"REMOTE_ADDR": f"10.0.1.{number}"})
    response = client.post("/auth/login", data={"identifier": "nobody-here", "password": "wrong"},
                           environ_base={"REMOTE_ADDR": "10.0.9.9"}, follow_redirects=True)
    assert "嘗試太多次了" in response.get_data(as_text=True)
