# services/admin_tables.py
"""
後台「DB 全表檢視」：每張表怎麼顯示、哪些欄位可以改、怎麼刪。

- 讀取：直接從資料庫反射欄位，所以資料庫裡有的欄位都看得到（機密欄位除外）。
  分頁、搜尋、排序都用 SQLAlchemy 運算式與綁定參數，不把使用者輸入拼進 SQL。
- 寫入：只有 POLICIES 登記的表、登記的欄位可以改；一律透過 ORM 物件，
  牽涉到家庭規則的（家庭成員、單據軟刪除）交給 database/services/CRUD/services.py。
- 每次寫入都在同一個交易裡寫一筆 admin_audit_logs，機密欄位只記「已遮蔽」。
"""
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from flask_login import current_user
from sqlalchemy import Boolean, Date, DateTime, Float, Integer, JSON, MetaData, Numeric, String, Table, Text
from sqlalchemy import Enum as SAEnum
from sqlalchemy import UniqueConstraint, func, inspect, or_, select

from core.database import db
from database.models.admin_audit_log import AdminAuditLog
from database.models.family.family_member import RELATIONS, FamilyRole
from services.document_kinds import DOCUMENT_KINDS
from services.export_service import CATEGORY_LABELS
from services.invoice_fields import to_iso_date, to_number
from services.payment import BILLING_CYCLES

# 不顯示、不能改、不能搜尋的欄位：密碼雜湊、Google 憑證與帳號 ID、邀請連結與代碼的雜湊
SECRET_COLUMNS = {"password_hash", "google_credentials", "token_hash", "code_hash", "google_id"}
MASKED = "（已遮蔽）"
PER_PAGE = 50
PREVIEW = 60                     # 長文字先顯示幾個字，其餘按「展開」
NEVER_EDIT = {"id", "created_at", "updated_at", "deleted_at", "is_deleted"} | SECRET_COLUMNS

BUSINESS, ACCESS, SYSTEM = "業務資料", "權限與方案", "系統"
GROUPS = (BUSINESS, ACCESS, SYSTEM)

INVOICE_FIELDS = ("document_kind", "invoice_num", "invoice_date", "shop_name", "total_amount", "category",
                  "sub_category", "for_whom", "payment_method", "billing_cycle", "payer_user_id", "family_id",
                  "tags", "items_json")
NAME_FIELDS = ("name", "description")


@dataclass
class TablePolicy:
    label: str
    group: str
    create: tuple = ()          # 新增表單的欄位；空的就不能新增
    edit: tuple = ()            # 編輯表單的欄位；空的就不能編輯
    delete: str | None = None   # None 不能刪 / "hard" 真的刪除 / "soft" 垃圾桶 / "member" 移出家庭
    manage: str | None = None   # 改用既有的管理頁："users" / "families"
    note: str = ""

    @property
    def read_only(self):
        return not (self.create or self.edit or self.delete or self.manage)


POLICIES = {
    "invoice_records": TablePolicy("單據", BUSINESS, create=INVOICE_FIELDS + ("user_id",), edit=INVOICE_FIELDS,
                                   delete="soft", note="掃描原文（QR Code 讀到的欄位）只能看不能改；刪除會先放進垃圾桶"),
    "users": TablePolicy("使用者", BUSINESS, manage="users", note="新增、編輯、刪除請用「使用者管理」，那裡會檢查單據與家庭"),
    "families": TablePolicy("家庭", BUSINESS, manage="families", note="新增、編輯、刪除請用「家庭管理」，刪除時單據會回到存的人身上"),
    "family_members": TablePolicy("家庭成員", BUSINESS, edit=("nickname", "family_role", "is_active", "relation"),
                                  delete="member", note="移出家庭時，對方存的單據留在家庭，對方回到自己一個人的家庭；主人不能移出"),
    "family_invitations": TablePolicy("家庭邀請", BUSINESS, delete="hard", note="刪除＝取消邀請，連結和代碼一起失效"),
    "hidden_form_choices": TablePolicy("拿掉的常用按鈕", BUSINESS,
                                       create=("family_id", "user_id", "kind", "category", "value", "hidden_by"),
                                       edit=("family_id", "user_id", "kind", "category", "value", "hidden_by"),
                                       delete="hard", note="刪除＝把按鈕放回去，不會改任何單據"),
    "trackers": TablePolicy("車輛與地點", BUSINESS, note="唯讀；從單據自動產生，請到網站的「車輛」「水電瓦斯」頁改名"),
    "tracker_entries": TablePolicy("單據明細（油耗、度數）", BUSINESS, note="唯讀；只存主帳沒有的數字，金額取自連到的單據，請從單據的編輯頁修改"),
    "vehicle_passes": TablePolicy("套票", BUSINESS, note="唯讀；請到網站的車輛頁管理"),
    "vehicle_pass_uses": TablePolicy("套票使用紀錄", BUSINESS, note="唯讀；改次數會多一筆調整"),
    "vehicle_loan_installments": TablePolicy("車貸每一期", BUSINESS, note="唯讀；不是單據，不算進花費總覽"),
    "payment_cards": TablePolicy("信用卡", BUSINESS, create=("user_id", "name", "last4"), edit=("user_id", "name", "last4"),
                                 delete="hard", note="只存末四碼"),
    "correction_dictionaries": TablePolicy("修正字典", BUSINESS,
                                           create=("alias", "canonical_name", "category", "is_active"),
                                           edit=("alias", "canonical_name", "category", "is_active"), delete="hard"),
    "plans": TablePolicy("方案", ACCESS, create=("name", "price", "max_members", "description"),
                         edit=("name", "price", "max_members", "description"), delete="hard"),
    "roles": TablePolicy("角色", ACCESS, create=NAME_FIELDS, edit=NAME_FIELDS, delete="hard",
                         note="admin 角色不能改名或刪除；使用者的角色請到「使用者管理」改"),
    "permissions": TablePolicy("權限", ACCESS, create=NAME_FIELDS, edit=NAME_FIELDS, delete="hard"),
    "capabilities": TablePolicy("功能開關", ACCESS, create=NAME_FIELDS, edit=NAME_FIELDS, delete="hard"),
    "user_roles": TablePolicy("使用者的角色", ACCESS, note="唯讀；請到「使用者管理」改角色"),
    "role_permissions": TablePolicy("角色的權限", ACCESS, note="唯讀"),
    "plan_capabilities": TablePolicy("方案的功能", ACCESS, note="唯讀"),
    "data_migrations": TablePolicy("資料搬移紀錄", SYSTEM, note="唯讀；刪掉的話下次啟動會再跑一次"),
    "admin_audit_logs": TablePolicy("後台操作紀錄", SYSTEM, note="唯讀；後台每次新增、修改、刪除、還原都會記一筆"),
}
# 刪除時會自動一起清掉的關聯表（不擋刪除）
CLEANED_WITH_ROW = {"plan_capabilities"}
PROTECTED_ROLES = {"admin"}

# 外鍵顯示名稱用的欄位
LABEL_COLUMNS = {"users": "username", "families": "name", "plans": "name", "roles": "name",
                 "permissions": "name", "capabilities": "name"}

CHOICES = {
    ("invoice_records", "category"): CATEGORY_LABELS,
    ("invoice_records", "document_kind"): {key: kind.label for key, kind in DOCUMENT_KINDS.items()},
    ("invoice_records", "billing_cycle"): {key: label for key, (label, _) in BILLING_CYCLES.items()},
    ("family_members", "family_role"): {"PARENT": "家長", "CHILD": "小孩", "VIEWER": "唯讀家人"},
    ("family_members", "relation"): {key: label for key, (label, _) in RELATIONS.items()},
    ("family_invitations", "relation"): {key: label for key, (label, _) in RELATIONS.items()},
    ("hidden_form_choices", "kind"): {"for_whom": "給誰用", "sub": "分類小項"},
    ("admin_audit_logs", "action"): {"create": "新增", "update": "修改", "delete": "刪除", "restore": "還原"},
}
# 文字欄位裡存的是 JSON 陣列
JSON_TEXT_COLUMNS = {("invoice_records", "tags"), ("invoice_records", "items_json")}
JSON_LISTS = JSON_TEXT_COLUMNS | {("correction_dictionaries", "category")}

COLUMN_LABELS = {
    "id": "ID", "name": "名稱", "description": "說明", "created_at": "建立時間", "updated_at": "更新時間",
    "is_deleted": "已刪除", "deleted_at": "刪除時間", "is_active": "啟用中", "user_id": "使用者",
    "family_id": "家庭", "username": "帳號", "email": "Email", "avatar": "頭像", "target_sheet_id": "Google 試算表",
    "owner_user_id": "主人", "plan_id": "方案", "nickname": "暱稱", "family_role": "家庭身份", "relation": "稱謂",
    "expires_at": "連結到期", "code_expires_at": "代碼到期", "invoice_num": "單據號碼", "invoice_date": "日期",
    "random_code": "隨機碼", "sales_amount": "銷售額", "total_amount": "總金額", "buyer_invoice_num": "買方統編",
    "seller_invoice_num": "賣方統編", "aes_encode": "QR 加密驗證碼", "after77_data": "QR 77 字後資料",
    "free_usage": "營業人使用區", "item_count": "品項筆數", "total_item_count": "品項總筆數", "code_type": "編碼類型",
    "items_detail": "品項明細（掃描）", "item_quantity": "品項數量", "items_price": "品項單價", "method": "辨識方法",
    "document_kind": "單據種類", "shop_name": "店名", "items_json": "品項", "category": "分類",
    "payer_user_id": "付款人", "payment_method": "付款方式", "billing_cycle": "繳費週期",
    "sub_category": "分類小項", "for_whom": "給誰用",
    "tags": "標籤", "source_ref": "匯入列編號", "is_synced_to_sheet": "已同步試算表", "synced_at": "同步時間",
    "last4": "末四碼", "alias": "變體／錯字", "canonical_name": "標準名稱", "price": "價格", "max_members": "成員上限",
    "kind": "種類", "value": "選項", "hidden_by": "拿掉的人", "applied_at": "執行時間", "role_id": "角色",
    "permission_id": "權限", "capability_id": "功能", "admin_user_id": "管理者", "admin_username": "管理者帳號",
    "action": "動作", "table_name": "資料表", "row_id": "資料 ID", "changes": "改了什麼",
}


class TableNotFound(LookupError):
    pass


class NotAllowed(PermissionError):
    pass


# ==================== 表與欄位 ====================
def db_table_names():
    return inspect(db.engine).get_table_names()


def policy_for(name):
    return POLICIES.get(name) or TablePolicy(name, SYSTEM, note="唯讀（程式裡沒有這張表的設定）")


def table_list():
    """ 側欄用：資料庫裡真的有的表，依 POLICIES 的順序分組 """
    existing = set(db_table_names())
    ordered = [name for name in POLICIES if name in existing] + sorted(existing - set(POLICIES))
    return [{"name": name, "label": policy_for(name).label, "group": policy_for(name).group} for name in ordered]


def reflect(name):
    """ 資料庫裡這張表的樣子（含 model 沒有的欄位）；沒有這張表時丟出 TableNotFound """
    if name not in db_table_names():
        raise TableNotFound(name)
    return Table(name, MetaData(), autoload_with=db.engine)


def model_for(name):
    for mapper in db.Model.registry.mappers:
        if getattr(mapper.local_table, "name", None) == name:
            return mapper.class_
    return None


def column_label(name):
    return COLUMN_LABELS.get(name, name)


def visible_columns(table):
    return [column for column in table.columns if column.name not in SECRET_COLUMNS]


def hidden_count(table):
    return sum(column.name in SECRET_COLUMNS for column in table.columns)


def _is_text(column):
    return isinstance(column.type, (String, Text)) and not isinstance(column.type, SAEnum)


def _fk_target(column):
    """ (被參照的表, 欄位)；不是外鍵時回傳 None """
    for foreign_key in column.foreign_keys:
        return foreign_key.column.table.name, foreign_key.column.name
    return None


def server_time_note():
    """ 時間欄位存的是伺服器的時間（datetime.now），說清楚是哪一區 """
    now = datetime.now().astimezone()
    offset = now.utcoffset().total_seconds() / 3600 if now.utcoffset() is not None else 0
    zone = "UTC" if offset == 0 else f"UTC{offset:+g}"
    note = f"時間照資料庫存的原樣顯示，是伺服器的時間（{zone}）"
    if offset == 0:
        note += "，台灣時間要加 8 小時"
    return note


# ==================== 列表 ====================
def _search_condition(table, q):
    pattern = "%" + re.sub(r"([\\%_])", r"\\\1", q) + "%"
    conditions = []
    for column in visible_columns(table):
        target = _fk_target(column)
        if _is_text(column) and not target:
            conditions.append(column.ilike(pattern, escape="\\"))
        elif target and target[0] in LABEL_COLUMNS:
            ref = reflect_cached(target[0])
            label = ref.columns[LABEL_COLUMNS[target[0]]]
            conditions.append(column.in_(select(ref.columns[target[1]]).where(label.ilike(pattern, escape="\\"))))
    if q.isdigit():
        conditions += [column == int(q) for column in table.primary_key.columns if isinstance(column.type, Integer)]
    return or_(*conditions) if conditions else None


def reflect_cached(name):
    """ 同一個請求裡反射過的表（外鍵名稱、搜尋用） """
    from flask import g
    cache = g.setdefault("_admin_reflected", {})
    if name not in cache:
        cache[name] = reflect(name)
    return cache[name]


def list_rows(name, page=1, q="", sort=None, direction="desc", status="all"):
    table = reflect_cached(name)
    columns = visible_columns(table)
    names = [column.name for column in columns]
    pk = list(table.primary_key.columns) or columns[:1]

    conditions = []
    q = (q or "").strip()[:100]
    if q:
        condition = _search_condition(table, q)
        if condition is not None:
            conditions.append(condition)
    if "is_deleted" in table.columns and status in ("active", "trash"):
        flag = table.columns["is_deleted"]
        conditions.append(flag.is_(True) if status == "trash" else or_(flag.is_(False), flag.is_(None)))
    else:
        status = "all"

    sort = sort if sort in names else None
    direction = "asc" if direction == "asc" else "desc"
    order = []
    if sort:
        chosen = table.columns[sort]
        order.append(chosen.asc() if direction == "asc" else chosen.desc())
    order += [column.desc() for column in pk]      # 主鍵 DESC：最新的在前，而且每次順序一樣

    total = db.session.scalar(select(func.count()).select_from(table))
    matched = db.session.scalar(select(func.count()).select_from(table).where(*conditions)) if conditions else total
    pages = max(1, -(-matched // PER_PAGE))
    page = min(max(1, page), pages)
    rows = db.session.execute(
        select(*columns).where(*conditions).order_by(*order).limit(PER_PAGE).offset((page - 1) * PER_PAGE)).all()

    fk_labels = _fk_labels(columns, rows)
    result = []
    for row in rows:
        values = row._mapping
        result.append({
            "pk": values[pk[0].name] if len(pk) == 1 else None,
            "is_deleted": bool(values.get("is_deleted")) if "is_deleted" in names else False,
            "cells": [format_cell(name, column, values[column.name], fk_labels) for column in columns],
        })
    return {
        "table": name, "policy": policy_for(name), "columns": [{"name": c.name, "label": column_label(c.name)} for c in columns],
        "rows": result, "total": total, "matched": matched, "page": page, "pages": pages,
        "first": (page - 1) * PER_PAGE + 1 if matched else 0, "last": (page - 1) * PER_PAGE + len(rows),
        "q": q, "sort": sort, "direction": direction, "sort_label": column_label(sort) if sort else "主鍵", "status": status, "has_trash": "is_deleted" in table.columns,
        "hidden": hidden_count(table), "single_pk": len(table.primary_key.columns) == 1,
        "page_links": page_links(page, pages),
    }


def page_links(page, pages):
    """ 1 … 4 5 [6] 7 8 … 11 """
    shown = sorted({1, pages, *range(max(1, page - 2), min(pages, page + 2) + 1)})
    links, previous = [], 0
    for number in shown:
        if number - previous > 1:
            links.append(None)
        links.append(number)
        previous = number
    return links


def _fk_labels(columns, rows):
    """ {(表, id): 名稱}，一頁只查一次 """
    wanted = {}
    for column in columns:
        target = _fk_target(column)
        if target and target[0] in LABEL_COLUMNS:
            ids = {row._mapping[column.name] for row in rows} - {None}
            wanted.setdefault(target, set()).update(ids)
    labels = {}
    for (ref_name, ref_column), ids in wanted.items():
        if not ids:
            continue
        ref = reflect_cached(ref_name)
        key, label = ref.columns[ref_column], ref.columns[LABEL_COLUMNS[ref_name]]
        for row_id, text in db.session.execute(select(key, label).where(key.in_(ids))):
            labels[(ref_name, row_id)] = text
    return labels


# ==================== 顯示一格 ====================
def _plain(value):
    """ 轉成 JSON 可以存的值（稽核紀錄用） """
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ", timespec="seconds") if isinstance(value, datetime) else value.isoformat()
    if hasattr(value, "name") and isinstance(getattr(value, "name"), str) and hasattr(value, "value"):
        return value.name                                    # enum
    if value is None or isinstance(value, (str, int, float, bool, list, dict)):
        return value
    return str(value)


def format_cell(table_name, column, value, fk_labels=None):
    """ 一格要怎麼顯示：{"kind", "text", "full", "title"} """
    fk_labels = fk_labels or {}
    if value is None:
        return {"kind": "null", "text": "NULL"}
    if isinstance(column.type, Boolean) or isinstance(value, bool):
        return {"kind": "bool", "value": bool(value), "text": "是" if value else "否"}
    if hasattr(value, "name") and hasattr(value, "value") and not isinstance(value, (str, int)):
        value = value.name                                   # enum 物件
    if isinstance(value, datetime):
        return {"kind": "time", "text": value.strftime("%Y-%m-%d %H:%M:%S")}
    target = _fk_target(column)
    if target and (target[0], value) in fk_labels:
        return {"kind": "fk", "text": f"{fk_labels[(target[0], value)]} #{value}"}
    choices = CHOICES.get((table_name, column.name))
    if choices and str(value) in choices:
        return {"kind": "enum", "text": f"{choices[str(value)]}（{value}）"}
    if isinstance(value, (list, dict)) or isinstance(column.type, JSON) or (table_name, column.name) in JSON_TEXT_COLUMNS:
        return _json_cell(value)
    text = str(value)
    if text == "":
        return {"kind": "empty", "text": "（空字串）"}
    if len(text) > PREVIEW:
        return {"kind": "long", "text": text[:PREVIEW] + "…", "full": text}
    return {"kind": "text", "text": text}


def _json_cell(value):
    parsed = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            text = value
            return {"kind": "long", "text": text[:PREVIEW] + "…", "full": text} if len(text) > PREVIEW else {"kind": "text", "text": text}
    compact = json.dumps(parsed, ensure_ascii=False)
    if len(compact) <= PREVIEW:
        return {"kind": "json", "text": compact}
    return {"kind": "json", "text": compact[:PREVIEW] + "…", "full": json.dumps(parsed, ensure_ascii=False, indent=2)}


# ==================== 表單 ====================
@dataclass
class Field:
    name: str
    label: str
    kind: str                       # text / textarea / number / bool / datetime / date / select / json
    required: bool = False
    nullable: bool = True
    maxlength: int | None = None
    options: list = field(default_factory=list)      # [(value, label)]
    value: str = ""
    error: str = ""


def _model_column(name, column_name):
    return db.metadata.tables[name].columns[column_name]


def _options(name, column):
    choices = CHOICES.get((name, column.name))
    if isinstance(column.type, SAEnum) and column.type.enum_class is not None:
        return [(member.name, (choices or {}).get(member.name, member.name)) for member in column.type.enum_class]
    if choices:
        return list(choices.items())
    target = _fk_target(column)
    if target:
        ref = db.metadata.tables[target[0]]
        key = ref.columns[target[1]]
        label = ref.columns.get(LABEL_COLUMNS.get(target[0], target[1]))
        rows = db.session.execute(select(key, label).order_by(key).limit(1000)).all()
        return [(str(row_id), f"{text} #{row_id}" if text != row_id else str(row_id)) for row_id, text in rows]
    return []


def _kind(name, column):
    kind_type = column.type
    if isinstance(kind_type, SAEnum) or CHOICES.get((name, column.name)) or _fk_target(column):
        return "select"
    if isinstance(kind_type, Boolean):
        return "bool"
    if isinstance(kind_type, (Integer, Float, Numeric)):
        return "number"
    if isinstance(kind_type, DateTime):
        return "datetime"
    if isinstance(kind_type, Date):
        return "date"
    if isinstance(kind_type, JSON) or (name, column.name) in JSON_TEXT_COLUMNS:
        return "json"
    if isinstance(kind_type, Text) or (isinstance(kind_type, String) and (kind_type.length or 0) > 255):
        return "textarea"
    return "text"


def _has_default(column):
    return column.default is not None or column.server_default is not None


def _to_form_value(name, column, value):
    if value is None:
        return ""
    if hasattr(value, "name") and hasattr(value, "value") and not isinstance(value, (str, int)):
        return value.name
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, indent=2)
    if (name, column.name) in JSON_TEXT_COLUMNS:
        try:
            return json.dumps(json.loads(value), ensure_ascii=False, indent=2)
        except ValueError:
            return str(value)
    return str(value)


def form_fields(name, mode, obj=None, data=None, errors=None):
    """ 依 model 欄位產生表單；data 是送出的值（有錯時重新顯示） """
    policy = policy_for(name)
    names = policy.create if mode == "create" else policy.edit
    errors = errors or {}
    fields = []
    for column_name in names:
        if column_name in NEVER_EDIT:
            continue
        column = _model_column(name, column_name)
        kind = _kind(name, column)
        nullable = bool(column.nullable)
        if data is not None:
            value = data.get(column_name, "")
        elif obj is not None:
            value = _to_form_value(name, column, getattr(obj, column_name))
        else:
            value = _default_form_value(name, column)
        fields.append(Field(
            name=column_name, label=column_label(column_name), kind=kind, nullable=nullable,
            required=not nullable and not _has_default(column) and kind != "bool",
            maxlength=getattr(column.type, "length", None) if kind in ("text", "textarea") else None,
            options=_options(name, column) if kind == "select" else [], value=value, error=errors.get(column_name, "")))
    return fields


def _default_form_value(name, column):
    default = column.default.arg if column.default is not None and not callable(column.default.arg) else None
    if (name, column.name) in JSON_LISTS:
        return "[]"
    if default is None:
        return ""
    return _to_form_value(name, column, default)


class FormError(ValueError):
    pass


def _parse_value(name, column, raw):
    kind = _kind(name, column)
    raw = "" if raw is None else str(raw)
    text = raw.strip()
    if kind == "bool":
        if text not in ("0", "1"):
            raise FormError("請選是或否")
        return text == "1"
    if text == "":
        if kind in ("text", "textarea") and not column.nullable:
            if _has_default(column):
                return ""
            raise FormError("這一欄必填")
        if not column.nullable and not _has_default(column):
            raise FormError("這一欄必填")
        return None if column.nullable else _default_value(column)
    if kind == "select":
        allowed = {value for value, _ in _options(name, column)}
        if text not in allowed:
            raise FormError("請從選單裡選一個")
        if isinstance(column.type, SAEnum) and column.type.enum_class is not None:
            return column.type.enum_class[text]
        return int(text) if isinstance(column.type, Integer) else text
    if kind == "number":
        try:
            return int(text) if isinstance(column.type, Integer) else float(text)
        except ValueError:
            raise FormError("請填數字") from None
    if kind in ("datetime", "date"):
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            raise FormError("時間格式看不懂") from None
        return moment if kind == "datetime" else moment.date()
    if kind == "json":
        try:
            parsed = json.loads(text)
        except ValueError:
            raise FormError("格式不是正確的 JSON") from None
        if (name, column.name) in JSON_LISTS and not isinstance(parsed, list):
            raise FormError("格式不是正確的 JSON 陣列，例如 [\"FOOD\"]")
        if (name, column.name) in JSON_TEXT_COLUMNS:
            return json.dumps(parsed, ensure_ascii=False)
        return parsed
    length = getattr(column.type, "length", None)
    if length and len(text) > length:
        raise FormError(f"最多 {length} 個字")
    return text


def _default_value(column):
    if column.default is not None and not callable(column.default.arg):
        return column.default.arg
    return None


def parse_form(name, mode, form, obj=None):
    """ (值, 錯誤)；值只含表單上的欄位 """
    policy = policy_for(name)
    names = [n for n in (policy.create if mode == "create" else policy.edit) if n not in NEVER_EDIT]
    values, errors = {}, {}
    for column_name in names:
        column = _model_column(name, column_name)
        try:
            values[column_name] = _parse_value(name, column, form.get(column_name))
        except FormError as error:
            errors[column_name] = str(error)
    if not errors:
        _check_table_rules(name, values, errors, obj)
    if not errors:
        errors.update(unique_conflicts(name, values, obj))
    return values, errors


def _check_table_rules(name, values, errors, obj):
    """ 各表自己的規則 """
    if name == "invoice_records":
        if values.get("invoice_date"):
            day = to_iso_date(values["invoice_date"])
            if not day:
                errors["invoice_date"] = "日期看不懂，請填 2026-01-06 這種格式"
            else:
                values["invoice_date"] = day
        if values.get("total_amount") is not None and to_number(values["total_amount"]) is None:
            errors["total_amount"] = "總金額要是數字"
        if "for_whom" in values and values["for_whom"] == "全家":
            values["for_whom"] = None
    elif name == "payment_cards":
        from services.record_form import RecordError, parse_card
        try:
            values["last4"], values["name"] = parse_card(values.get("last4"), values.get("name") or "")
        except RecordError as error:
            errors["last4"] = str(error)
    elif name == "roles" and obj is not None and obj.name in PROTECTED_ROLES and values.get("name") != obj.name:
        errors["name"] = f"「{obj.name}」角色不能改名，管理後台靠它判斷誰是管理者"
    elif name == "family_members" and obj is not None:
        role, active = values.get("family_role"), values.get("is_active")
        if obj.is_owner and (role != FamilyRole.PARENT or active is False):
            errors["family_role" if role != FamilyRole.PARENT else "is_active"] = "主人一定是啟用中的家長；要換主人請用家庭設定的「交出主人」"
        elif obj.family_role == FamilyRole.PARENT and obj.is_active and (role != FamilyRole.PARENT or active is False):
            from database.services.CRUD.services import family_member_service
            if family_member_service.is_last_active_parent(obj):
                errors["family_role"] = "家庭至少要有一位啟用中的家長"


def unique_conflicts(name, values, obj=None):
    """ 單一欄位 unique 的值已經被別筆用掉時，回傳 {欄位: 訊息} """
    model = model_for(name)
    table = db.metadata.tables[name]
    unique = {column.name for column in table.columns if column.unique}
    for constraint in table.constraints:
        columns = list(constraint.columns)
        if isinstance(constraint, UniqueConstraint) and len(columns) == 1:
            unique.add(columns[0].name)
    errors = {}
    for column_name in unique & set(values):
        value = values[column_name]
        if value is None:
            continue
        query = model.query.filter(getattr(model, column_name) == value)
        if obj is not None:
            query = query.filter(model.id != obj.id)
        if query.first():
            errors[column_name] = "已經有別筆資料用了這個值，請換一個"
    return errors


INTEGRITY_MESSAGE = "存不進去：有值和別筆資料重複、必填欄位是空的，或選的關聯資料不存在。請檢查後再試一次"


# ==================== 寫入與稽核 ====================
def _mask(column_name, value):
    return MASKED if column_name in SECRET_COLUMNS and value is not None else _plain(value)


def audit(action, table_name, row_id, changes):
    """ 和這次修改放在同一個交易；由呼叫的人 commit """
    db.session.add(AdminAuditLog(
        admin_user_id=getattr(current_user, "id", None), admin_username=getattr(current_user, "username", "") or "",
        action=action, table_name=table_name, row_id=str(row_id),
        changes={key: [_mask(key, old), _mask(key, new)] for key, (old, new) in changes.items()}))


def snapshot(obj):
    return {column.name: (getattr(obj, column.key), None) for column in obj.__table__.columns}


def get_row(name, pk):
    model = model_for(name)
    if model is None:
        raise TableNotFound(name)
    return db.session.get(model, pk)


def require(name, action):
    """ 這張表可不可以這樣改；不行時丟出 NotAllowed """
    if name not in db_table_names() or model_for(name) is None:
        raise TableNotFound(name)
    policy = policy_for(name)
    allowed = {"create": bool(policy.create), "edit": bool(policy.edit), "delete": bool(policy.delete),
               "restore": policy.delete == "soft", "purge": policy.delete == "soft"}[action]
    if not allowed:
        raise NotAllowed(name)
    return policy


def create_row(name, values):
    model = model_for(name)
    if name == "invoice_records":
        values.setdefault("method", "後台新增")
        values.setdefault("items_json", "[]")
    obj = model(**values)
    db.session.add(obj)
    db.session.flush()
    audit("create", name, obj.id, {key: (None, value) for key, value in values.items()})
    return obj


def update_row(name, obj, values):
    changes = {}
    for key, value in values.items():
        old = getattr(obj, key)
        if _plain(old) != _plain(value):
            changes[key] = (old, value)
            setattr(obj, key, value)
    if changes:
        db.session.flush()
        audit("update", name, obj.id, changes)
    return changes


def references(name, obj):
    """ 還有哪些資料指向這一筆：[(表的中文名, 筆數)]；會一起清掉的關聯表不算 """
    found = []
    for table in db.metadata.sorted_tables:
        if table.name in CLEANED_WITH_ROW:
            continue
        for column in table.columns:
            for foreign_key in column.foreign_keys:
                if foreign_key.column.table.name != name or foreign_key.ondelete:
                    continue
                key = getattr(obj, foreign_key.column.name)
                count = db.session.scalar(select(func.count()).select_from(table).where(column == key))
                if count:
                    found.append((policy_for(table.name).label, count))
    return found


def delete_problem(name, obj):
    """ 不能刪時的原因；可以刪回傳 None """
    if name == "roles" and obj.name in PROTECTED_ROLES:
        return f"「{obj.name}」角色不能刪除，管理後台靠它判斷誰是管理者"
    if name == "family_members":
        from database.services.CRUD.services import family_member_service
        if obj.is_owner:
            return "不能移出家庭的主人；要換主人請用家庭設定的「交出主人」，或到「家庭管理」刪除整個家庭"
        if family_member_service.is_last_active_parent(obj):
            return "家庭至少要有一位啟用中的家長，不能移出"
        return None
    if name == "invoice_records":
        return None
    used = references(name, obj)
    if used:
        return "還有資料用到這一筆，不能刪除：" + "、".join(f"{label} {count} 筆" for label, count in used)
    return None


def delete_row(name, obj):
    """ 依表的規則刪除；回傳給使用者看的訊息 """
    policy = policy_for(name)
    if policy.delete == "soft":
        audit("delete", name, obj.id, {"is_deleted": (obj.is_deleted, True)})
        obj.is_deleted, obj.deleted_at = True, datetime.now()
        return "已移到垃圾桶，可以還原"
    if policy.delete == "member":
        from database.services.CRUD.services import family_service, invoice_service
        user, family_id = obj.user, obj.family_id
        audit("delete", name, obj.id, snapshot(obj))
        invoice_service.keep_in_family(obj.user_id, family_id)   # 已經發生的花費留在家裡
        db.session.delete(obj)
        db.session.flush()
        family_service.ensure_solo(user, commit=False)          # 對方回到自己一個人的家庭
        return "已移出家庭。對方存的單據留在家庭的紀錄，對方回到自己一個人的家庭"
    audit("delete", name, obj.id, snapshot(obj))
    db.session.delete(obj)
    return "已刪除"


def restore_row(name, obj):
    audit("restore", name, obj.id, {"is_deleted": (True, False)})
    obj.is_deleted, obj.deleted_at = False, None


def purge_row(name, obj):
    audit("delete", name, obj.id, {**snapshot(obj), "永久刪除": (False, True)})
    db.session.delete(obj)


def delete_impact(name, obj):
    """ 刪除確認頁上的說明 """
    policy = policy_for(name)
    if policy.delete == "soft":
        return "這張單據會移到垃圾桶，不再算進花費；之後可以在垃圾桶還原。"
    if policy.delete == "member":
        from database.models.invoice import InvoiceRecord
        count = InvoiceRecord.query.filter_by(user_id=obj.user_id).count()
        return (f"會把「{obj.nickname}」移出家庭。對方存的 {count} 張單據留在這個家庭的紀錄，"
                "對方回到自己一個人的家庭，之後只看得到自己存的。")
    if name == "family_invitations":
        return "這個邀請的連結和家庭代碼會一起失效。"
    if name == "hidden_form_choices":
        return "這個常用按鈕會放回表單，不會改任何單據。"
    return "這一筆會從資料庫刪除，無法復原（操作紀錄會保留舊值）。"
