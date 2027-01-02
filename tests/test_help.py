"""使用說明頁測試。執行方式：python -m pytest tests"""
import re

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database  # noqa: F401
from test_ledger import login_admin
from core.database import db
from database.models.family.family import Family
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.user import User

ROLES = {
    "家長": ("許家", FamilyRole.PARENT), "小孩": ("許家", FamilyRole.CHILD),
    "唯讀家人": ("許家", FamilyRole.VIEWER), "尚未加入家庭": (None, None)}
# 每種身份看得到的段落；role、who、problems 所有人都有
SECTIONS = {
    "家長": {"scan", "spending", "invoices", "change", "members", "download"},
    "小孩": {"scan", "spending", "invoices", "change", "download"},
    "唯讀家人": {"spending", "invoices", "change"},
    "尚未加入家庭": {"scan", "download"},
    "尚未加入家庭、管理員": {"scan", "download", "admin"},
    "家長、管理員": {"scan", "spending", "invoices", "change", "members", "download", "admin"}}


def login_as(label):
    if not label.endswith("管理員"):
        if label in ("小孩", "唯讀家人"):
            add_user("mom", "許家", FamilyRole.PARENT)      # 家庭的主人
        return add_user("reader", *ROLES[label])
    client = login_admin()
    if label.startswith("家長"):
        with app.app_context():
            admin = User.query.filter_by(username="admin").one()
            db.session.add(Family(name="許家", owner_user_id=admin.id, members=[
                FamilyMember(user_id=admin.id, nickname="admin", family_role=FamilyRole.PARENT)]))
            db.session.commit()
    return client


def help_content(client):
    """只取說明頁自己的內容，不含導覽列"""
    response = client.get("/help/")
    assert response.status_code == 200
    return response.text.split("<main", 1)[1].split("</main>")[0]


def test_help_requires_login():
    response = app.test_client().get("/help/")
    assert response.status_code == 302 and response.location.startswith("/auth/login")


@pytest.mark.parametrize("label", SECTIONS)
def test_each_role_sees_its_own_abilities(label):
    page = help_content(login_as(label))
    assert f"你的身份：{label}</h2>" in page
    assert set(re.findall(r'<section id="(\w+)"', page)) == SECTIONS[label] | {"role", "who", "problems"}


@pytest.mark.parametrize("label", SECTIONS)
def test_every_link_opens_for_the_role_that_sees_it(label):
    client = login_as(label)
    page = help_content(client)
    links = set(re.findall(r'href="([^"]+)"', page))
    assert any(link.startswith("/") for link in links)
    for link in links:
        if link.startswith("#"):
            assert f'id="{link[1:]}"' in page, link
        elif link == "/start":                             # 沒有家庭的人：給一個自己一個人的家庭，再到花費總覽
            assert client.get(link).location == "/user/", link
            assert client.get("/user/").status_code == 200
        else:
            assert client.get(link).status_code == 200, link


def test_deactivated_member_reads_the_no_family_guide():
    client = add_user("reader", "許家", FamilyRole.PARENT)
    with app.app_context():
        FamilyMember.query.one().is_active = False
        db.session.commit()
    assert "你的身份：尚未加入家庭</h2>" in help_content(client)
