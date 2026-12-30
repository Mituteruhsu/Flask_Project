"""家庭帳本測試。執行方式：python -m pytest tests"""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, export, save  # noqa: F401
from core.secret_key import load_secret_key

PROJECT = Path(__file__).resolve().parent.parent


# ==================== 資料安全 ====================
OLD_USERS = """CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(100) NOT NULL UNIQUE,
    email VARCHAR(120) NOT NULL UNIQUE, password_hash VARCHAR(200))"""
OLD_INVOICES = """CREATE TABLE invoice_records (id INTEGER PRIMARY KEY, invoice_num VARCHAR(50) NOT NULL,
    invoice_date VARCHAR(20), total_amount VARCHAR(50), user_id INTEGER NOT NULL)"""


def start_app(database, code="import run"):
    """在獨立程序啟動真正的 app，模擬重新啟動"""
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{database}", "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-c", code], cwd=PROJECT, env=env,
                          capture_output=True, text=True, encoding="utf-8")


def query(database, sql):
    connection = sqlite3.connect(database)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def old_database(path, *statements):
    connection = sqlite3.connect(path)
    for statement in statements:
        connection.execute(statement)
    connection.commit()
    connection.close()
    return path


def test_restart_with_an_older_schema_keeps_every_row(tmp_path):
    database = old_database(
        tmp_path / "old.db", OLD_USERS, OLD_INVOICES,
        "INSERT INTO users VALUES (7, 'mom', 'mom@example.com', 'hash')",
        "INSERT INTO users VALUES (8, 'dad', 'dad@example.com', 'hash')",
        "INSERT INTO invoice_records VALUES (1, 'AB12345678', '2026-01-06', '379', 7)",
        "INSERT INTO invoice_records VALUES (2, 'CD12345678', '2026-01-07', '55', 8)")
    # 透過 app 讀取，確認舊資料仍然看得到（is_deleted 不能是空值）；連續啟動兩次結果相同
    code = ("import run\nfrom database.services.CRUD.services import invoice_service\n"
            "with run.app.app_context():\n"
            "    print('FOUND', [i.invoice_num for i in invoice_service.get_visible_invoices(7)])")
    for _ in range(2):
        result = start_app(database, code)
        assert result.returncode == 0, result.stderr
        assert "FOUND ['AB12345678']" in result.stdout

    assert query(database, "SELECT id, invoice_num, total_amount, user_id, is_deleted, method "
                           "FROM invoice_records ORDER BY id") == [
        (1, "AB12345678", "379", 7, 0, "QR Code"), (2, "CD12345678", "55", 8, 0, "QR Code")]
    assert query(database, "SELECT username, password_hash FROM users WHERE id IN (7, 8) ORDER BY id") == [
        ("mom", "hash"), ("dad", "hash")]
    assert query(database, "SELECT count(*) FROM families") == [(0,)]     # 缺少的資料表已建立
    # 補上的 google_id 仍然不可重複
    connection = sqlite3.connect(database)
    connection.execute("UPDATE users SET google_id = 'same' WHERE id = 7")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE users SET google_id = 'same' WHERE id = 8")
    connection.close()


def test_startup_stops_when_a_column_cannot_be_added_safely(tmp_path):
    # invoice_num 不可為空又沒有預設值，無法替既有發票編造內容
    database = old_database(
        tmp_path / "old.db", OLD_USERS,
        "CREATE TABLE invoice_records (id INTEGER PRIMARY KEY, total_amount VARCHAR(50), user_id INTEGER NOT NULL)",
        "INSERT INTO invoice_records VALUES (1, '379', 7)")
    before = query(database, "SELECT name, sql FROM sqlite_master")
    result = start_app(database)
    assert result.returncode != 0
    assert "資料庫無法安全升級" in result.stderr and "invoice_records.invoice_num" in result.stderr
    assert query(database, "SELECT * FROM invoice_records") == [(1, "379", 7)]
    assert query(database, "SELECT name, sql FROM sqlite_master") == before


def test_failed_upgrade_is_rolled_back_completely(tmp_path):
    # 索引名稱已被占用，升級做到一半才會失敗
    database = old_database(
        tmp_path / "old.db", OLD_USERS, "CREATE INDEX uq_users_google_id ON users (email)",
        "INSERT INTO users VALUES (7, 'mom', 'mom@example.com', 'hash')")
    before = query(database, "SELECT name, sql FROM sqlite_master")
    result = start_app(database)
    assert result.returncode != 0 and "資料庫無法安全升級" in result.stderr
    assert query(database, "SELECT name, sql FROM sqlite_master") == before
    assert query(database, "SELECT * FROM users") == [(7, "mom", "mom@example.com", "hash")]


# ==================== 登入狀態 ====================
def test_login_survives_a_restart(tmp_path):
    login = ("import run\nc = run.app.test_client()\nrun.app.config['WTF_CSRF_ENABLED'] = False\n"
             "c.post('/auth/login', data={'identifier': 'admin', 'password': 'admin123'})\n"
             "print('COOKIE', c.get_cookie('session').value)")
    cookie = start_app(tmp_path / "app.db", login).stdout.split("COOKIE ")[1].strip()
    after = ("import run\nc = run.app.test_client()\n"
             f"c.set_cookie('session', {cookie!r})\nprint('STATUS', c.get('/admin/').status_code)")
    assert "STATUS 200" in start_app(tmp_path / "app.db", after).stdout


def test_secret_key_source(tmp_path, monkeypatch):
    path = str(tmp_path / ".secret_key")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    generated = load_secret_key(path)
    assert len(generated) >= 32 and load_secret_key(path) == generated
    monkeypatch.setenv("SECRET_KEY", "from-environment")
    assert load_secret_key(path) == "from-environment"


def test_secret_key_file_is_ignored_by_git():
    assert subprocess.run(["git", "check-ignore", "-q", ".secret_key"], cwd=PROJECT).returncode == 0
