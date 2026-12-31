# forms/member_forms.py
from flask_wtf import FlaskForm
from wtforms import StringField, SelectField, BooleanField
from wtforms.validators import DataRequired, Length

from database.models.family.family_member import RELATIONS

class FamilyMemberForm(FlaskForm):
    nickname = StringField("暱稱", validators=[
        DataRequired("請填寫暱稱"), Length(1, 50, "暱稱最多 50 個字")])
    relation = SelectField("稱謂", choices=[("", "未設定"), *((key, name) for key, (name, _) in RELATIONS.items())])
    family_role = SelectField(
        "身份（可以做什麼）",
        choices=[("parent", "家長"), ("child", "小孩"), ("viewer", "唯讀家人")],
        validators=[DataRequired("請選擇身份")],
    )
    is_active = BooleanField("啟用中", default=True)

class InviteForm(FlaskForm):
    relation = SelectField("要邀請的人是你的", choices=[(key, name) for key, (name, _) in RELATIONS.items()])
