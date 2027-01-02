"""全部單據：平常整列點進明細，按「整理」才出現編輯／刪除；刪除後可以直接復原。執行方式：python -m pytest tests"""
import re
from html import unescape

import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database  # noqa: F401
from test_stats import add
from database.models.family.family_member import FamilyRole
from database.models.invoice import InvoiceRecord


@pytest.fixture
def mom():
    return add_user("mom", "許家", FamilyRole.PARENT)


def buttons(page, record):
    """這一張有沒有編輯、刪除"""
    return f"/user/invoices/{record}/edit" in page, f"/user/invoices/{record}/delete" in page


def test_list_shows_no_edit_or_delete_until_tidying(mom):
    record = add("mom", "2026-06-01", "80", number="NA", shop_name="巷口麵店", document_kind="receipt")
    page = mom.get("/user/invoices").text
    assert buttons(page, record) == (False, False) and ">操作</th>" not in page
    assert 'id="manageToggle"' in page and ">整理</a>" in page and 'href="/user/invoices?manage=1"' in page

    tidy = mom.get("/user/invoices?manage=1").text
    assert buttons(tidy, record) == (True, True) and ">完成</a>" in tidy and "整理中" in tidy
    assert 'href="/user/invoices"' in tidy                                      # 「完成」回到平常的列表


def test_tidying_keeps_the_filters_and_the_page(mom):
    for day in range(1, 26):
        add("mom", f"2026-06-{day:02d}", "1", number=f"PG{day:08d}")
    page = mom.get("/user/invoices?number=PG&page=2&manage=1").text
    assert 'name="manage" value="1"' in page                                    # 再篩選也還是整理中
    assert "page=1&amp;number=PG&amp;manage=1" in page                          # 換頁保留
    toggle = unescape(re.search(r'<a href="([^"]*)" id="manageToggle"', page).group(1))
    assert "manage" not in toggle and "number=PG" in toggle and "page=2" in toggle


def test_tidying_shows_buttons_only_on_rows_you_may_change(mom):
    kid = add_user("kid", "許家", FamilyRole.CHILD)
    own, moms = add("kid", "2026-06-01", "10"), add("mom", "2026-06-02", "20")
    page = kid.get("/user/invoices?manage=1").text
    assert buttons(page, own) == (True, True) and buttons(page, moms) == (False, False)
    assert "只能查看" in page


def test_read_only_family_gets_no_tidy_button(mom):
    viewer = add_user("grandma", "許家", FamilyRole.VIEWER)
    add("mom", "2026-06-01", "100")
    add("grandma", "2026-06-02", "50")                  # 加入前自己存的：還是從明細頁改
    page = viewer.get("/user/invoices").text
    assert 'id="manageToggle"' not in page and ">整理</a>" not in page and "/edit" not in page


def test_someone_who_can_change_nothing_gets_no_tidy_button(mom):
    kid = add_user("kid", "許家", FamilyRole.CHILD)
    add("mom", "2026-06-01", "100")
    assert 'id="manageToggle"' not in kid.get("/user/invoices").text


def test_each_row_is_one_link_to_its_details_with_a_way_back(mom):
    record = add("mom", "2026-07-03", "80", number="NA", shop_name="樹林農會超市", document_kind="receipt")
    page = mom.get("/user/invoices?month=2026-07").text
    [row] = re.findall(r"<tr>.*?</tr>", page.split("<tbody>", 1)[1], re.S)
    links = re.findall(r"<a [^>]*>", row)
    assert len(links) == 1 and "<button" not in row and "<form" not in row
    href = unescape(re.search(r'href="([^"]*)"', links[0]).group(1))
    assert href == f"/invoice/{record}?next=/user/invoices?month%3D2026-07"
    label = unescape(re.search(r'aria-label="([^"]*)"', links[0]).group(1))
    assert label == "樹林農會超市 2026-07-03 NT$ 80，看明細" and "NA" not in label
    detail = mom.get(href).text
    assert 'href="/user/invoices?month=2026-07" class="btn btn-outline-dark btn-sm">返回' in detail


def test_button_names_say_which_record(mom):
    add("mom", "2026-06-01", "80", number="NA", shop_name="巷口麵店", document_kind="receipt")
    add("mom", "2026-06-02", "45", number="NA", document_kind="receipt")       # 沒有店名也沒有分類
    page = unescape(mom.get("/user/invoices?manage=1").text)
    labels = re.findall(r'aria-label="((?:編輯|刪除)[^"]*)"', page)
    assert len(labels) == 4 and not [label for label in labels if "收據 NA" in label]
    assert "編輯巷口麵店 2026-06-01 NT$ 80" in labels and "刪除收據 2026-06-02 NT$ 45" in labels


@pytest.mark.parametrize("role, wording", [
    (FamilyRole.PARENT, "可以從垃圾桶復原。"), (FamilyRole.CHILD, "家長看得到，也可以復原。")])
def test_detail_page_asks_children_in_their_own_words(mom, role, wording):
    name = "mom" if role == FamilyRole.PARENT else "kid"
    actor = mom if role == FamilyRole.PARENT else add_user(name, "許家", role)
    record = add(name, "2026-06-01", "80", shop_name="巷口麵店")
    page = unescape(actor.get(f"/invoice/{record}").text)
    question = re.search(r'data-confirm="([^"]*)"', page).group(1)
    assert question.endswith(wording)
    assert 'aria-label="刪除巷口麵店 2026-06-01 NT$ 80"' in page and 'aria-label="編輯巷口麵店 2026-06-01 NT$ 80"' in page


def test_undo_right_after_deleting_puts_it_back_and_returns_to_the_list(mom):
    record = add("mom", "2026-06-01", "80", shop_name="巷口麵店")
    back = "/user/invoices?month=2026-06&manage=1"
    page = mom.post(f"/user/invoices/{record}/delete", data={"next": back}, follow_redirects=True).text
    assert "單據已移到垃圾桶" in page
    undo = re.search(r'<form method="POST" action="(/user/invoices/\d+/restore)".*?</form>', page, re.S)
    assert undo.group(1) == f"/user/invoices/{record}/restore"
    assert f'name="next" value="{back}"'.replace("&", "&amp;") in undo.group(0)
    assert 'aria-label="復原剛刪除的巷口麵店"' in undo.group(0) and 'name="csrf_token"' in undo.group(0)

    reply = mom.post(undo.group(1), data={"next": back})
    assert reply.location == back
    with app.app_context():
        assert InvoiceRecord.query.get(record).is_deleted is False
    assert "單據已復原" in mom.get(back).text


def test_undo_is_refused_to_someone_who_may_not_restore_it(mom):
    kid = add_user("kid", "許家", FamilyRole.CHILD)
    record = add("mom", "2026-06-01", "80")
    mom.post(f"/user/invoices/{record}/delete")
    assert kid.post(f"/user/invoices/{record}/restore").status_code == 403


def test_restoring_from_the_trash_still_returns_to_the_trash(mom):
    record = add("mom", "2026-06-01", "80")
    mom.post(f"/user/invoices/{record}/delete")
    trash = mom.get("/user/invoices/trash").text
    assert f"/user/invoices/{record}/restore" in trash and "復原" in trash
    assert mom.post(f"/user/invoices/{record}/restore").location == "/user/invoices/trash"
