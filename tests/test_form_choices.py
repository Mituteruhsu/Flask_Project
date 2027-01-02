"""表單常用選項的「整理」：拿掉、放回、誰的範圍。執行方式：python -m pytest tests"""
import json
import re

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database  # noqa: F401
from test_records import keep
from test_stats import add
from core.database import db
from database.models.family.family_member import FamilyRole
from database.models.form_choice import HiddenFormChoice
from database.models.invoice import InvoiceRecord
from services.export_service import form_suggestions

HIDE, RESTORE = "/invoice/api/choices/hide", "/invoice/api/choices/restore"


@pytest.fixture(autouse=True)
def no_hidden_choices():
    with app.app_context():
        db.session.query(HiddenFormChoice).delete()
        db.session.commit()
    yield
    with app.app_context():
        db.session.query(HiddenFormChoice).delete()
        db.session.commit()


def choices(client):
    """新增單據頁裡給表單用的 formChoices"""
    page = client.get("/invoice/upload").get_data(as_text=True)
    found = re.search(r'<script type="application/json" id="formChoices">(.*?)</script>', page, re.S)
    assert found, "新增單據頁沒有 formChoices"
    return json.loads(found.group(1))


def hide(client, value, kind="for_whom", category=""):
    return client.post(HIDE, json={"kind": kind, "category": category, "value": value})


def restore(client, value, kind="for_whom", category=""):
    return client.post(RESTORE, json={"kind": kind, "category": category, "value": value})


def hidden_rows():
    with app.app_context():
        return [(row.family_id is not None, row.user_id is not None, row.kind, row.category, row.value)
                for row in db.session.query(HiddenFormChoice).order_by(HiddenFormChoice.id)]


@pytest.fixture
def family():
    """許家：媽媽是主人（家長）、爸爸是家長、小明是小孩、阿嬤是唯讀家人；以前記過「阿公阿嬤」"""
    clients = {
        "mom": add_user("mom", "許家", FamilyRole.PARENT),
        "dad": add_user("dad", "許家", FamilyRole.PARENT),
        "kid": add_user("kid", "許家", FamilyRole.CHILD),
        "grandma": add_user("grandma", "許家", FamilyRole.VIEWER),
    }
    add("mom", "2026-01-06", "300", for_whom="阿公阿嬤", category="MEDICAL", sub_category="掛號費")
    return clients


def test_a_name_used_once_becomes_a_button(family):
    state = choices(family["kid"])
    assert state["常用給誰用"][:4] == ["全家", "父母", "小孩", "阿公阿嬤"]
    assert state["常用細項"]["MEDICAL"] == ["掛號費"]
    page = family["mom"].get("/invoice/upload").get_data(as_text=True)
    assert 'data-for-whom="阿公阿嬤"' in page and "data-manage" in page


def test_parent_hides_for_the_whole_family_and_records_stay_the_same(family):
    reply = hide(family["dad"], "阿公阿嬤")
    assert reply.status_code == 200 and reply.json["success"]
    assert "阿公阿嬤" not in reply.json["常用選項"]["常用給誰用"]
    assert reply.json["常用選項"]["已拿掉"]["給誰用"] == ["阿公阿嬤"]
    for name in ("mom", "dad", "kid", "grandma"):
        state = choices(family[name])
        assert "阿公阿嬤" not in state["常用給誰用"] and "阿公阿嬤" not in state["給誰用"]
    assert choices(family["kid"])["已拿掉"]["給誰用"] == []          # 小孩不能放回家長拿掉的
    with app.app_context():
        assert db.session.query(InvoiceRecord).one().for_whom == "阿公阿嬤"
    assert hidden_rows() == [(True, False, "for_whom", "", "阿公阿嬤")]

    assert restore(family["mom"], "阿公阿嬤").json["success"]       # 另一位家長也能放回
    assert "阿公阿嬤" in choices(family["kid"])["常用給誰用"]
    assert hidden_rows() == []


def test_child_hides_only_for_self(family):
    assert hide(family["kid"], "父母").status_code == 200
    kid = choices(family["kid"])
    assert "父母" not in kid["常用給誰用"] and kid["已拿掉"]["給誰用"] == ["父母"]
    assert kid["整理範圍"] == "self"
    assert "父母" in choices(family["mom"])["常用給誰用"]
    assert hidden_rows() == [(True, True, "for_whom", "", "父母")]
    assert restore(family["kid"], "父母").status_code == 200
    assert "父母" in choices(family["kid"])["常用給誰用"]


def test_child_cannot_undo_what_a_parent_hid(family):
    hide(family["mom"], "小孩")
    restore(family["kid"], "小孩")
    assert "小孩" not in choices(family["kid"])["常用給誰用"]
    keep(family["kid"], 給誰用="小孩")                                # 小孩自己打也不會放回家長拿掉的
    assert "小孩" not in choices(family["kid"])["常用給誰用"]
    assert hidden_rows() == [(True, False, "for_whom", "", "小孩")]


def test_whole_family_cannot_be_hidden(family):
    reply = hide(family["mom"], "全家")
    assert reply.status_code == 400 and "不能拿掉" in reply.json["message"]
    assert choices(family["mom"])["常用給誰用"][0] == "全家"


def test_viewer_sees_no_manage_button_and_cannot_hide(family):
    assert hide(family["grandma"], "阿公阿嬤").status_code == 403
    assert restore(family["grandma"], "阿公阿嬤").status_code == 403
    state = choices(family["grandma"])
    assert state["可以整理"] is False
    page = family["grandma"].get("/invoice/upload").get_data(as_text=True)
    assert "data-manage" not in page
    assert hidden_rows() == []


def test_hiding_twice_keeps_one_row(family):
    hide(family["mom"], "阿公阿嬤")
    hide(family["dad"], "阿公阿嬤")
    assert len(hidden_rows()) == 1


def test_saving_a_hidden_name_brings_it_back(family):
    hide(family["mom"], "阿公阿嬤")
    hide(family["mom"], "掛號費", kind="sub", category="MEDICAL")
    reply = keep(family["dad"], 給誰用="阿公阿嬤", 細項="掛號費", 整張分類="MEDICAL")
    assert reply.status_code == 200
    state = reply.json["常用選項"]                                    # 存好就回傳新的按鈕，其他表單也能更新
    assert "阿公阿嬤" in state["常用給誰用"] and state["常用細項"]["MEDICAL"] == ["掛號費"]
    assert hidden_rows() == []


def test_sub_items_are_hidden_per_category(family):
    add("mom", "2026-01-07", "50", category="TRANSPORT", sub_category="掛號費")
    hide(family["mom"], "掛號費", kind="sub", category="MEDICAL")
    state = choices(family["kid"])
    assert "MEDICAL" not in state["常用細項"] and state["常用細項"]["TRANSPORT"] == ["掛號費"]
    assert hide(family["mom"], "掛號費", kind="sub", category="").status_code == 400
    assert hide(family["mom"], "掛號費", kind="sub", category="NOPE").status_code == 400


def test_someone_without_a_family_hides_for_self():
    alone = add_user("alone")
    reply = hide(alone, "父母")
    assert reply.status_code == 200
    assert hidden_rows() == [(False, True, "for_whom", "", "父母")]
    assert "父母" not in choices(alone)["常用給誰用"]
    assert choices(alone)["整理範圍"] == "self"


def test_one_family_does_not_affect_another(family):
    other = add_user("other", "王家", FamilyRole.PARENT)
    hide(other, "父母")
    assert "父母" in choices(family["mom"])["常用給誰用"]


class Record:
    def __init__(self, for_whom=None, day="2026-01-01", category=None, sub=None):
        self.for_whom, self.invoice_date, self.category, self.sub_category = for_whom, day, category, sub


def test_buttons_are_sorted_by_count_then_newest_and_limited():
    records = [Record("阿公", "2026-01-01"), Record("阿嬤", "2026-03-01"), Record("外婆", "2026-02-01"),
               Record("外婆", "2026-01-05"), *[Record(f"人{n}") for n in range(8)],
               *[Record(category="FOOD", sub=f"小項{n}") for n in range(9)]]
    found = form_suggestions(records, hidden=[("for_whom", "", "阿公"), ("for_whom", "", "父母")])
    assert found["常用給誰用"][:4] == ["全家", "小孩", "外婆", "阿嬤"]
    assert len(found["常用給誰用"]) == 8 and "阿公" not in found["給誰用"]
    assert len(found["常用細項"]["FOOD"]) == 6 and len(found["細項"]["FOOD"]) == 9
