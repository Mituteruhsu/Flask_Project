from core.database import db
from database.sync import DatabaseSync
from database.seed import DatabaseSeeder
from database.data_migrations import run_data_migrations

# ==================== 
# 資料庫比對與初始化服務
# ====================
class DBService:
    @staticmethod
    def init_db(app):
        """ 全自動多表規格比對與初始化機制 """
        db.init_app(app)
        with app.app_context():
            DatabaseSync.sync_datatable()
            run_data_migrations()
            # 順序很重要：Capability / Permission 是基礎資料，
            # Role 依賴 Permission、Plan 依賴 Capability，所以要先建立被依賴的那一方
            DatabaseSeeder.seed_capabilities()
            DatabaseSeeder.seed_permissions()
            DatabaseSeeder.seed_roles()
            DatabaseSeeder.seed_plans()
            DatabaseSeeder.seed_admin_user()

            # 獨立資料表，無相依順序問題（FlashText 修正字典）
            DatabaseSeeder.seed_correction_dictionaries()

            # 加入其他初始化流程，也都放在這裡: 以下範例
            # DatabaseSeeder.seed_roles()
            # DatabaseSeeder.seed_permissions()
            # DatabaseSeeder.seed_admin_user()
            # DatabaseSeeder.seed_system_settings()
            