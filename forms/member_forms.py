# forms/member_forms.py
from flask_wtf import FlaskForm
from wtforms import StringField, SelectField, BooleanField
from wtforms.validators import DataRequired, Length

class FamilyMemberForm(FlaskForm):
    nickname = StringField("暱稱", validators=[
        DataRequired("請填寫暱稱"), Length(1, 50, "暱稱最多 50 個字")])
    family_role = SelectField(
        "身份",
        choices=[("parent", "家長"), ("child", "小孩"), ("viewer", "唯讀家人")],
        validators=[DataRequired("請選擇身份")],
    )
    is_active = BooleanField("啟用中", default=True)

class AddFamilyMemberForm(FamilyMemberForm):
    identifier = StringField("對方的帳號或 Email", validators=[DataRequired("請填寫對方的帳號或 Email")])
    is_active = None  # 新成員一律啟用
