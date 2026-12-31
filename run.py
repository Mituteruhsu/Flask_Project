import os
from flask import Flask
from flask_wtf import CSRFProtect
from core.login import init_login_manager

from database.init_db import DBService
from routes.index_bp import index_bp
from routes.demo_bp import demo_bp
from routes.auth_bp import auth_bp
from routes.dashboard_bp import dashboard_bp
from routes.admin_bp import admin_bp
from routes.user_bp import user_bp
from routes.family_bp import family_bp
from routes.invoice_bp import invoice_bp


# ===========================
#       Flask App
# ===========================
app = Flask(__name__)

# 正式環境 (APP_ENV=production) 的機密一律由環境變數提供，缺少時直接拒絕啟動
IS_PRODUCTION = os.environ.get('APP_ENV') == 'production'
if IS_PRODUCTION:
    missing = [k for k in ('SECRET_KEY', 'DATABASE_URL', 'ADMIN_PASSWORD') if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"正式環境缺少必要的環境變數: {', '.join(missing)}")
    app.config['SESSION_COOKIE_SECURE'] = True
    app.config['REMEMBER_COOKIE_SECURE'] = True

# 本機開發未設定 SECRET_KEY 時才隨機產生（重啟後需重新登入）
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or os.urandom(24)
csrf = CSRFProtect(app)
# print(f"Flask App 啟動中，使用的 SECRET_KEY 為: {app.config['SECRET_KEY']}")

# 設定 Jsonify 不要自動排序 key，保持原本的順序
app.json.sort_keys = False
# 使用項目目錄下的 uploads 資料夾（解決 Windows /tmp 路徑問題）
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(PROJECT_DIR, 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)  # 確保資料夾存在
DB_PATH = os.path.join(PROJECT_DIR, 'invoices.db')
# ===== ↑↑↑↑↑ Flask App ↑↑↑↑↑ =====

# ========================
#       Database
# ========================
# 程式啟動時，立即初始化或檢查資料庫
# 配置 Flask-SQLAlchemy 連線路徑
# 有 DATABASE_URL 就用外部資料庫（PostgreSQL），否則使用本機 SQLite
DATABASE_URL = os.environ.get('DATABASE_URL')
if DATABASE_URL:
    # 統一改用 psycopg 3 驅動
    for prefix in ('postgres://', 'postgresql://'):
        if DATABASE_URL.startswith(prefix):
            DATABASE_URL = 'postgresql+psycopg://' + DATABASE_URL[len(prefix):]
            break
    # 連線閒置被資料庫關閉時自動重連
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_pre_ping': True, 'pool_recycle': 280}
app.config['SQLALCHEMY_DATABASE_URI'] = DATABASE_URL or f"sqlite:///{DB_PATH}"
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
# ===== ↑↑↑↑↑ Blueprints ↑↑↑↑↑ =====

if __name__ == '__main__':
    # app.run(debug=True)
    # host='0.0.0.0' 代表監聽所有網路介面
    # port=8000 可以自訂埠號（預設是 5000）
    app.run(host='0.0.0.0', port=8000, debug=True)
