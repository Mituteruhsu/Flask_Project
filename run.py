import os
from flask import Flask
from flask_wtf import CSRFProtect
from core.login import init_login_manager
from core.secret_key import load_secret_key

from database.init_db import DBService
from routes.index_bp import index_bp
from routes.demo_bp import demo_bp
from routes.auth_bp import auth_bp
from routes.dashboard_bp import dashboard_bp
from routes.admin_bp import admin_bp
from routes.user_bp import user_bp
from routes.family_bp import family_bp
from routes.invoice_bp import invoice_bp
from routes.account_bp import account_bp
from routes.help_bp import help_bp
from routes.join_bp import join_bp
from routes.import_bp import import_bp
from routes.tracker_bp import tracker_bp


# ===========================
#       Flask App
# ===========================
app = Flask(__name__)

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
# SECRET_KEY 用於登入狀態與 CSRF 保護，必須固定，否則每次重新啟動都會把所有人登出
app.config['SECRET_KEY'] = load_secret_key(os.path.join(PROJECT_DIR, '.secret_key'))
# 只記金鑰從哪裡來，不記內容：本機檔案在 Render 免費方案重新啟動就會不見，大家會被登出、家庭代碼失效
print("🔑 SECRET_KEY 來源：" + ("環境變數" if os.environ.get("SECRET_KEY", "").strip()
                                  else "本機檔案（重新啟動後可能會換）"), flush=True)
if os.environ.get("RENDER"):
    # Render 前面有代理：網址用使用者看到的 https（邀請連結、QR 碼）；IP 另外由 utils/rate_limit.client_ip 處理
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1, x_host=0, x_port=0, x_prefix=0)

    _seen_proxy_headers = False

    @app.before_request
    def _log_proxy_headers_once():
        """ 每次啟動記一次代理標頭的樣子（只記有沒有、幾層，不記 IP），確認次數限制用對了來源 """
        global _seen_proxy_headers
        from flask import request
        if _seen_proxy_headers or not (request.headers.get("X-Forwarded-For") or request.headers.get("CF-Connecting-IP")):
            return                           # Render 自己的健康檢查沒有經過代理，不算
        _seen_proxy_headers = True
        forwarded = [part for part in request.headers.get("X-Forwarded-For", "").split(",") if part.strip()]
        names = [name for name in ("CF-Connecting-IP", "True-Client-IP", "X-Real-IP") if request.headers.get(name)]
        print(f"🌐 代理標頭：X-Forwarded-For {len(forwarded)} 層，另有 {', '.join(names) or '無'}", flush=True)
# 安全碼跟著登入狀態一起失效就好；預設一小時會讓慢慢核對多張單據的人存不進去
app.config['WTF_CSRF_TIME_LIMIT'] = None
csrf = CSRFProtect(app)

# 設定 Jsonify 不要自動排序 key，保持原本的順序
app.json.sort_keys = False
# 使用項目目錄下的 uploads 資料夾（解決 Windows /tmp 路徑問題）
UPLOAD_FOLDER = os.path.join(PROJECT_DIR, 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)  # 確保資料夾存在
DB_PATH = os.path.join(PROJECT_DIR, 'invoices.db')
# ===== ↑↑↑↑↑ Flask App ↑↑↑↑↑ =====

# ========================
#       Database
# ========================
# 程式啟動時，立即初始化或檢查資料庫
# 配置 Flask-SQLAlchemy 連線路徑
# 設定環境變數 DATABASE_URL 可改用其他資料庫，例如測試時避免動到 invoices.db
def _clean_database_url(value):
    """ 整理從主控台複製來的網址：去掉空白、引號，以及常一起複製到的 psql 或 DATABASE_URL= 開頭 """
    value = (value or "").strip()
    for prefix in ("DATABASE_URL=", "psql "):
        if value.startswith(prefix):
            value = value[len(prefix):].strip()
    value = value.strip("'\"")
    # 有些服務給的網址開頭是 postgres://，SQLAlchemy 只認 postgresql://
    if value.startswith("postgres://"):
        value = "postgresql://" + value[len("postgres://"):]
    return value


def _describe_bad_url(value):
    """ 網址格式不對時，說明它長什麼樣子，但不印出內容（裡面可能有密碼） """
    scheme = value.split("://", 1)[0] if "://" in value else None
    return (f"DATABASE_URL 格式不對：長度 {len(value)}，"
            f"{'開頭是 ' + scheme + '://' if scheme and scheme.isascii() and scheme.replace('+', '').isalnum() else '沒有 xxx:// 開頭'}，"
            f"{'有' if '@' in value else '沒有'} @，{'有' if ' ' in value else '沒有'}空格，"
            f"{'有' if 'host=' in value else '沒有'} host=。應該是 postgresql://使用者:密碼@主機/資料庫?sslmode=require")


DATABASE_URL = _clean_database_url(os.environ.get('DATABASE_URL')) or f"sqlite:///{DB_PATH}"
try:
    from sqlalchemy.engine import make_url
    make_url(DATABASE_URL)
except Exception:
    print(_describe_bad_url(DATABASE_URL), flush=True)
    # 結束碼 3 讓 gunicorn 直接停下，不會一直重開；Render 會保留上一版網站
    raise SystemExit(3) from None
app.config['SQLALCHEMY_DATABASE_URI'] = DATABASE_URL
if not DATABASE_URL.startswith("sqlite"):
    # 雲端資料庫（例如 Neon）閒置時會休眠並切斷連線，使用前先確認連線還活著
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {"pool_pre_ping": True, "pool_recycle": 300}
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# 核心：初始化 db 並與 app 綁定，防呆資料庫初始化，自動檢查並建立所有資料表
DBService.init_db(app)
# ===== ↑↑↑↑↑ Database ↑↑↑↑↑ =====

# ===========================
#       Blueprints
# ===========================
# 藉由建立 Blueprint 來模組化路由，方便管理不同功能的路由群組
# Login / Auth
init_login_manager(app)
app.register_blueprint(index_bp)
app.register_blueprint(auth_bp)
app.register_blueprint(demo_bp)
csrf.exempt(demo_bp)          # ← 新增這行：Demo 端點對外公開，不走 CSRF token 驗證
# 前端路由 與 API 串接
app.register_blueprint(dashboard_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(user_bp)
app.register_blueprint(family_bp)
app.register_blueprint(invoice_bp)
app.register_blueprint(account_bp)
app.register_blueprint(help_bp)
app.register_blueprint(join_bp)
app.register_blueprint(import_bp)
app.register_blueprint(tracker_bp)
# ===== ↑↑↑↑↑ Blueprints ↑↑↑↑↑ =====

if __name__ == '__main__':
    # app.run(debug=True)
    # host='0.0.0.0' 代表監聽所有網路介面
    # port=8000 可以自訂埠號（預設是 5000）
    # 除錯模式會讓連得到網站的人看到程式內部，需要時才用環境變數 FLASK_DEBUG=1 打開
    app.run(host='0.0.0.0', port=8000, debug=os.environ.get('FLASK_DEBUG') == '1')
