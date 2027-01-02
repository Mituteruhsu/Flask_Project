# database/models/form_choice.py
"""
表單「常用選項」裡拿掉的按鈕（給誰用、分類小項）。

常用選項本身照舊從單據算出來（用過一次就會出現），這張表只記「拿掉的」：
- 家長或主人拿掉：全家都不再看到（family_id 有值、user_id 是空的）
- 小孩拿掉：只有自己看不到（family_id 和 user_id 都有值）
- 沒有家庭：只記自己（family_id 是空的、user_id 有值）
拿掉或放回都不會改任何單據。

family_id / user_id 其中一個可能是空的，資料庫的 unique 擋不住重複（NULL 彼此不相等），
所以一律先查再寫（hide_choice）。
"""
from sqlalchemy import and_, or_

from core.database import db
from database.mixins import TimestampMixin
from database.models.family.family_member import FamilyRole

FOR_WHOM = "for_whom"
SUB = "sub"
KINDS = (FOR_WHOM, SUB)
WHOLE_FAMILY = "全家"                 # 空白的意思，不能拿掉
VALUE_LIMIT = 40
CATEGORY_LIMIT = 30


class HiddenFormChoice(db.Model, TimestampMixin):
    __tablename__ = "hidden_form_choices"
    id = db.Column(db.Integer, primary_key=True)
    family_id = db.Column(db.Integer, db.ForeignKey("families.id", ondelete="CASCADE"), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    kind = db.Column(db.String(10), nullable=False)                      # for_whom | sub
    category = db.Column(db.String(CATEGORY_LIMIT), nullable=False, default="")   # 分類小項才有
    value = db.Column(db.String(VALUE_LIMIT), nullable=False)
    hidden_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    def __repr__(self):
        return f"<HiddenFormChoice {self.kind}:{self.category}:{self.value}>"


def scope_of(membership, user_id):
    """
    這個人拿掉的選項存在哪裡：{"family_id", "user_id"}；唯讀家人不能整理，回傳 None
    """
    if getattr(membership, "family_id", None) is None:        # 沒有家庭（或 OwnRecords）
        return {"family_id": None, "user_id": user_id}
    if membership.family_role == FamilyRole.VIEWER:
        return None
    if membership.family_role == FamilyRole.PARENT or membership.is_owner:
        return {"family_id": membership.family_id, "user_id": None}
    return {"family_id": membership.family_id, "user_id": user_id}


def _in_scope(scope):
    query = HiddenFormChoice.query
    for column in ("family_id", "user_id"):
        value = scope[column]
        attribute = getattr(HiddenFormChoice, column)
        query = query.filter(attribute.is_(None) if value is None else attribute == value)
    return query


def hidden_choices(membership, user_id):
    """
    (看不到的, 自己能放回的)：兩個都是 [(kind, category, value)]，後拿掉的在前。
    小孩看不到「家長拿掉的」和「自己拿掉的」，但只能放回自己的
    """
    if getattr(membership, "family_id", None) is None:
        rows = _in_scope({"family_id": None, "user_id": user_id}).all()
    else:
        rows = HiddenFormChoice.query.filter(
            HiddenFormChoice.family_id == membership.family_id,
            or_(HiddenFormChoice.user_id.is_(None), HiddenFormChoice.user_id == user_id)).all()
    rows.sort(key=lambda row: row.id, reverse=True)
    scope = scope_of(membership, user_id)
    mine = [row for row in rows if scope and row.family_id == scope["family_id"] and row.user_id == scope["user_id"]]
    key = lambda row: (row.kind, row.category or "", row.value)
    return [key(row) for row in rows], [key(row) for row in mine]


def hide_choice(scope, kind, category, value, hidden_by):
    """ 在這個範圍拿掉一個選項；已經拿掉了就不再多存一筆。回傳是否新增 """
    if _in_scope(scope).filter_by(kind=kind, category=category or "", value=value).first():
        return False
    db.session.add(HiddenFormChoice(**scope, kind=kind, category=category or "", value=value, hidden_by=hidden_by))
    db.session.commit()
    return True


def restore_choice(scope, kind, category, value):
    """ 放回這個範圍拿掉的選項（別人範圍的不動）。回傳放回幾筆 """
    count = _in_scope(scope).filter_by(kind=kind, category=category or "", value=value).delete(synchronize_session=False)
    db.session.commit()
    return count


def restore_used(membership, user_id, for_whom=None, sub_category=None, category=None):
    """
    存了一張單據：自己範圍內拿掉過的同名選項自動放回（小孩不能放回家長拿掉的）。
    編輯單據存檔時也可以呼叫
    """
    scope = scope_of(membership, user_id)
    if scope is None:
        return 0
    conditions = []
    if for_whom:
        conditions.append(and_(HiddenFormChoice.kind == FOR_WHOM, HiddenFormChoice.value == for_whom))
    if sub_category and category:
        conditions.append(and_(HiddenFormChoice.kind == SUB, HiddenFormChoice.category == category,
                                  HiddenFormChoice.value == sub_category))
    if not conditions:
        return 0
    count = _in_scope(scope).filter(or_(*conditions)).delete(synchronize_session=False)
    db.session.commit()
    return count
