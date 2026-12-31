# core/login.py
"""
Flask-Login 初始化
在 run.py 裡呼叫 init_login_manager(app) 即可。
"""
from flask import request
from flask_login import COOKIE_NAME, LoginManager, login_user

from core.database import db
from database.models.user import User

login_manager = LoginManager()
login_manager.login_view = "auth.login"        # 未登入時自動導向登入頁
login_manager.login_message = "請先登入才能使用此功能"
login_manager.login_message_category = "warning"


def init_login_manager(app):
    login_manager.init_app(app)


@login_manager.user_loader
def load_user(login_id: str):
    """ login_id 是 User.get_id()；密碼改過就對不上，要重新登入 """
    user_id = login_id.partition(".")[0]
    user = db.session.get(User, int(user_id)) if user_id.isdecimal() else None
    return user if user and user.get_id() == login_id else None


def renew_login(user):
    """ 改了自己的密碼後，讓目前這個裝置保持登入 """
    login_user(user, remember=COOKIE_NAME in request.cookies)

