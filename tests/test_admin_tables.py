"""後台「DB 全表檢視」：看得到全部、機密不外流、登記過的表可以安全地新增／編輯／刪除。執行方式：python -m pytest tests"""
import pytest

# test_export 會先指定測試用的資料庫再載入 app，必須第一個匯入
from test_export import add_user, app, clean_database, save  # noqa: F401
from core.database import db
from database.models.admin_audit_log import AdminAuditLog
from database.models.correctiondictionary import CorrectionDictionary
from database.models.data_migration import DataMigration
from database.models.family.family import Family
from database.models.family.family_invitation import FamilyInvitation
from database.models.family.family_member import FamilyMember, FamilyRole
from database.models.invoice import InvoiceRecord
from database.models.subscription.plan import Plan
from database.models.user import User
from database.services.CRUD.services import family_service, user_service
from services import admin_tables


@pytest.fixture(autouse=True)
def clean_admin_tables():
    def clean():
        with app.app_context():
            db.session.query(AdminAuditLog).delete()
            db.session.query(FamilyInvitation).delete()
            Plan.query.filter(Plan.name.like("測試%")).delete(synchronize_session=False)
            CorrectionDictionary.query.filter(CorrectionDictionary.alias.like("測試%")).delete(synchronize_session=False)
            db.session.commit()
    clean()
    yield
    clean()


@pytest.fixture
def admin():
    client = app.test_client()
    response = client.post("/auth/login", data={"identifier": "admin", "password": "admin123"})
    assert response.headers["Location"].endswith("/dashboard/")
    return client


def user_id(name):
    with app.app_context():
        return User.query.filter_by(username=name).one().id


def add_records(name, count, **fields):
    with app.app_context():
        owner = User.query.filter_by(username=name).one().id
        rows = [InvoiceRecord(invoice_num=f"ZZ{n:08d}", user_id=owner, total_amount="10", shop_name=f"店{n}", **fields)
                for n in range(count)]
        db.session.add_all(rows)
        db.session.commit()
        return [row.id for row in rows]


def audit_rows(table):
    with app.app_context():
        return [(row.action, row.row_id, row.changes, row.admin_username)
                for row in AdminAuditLog.query.filter_by(table_name=table).order_by(AdminAuditLog.id)]


def plan_id(name):
    with app.app_context():
        plan = Plan.query.filter_by(name=name).first()
        return plan.id if plan else None


# ==================== 看得到全部 ====================
def test_paging_shows_rows_beyond_the_first_hundred(admin):
    add_user("amy")
    ids = add_records("amy", 120)
    first = admin.get("/admin/?table=invoice_records").text
    assert "共 <strong>120</strong> 筆" in first and "第 1–50 筆" in first
    assert f"ZZ{119:08d}" in first and f"ZZ{0:08d}" not in first           # 最新的在前
    last = admin.get("/admin/?table=invoice_records&page=3").text
    assert "第 101–120 筆" in last and f"ZZ{0:08d}" in last and f"ZZ{119:08d}" not in last
    assert f"page=3" in first                                                 # 有分頁連結
    assert min(ids) < max(ids)


def test_search_matches_text_and_the_owner_name_with_bound_parameters(admin):
    add_user("amy")
    add_user("bob")
    add_records("amy", 3)
    with app.app_context():
        db.session.add(InvoiceRecord(invoice_num="QQ00000001", user_id=User.query.filter_by(username="bob").one().id,
                                     shop_name="全聯 100%_特價"))
        db.session.commit()
    page = admin.get("/admin/", query_string={"table": "invoice_records", "q": "100%_"}).text
    assert "QQ00000001" in page and "ZZ00000000" not in page and "符合 1 筆" in page
    page = admin.get("/admin/", query_string={"table": "invoice_records", "q": "amy"}).text   # 依使用者名稱找
    assert "ZZ00000002" in page and "QQ00000001" not in page
    page = admin.get("/admin/", query_string={"table": "invoice_records", "q": "' OR 1=1 --"}).text
    assert "沒有符合條件的資料" in page


def test_sorting_only_accepts_real_columns(admin):
    add_user("amy")
    add_records("amy", 2)
    page = admin.get("/admin/?table=invoice_records&sort=shop_name&dir=asc").text
    assert page.index("店0") < page.index("店1") and "aria-sort=\"ascending\"" in page
    page = admin.get("/admin/?table=invoice_records&sort=password_hash;DROP&dir=asc").text
    assert "依主鍵由大到小" in page


def test_trash_filter_and_readable_values(admin):
    add_user("amy")
    active, trashed = add_records("amy", 2, category="FOOD")
    with app.app_context():
        db.session.get(InvoiceRecord, trashed).is_deleted = True
        db.session.get(InvoiceRecord, active).items_json = '[{"name": "' + "鮮奶" * 40 + '", "quantity": 1}]'
        db.session.commit()
    everything = admin.get("/admin/?table=invoice_records").text
    assert "ZZ00000000" in everything and "ZZ00000001" in everything
    assert "飲食（FOOD）" in everything and "amy #" in everything           # 列舉中文、外鍵名稱
    assert "<details" in everything and "&#34;quantity&#34;: 1" in everything   # 長 JSON 可展開、排版過
    assert ">是<" in everything and ">否<" in everything                    # SQLite 的 0/1 也顯示成是／否
    trash = admin.get("/admin/?table=invoice_records&status=trash").text
    assert "ZZ00000001" in trash and "ZZ00000000" not in trash and "還原" in trash
    in_use = admin.get("/admin/?table=invoice_records&status=active").text
    assert "ZZ00000000" in in_use and "ZZ00000001" not in in_use
    assert "UTC" in everything or "伺服器的時間" in everything


def test_secrets_are_never_shown(admin):
    amy = add_user("amy", "許家", FamilyRole.PARENT)
    with app.app_context():
        user = User.query.filter_by(username="amy").one()
        user.google_id, user.google_credentials = "google-id-secret-123", '{"token": "cred-secret"}'
        db.session.commit()
    amy.post("/family/invite", data={"relation": "son"})
    with app.app_context():
        invitation = FamilyInvitation.query.first()
        hashes = [invitation.token_hash, invitation.code_hash] if invitation else []
        password_hash = User.query.filter_by(username="admin").one().password_hash
    users = admin.get("/admin/?table=users").text
    for secret in ("google-id-secret-123", "cred-secret", password_hash, "password_hash", "google_credentials"):
        assert secret not in users
    assert "已隱藏 3 個機密欄位" in users
    invitations = admin.get("/admin/?table=family_invitations").text
    for value in [h for h in hashes if h] + ["token_hash", "code_hash"]:
        assert value not in invitations
    assert admin.get("/admin/?table=users&q=google-id-secret").text.count("amy@example.com") == 0


# ==================== 權限 ====================
def test_non_admin_gets_403_everywhere():
    amy = add_user("amy")
    assert amy.get("/admin/?table=plans").status_code == 403
    assert amy.get("/admin/db/plans/new").status_code == 403
    assert amy.post("/admin/db/plans/new", data={"name": "測試偷建"}).status_code == 403
    assert plan_id("測試偷建") is None


def test_unknown_table_is_404(admin):
    assert admin.get("/admin/?table=nosuch").status_code == 404
    assert admin.get("/admin/db/nosuch/new").status_code == 404
    assert admin.post("/admin/db/nosuch/1/delete", data={"confirm_id": "1"}).status_code == 404


def test_data_migrations_and_audit_log_are_read_only(admin):
    with app.app_context():
        names = [row.name for row in DataMigration.query]
    page = admin.get("/admin/?table=data_migrations").text
    assert names and names[0] in page and "唯讀" in page and "＋ 新增一筆" not in page
    assert admin.get("/admin/db/data_migrations/new").status_code == 403
    assert admin.post("/admin/db/data_migrations/1/delete", data={"confirm_id": "1"}).status_code == 403
    assert admin.post("/admin/db/admin_audit_logs/1/edit", data={}).status_code == 403
    with app.app_context():
        assert sorted(row.name for row in DataMigration.query) == sorted(names)


def test_users_and_families_link_to_their_own_pages(admin):
    page = admin.get("/admin/?table=users").text
    assert "/admin/users/create" in page and f"/admin/users/{user_id('admin')}/edit" in page
    assert admin.get("/admin/db/users/new").status_code == 403
    assert "/admin/families/create" in admin.get("/admin/?table=families").text


# ==================== 新增／編輯／刪除 ====================
def test_plan_create_edit_delete_writes_the_audit_log(admin):
    response = admin.post("/admin/db/plans/new", data={"name": "測試方案", "price": "99", "max_members": "5", "description": ""})
    assert response.status_code == 302
    pk = plan_id("測試方案")
    assert pk

    page = admin.get(f"/admin/db/plans/{pk}/edit").text
    assert 'value="測試方案"' in page and 'name="id"' not in page and "created_at" not in page
    assert admin.post(f"/admin/db/plans/{pk}/edit", data={"name": "測試方案2", "price": "abc", "max_members": "5"}).status_code == 200
    assert admin.post(f"/admin/db/plans/{pk}/edit", data={"name": "測試方案2", "price": "120", "max_members": "5"}).status_code == 302

    assert f"ID「{pk}」" in admin.get(f"/admin/db/plans/{pk}/delete").text
    admin.post(f"/admin/db/plans/{pk}/delete", data={"confirm_id": "999999"})          # 輸入錯的 ID 不會刪
    assert plan_id("測試方案2") == pk
    assert admin.post(f"/admin/db/plans/{pk}/delete", data={"confirm_id": str(pk)}).status_code == 302
    assert plan_id("測試方案2") is None

    log = audit_rows("plans")
    assert [row[0] for row in log] == ["create", "update", "delete"]
    assert log[0][2]["name"] == [None, "測試方案"] and log[0][3] == "admin"
    assert log[1][2] == {"name": ["測試方案", "測試方案2"], "price": [99, 120]}
    assert log[2][2]["name"] == ["測試方案2", None]
    shown = admin.get("/admin/?table=admin_audit_logs").text
    assert "測試方案2" in shown and "修改（update）" in shown


def test_plan_in_use_cannot_be_deleted(admin):
    admin.post("/admin/db/plans/new", data={"name": "測試用中", "price": "0", "max_members": "4"})
    pk = plan_id("測試用中")
    with app.app_context():
        owner = User.query.filter_by(username="admin").one()
        family_service.create_with_owner("測試家庭", owner, pk)
    assert "還有資料用到這一筆" in admin.get(f"/admin/db/plans/{pk}/delete").text
    admin.post(f"/admin/db/plans/{pk}/delete", data={"confirm_id": str(pk)})
    assert plan_id("測試用中") == pk


def test_duplicates_and_integrity_errors_show_a_friendly_message(admin, monkeypatch):
    admin.post("/admin/db/correction_dictionaries/new",
               data={"alias": "測試錯字", "canonical_name": "正確", "category": '["merchant"]', "is_active": "1"})
    page = admin.post("/admin/db/correction_dictionaries/new",
                      data={"alias": "測試錯字", "canonical_name": "別的", "category": "[]", "is_active": "1"})
    assert page.status_code == 200 and "已經有別筆資料用了這個值" in page.text

    page = admin.post("/admin/db/correction_dictionaries/new",
                      data={"alias": "測試壞的", "canonical_name": "x", "category": "{not json", "is_active": "1"}).text
    assert "格式不是正確的 JSON" in page

    monkeypatch.setattr(admin_tables, "unique_conflicts", lambda *args, **kwargs: {})   # 讓資料庫自己擋
    page = admin.post("/admin/db/correction_dictionaries/new",
                      data={"alias": "測試錯字", "canonical_name": "別的", "category": "[]", "is_active": "1"},
                      follow_redirects=True)
    assert page.status_code == 200 and admin_tables.INTEGRITY_MESSAGE in page.text
    with app.app_context():
        assert CorrectionDictionary.query.filter_by(alias="測試錯字").count() == 1
    assert [row[0] for row in audit_rows("correction_dictionaries")] == ["create"]   # 失敗的不留紀錄


def test_invoice_edit_soft_delete_restore_and_purge_only_from_trash(admin):
    add_user("amy")
    [pk] = add_records("amy", 1)
    page = admin.get(f"/admin/db/invoice_records/{pk}/edit").text
    assert 'name="after77_data"' not in page and 'name="user_id"' not in page       # 掃描原文、存的人不能改
    data = {"document_kind": "receipt", "invoice_num": "ZZ00000000", "invoice_date": "115/1/6", "shop_name": "新店名",
            "total_amount": "88", "category": "FOOD", "tags": '["a"]', "items_json": "[]"}
    assert admin.post(f"/admin/db/invoice_records/{pk}/edit", data=data).status_code == 302
    with app.app_context():
        record = db.session.get(InvoiceRecord, pk)
        assert (record.shop_name, record.invoice_date, record.document_kind) == ("新店名", "2026-01-06", "receipt")

    assert "請先移到垃圾桶" in admin.get(f"/admin/db/invoice_records/{pk}/purge").text
    admin.post(f"/admin/db/invoice_records/{pk}/purge", data={"confirm_id": str(pk)})
    admin.post(f"/admin/db/invoice_records/{pk}/delete", data={"confirm_id": str(pk)})
    with app.app_context():
        assert db.session.get(InvoiceRecord, pk).is_deleted is True
    admin.post(f"/admin/db/invoice_records/{pk}/restore")
    with app.app_context():
        record = db.session.get(InvoiceRecord, pk)
        assert record.is_deleted is False and record.deleted_at is None
    admin.post(f"/admin/db/invoice_records/{pk}/delete", data={"confirm_id": str(pk)})
    admin.post(f"/admin/db/invoice_records/{pk}/purge", data={"confirm_id": "x"})
    with app.app_context():
        assert db.session.get(InvoiceRecord, pk) is not None
    admin.post(f"/admin/db/invoice_records/{pk}/purge", data={"confirm_id": str(pk)})
    with app.app_context():
        assert db.session.get(InvoiceRecord, pk) is None
    assert [row[0] for row in audit_rows("invoice_records")] == ["update", "delete", "restore", "delete", "delete"]
    assert audit_rows("invoice_records")[-1][2]["永久刪除"] == [False, True]


def test_new_invoice_from_the_admin_page(admin):
    add_user("amy")
    data = {"user_id": str(user_id("amy")), "document_kind": "invoice", "invoice_num": "AB11112222",
            "total_amount": "50", "category": "", "items_json": "[]", "tags": ""}
    assert admin.post("/admin/db/invoice_records/new", data={**data, "total_amount": "五十"}).status_code == 200
    assert admin.post("/admin/db/invoice_records/new", data=data).status_code == 302
    with app.app_context():
        record = InvoiceRecord.query.filter_by(invoice_num="AB11112222").one()
        assert record.method == "後台新增" and record.category is None


def test_removing_a_member_keeps_records_in_the_family_and_gives_a_solo_family(admin):
    add_user("mom", "許家", FamilyRole.PARENT)
    kid = add_user("kid", "許家", FamilyRole.CHILD)
    assert save(kid).status_code == 200
    with app.app_context():
        family = Family.query.filter_by(name="許家").one()
        member = FamilyMember.query.join(User).filter(User.username == "kid").one()
        family_id, pk = family.id, member.id
    assert "留在這個家庭的紀錄" in admin.get(f"/admin/db/family_members/{pk}/delete").text
    assert admin.post(f"/admin/db/family_members/{pk}/delete", data={"confirm_id": str(pk)}).status_code == 302
    with app.app_context():
        record = InvoiceRecord.query.filter_by(user_id=user_id("kid")).one()
        assert record.family_id == family_id
        [solo] = FamilyMember.query.filter_by(user_id=user_id("kid")).all()
        assert solo.family.name == "kid的家" and solo.family_role == FamilyRole.PARENT and solo.is_owner
    assert audit_rows("family_members")[0][0] == "delete"


def test_the_owner_cannot_be_removed_or_demoted(admin):
    add_user("mom", "許家", FamilyRole.PARENT)
    with app.app_context():
        pk = FamilyMember.query.join(User).filter(User.username == "mom").one().id
    assert "不能移出家庭的主人" in admin.get(f"/admin/db/family_members/{pk}/delete").text
    admin.post(f"/admin/db/family_members/{pk}/delete", data={"confirm_id": str(pk)})
    page = admin.post(f"/admin/db/family_members/{pk}/edit",
                      data={"nickname": "媽", "family_role": "CHILD", "is_active": "1", "relation": ""}).text
    assert "主人一定是啟用中的家長" in page
    assert admin.post(f"/admin/db/family_members/{pk}/edit",
                      data={"nickname": "媽", "family_role": "PARENT", "is_active": "1", "relation": ""}).status_code == 302
    with app.app_context():
        member = db.session.get(FamilyMember, pk)
        assert (member.nickname, member.family_role) == ("媽", FamilyRole.PARENT)
    assert not [row for row in audit_rows("family_members") if row[0] == "delete"]


def test_the_admin_role_cannot_be_renamed_or_deleted(admin):
    with app.app_context():
        from database.models.RBAC.role import Role
        pk = Role.query.filter_by(name="admin").one().id
    assert "不能改名" in admin.post(f"/admin/db/roles/{pk}/edit", data={"name": "boss", "description": ""}).text
    assert "不能刪除" in admin.get(f"/admin/db/roles/{pk}/delete").text


def test_invitation_can_only_be_deleted(admin):
    amy = add_user("amy", "許家", FamilyRole.PARENT)
    amy.post("/family/invite", data={"relation": "son"})
    with app.app_context():
        pk = FamilyInvitation.query.one().id
    assert admin.get(f"/admin/db/family_invitations/{pk}/edit").status_code == 403
    admin.post(f"/admin/db/family_invitations/{pk}/delete", data={"confirm_id": str(pk)})
    with app.app_context():
        assert FamilyInvitation.query.count() == 0
        log = AdminAuditLog.query.filter_by(table_name="family_invitations").one()
        assert log.changes["token_hash"] == [admin_tables.MASKED, None]


# ==================== 確認框不把名字放進 JS ====================
def test_confirm_dialogs_keep_names_out_of_javascript(admin):
    name = "');alert(1);//"
    with app.app_context():
        owner = user_service.register("evil", "evil@example.com", "pw123456")
        family_service.create_with_owner(name, owner)
    for url in ("/admin/families", "/admin/users"):
        page = admin.get(url).text
        assert "onsubmit=" not in page and "data-confirm=" in page
    page = admin.get("/admin/families").text
    assert "data-confirm=\"確定要刪除家庭「&#39;);alert(1);//」" in page
    assert "js/confirm.js" in page
