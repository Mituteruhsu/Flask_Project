# forms/account_forms.py
from flask_login import current_user
from flask_wtf import FlaskForm
from wtforms import PasswordField, StringField
from wtforms.validators import DataRequired, Email, EqualTo, Length, Regexp, ValidationError

from database.services.CRUD.services import user_service


USERNAME = [
    DataRequired("請填寫帳號"), Length(3, 30, "帳號要 3 到 30 個字"),
    # 不可以有 @，避免和別人的 Email 混淆（登入時帳號和 Email 填在同一格）
    Regexp(r"^[\w.-]+$", message="帳號只能用文字、數字、底線、點和減號")]
EMAIL = [DataRequired("請填寫 Email"), Length(max=120, message="Email 太長了"), Email("Email 格式不正確")]
CURRENT_PASSWORD = [DataRequired("請輸入現在的密碼")]


class NewPasswordForm(FlaskForm):
    password = PasswordField("密碼（至少 8 個字）", validators=[
        DataRequired("請設定密碼"), Length(8, 128, "密碼要 8 到 128 個字")],
        render_kw={"autocomplete": "new-password"})
    confirm = PasswordField("再輸入一次密碼", validators=[
        DataRequired("請再輸入一次密碼"), EqualTo("password", "兩次輸入的密碼不一樣")],
        render_kw={"autocomplete": "new-password"})


class RegisterForm(NewPasswordForm):
    username = StringField("帳號", validators=USERNAME,
                           render_kw={"autocomplete": "username", "autocapitalize": "none"})
    email = StringField("Email", validators=EMAIL, render_kw={"type": "email", "autocomplete": "email"})

    def validate_username(self, field):
        if user_service.is_taken(username=field.data):
            raise ValidationError("這個帳號已經有人使用，請換一個")

    def validate_email(self, field):
        field.data = field.data.strip().lower()
        if user_service.is_taken(email=field.data):
            raise ValidationError("這個 Email 已經註冊過，請直接登入")


class PasswordForm(NewPasswordForm):
    current = PasswordField("現在的密碼", validators=CURRENT_PASSWORD, render_kw={"autocomplete": "current-password"})


class ProfileForm(FlaskForm):
    username = StringField("帳號", validators=USERNAME,
                           render_kw={"autocomplete": "username", "autocapitalize": "none"})
    email = StringField("Email", validators=EMAIL, render_kw={"type": "email", "autocomplete": "email"})
    current = PasswordField("現在的密碼", validators=CURRENT_PASSWORD, render_kw={"autocomplete": "current-password"})

    def validate_username(self, field):
        if user_service.is_taken(exclude_id=current_user.id, username=field.data):
            raise ValidationError("這個帳號已經有人使用，請換一個")

    def validate_email(self, field):
        field.data = field.data.strip().lower()
        if user_service.is_taken(exclude_id=current_user.id, email=field.data):
            raise ValidationError("這個 Email 已經有人使用，請換一個")


NICKNAME = [DataRequired("請填寫家人怎麼稱呼你"), Length(1, 50, "最多 50 個字")]


class RegisterAndJoinForm(RegisterForm):
    nickname = StringField("家人怎麼稱呼你", validators=NICKNAME)


class JoinForm(FlaskForm):
    nickname = StringField("家人怎麼稱呼你", validators=NICKNAME)


FAMILY_NAME = [DataRequired("請填寫家庭名稱"), Length(1, 100, "最多 100 個字")]


class StartFamilyForm(JoinForm):
    name = StringField("家庭名稱，例如「許家記帳本」", validators=FAMILY_NAME)


class FamilyNameForm(FlaskForm):
    name = StringField("家庭名稱", validators=FAMILY_NAME)


class JoinCodeForm(FlaskForm):
    code = StringField("家庭代碼", validators=[DataRequired("請輸入家人給你的 8 碼代碼"), Length(max=20, message="代碼是 8 個字")],
                       render_kw={"autocapitalize": "characters", "autocomplete": "off", "autocorrect": "off",
                                  "spellcheck": "false", "maxlength": "12", "inputmode": "text",
                                  "placeholder": "例如 K7QM-3XPA"})
