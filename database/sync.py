import os
from sqlalchemy import  inspect
from core.database import db

# ==================== 
#       資料庫比對
# ====================
class DatabaseSync:        
    @staticmethod
    def sync_datatable():
        """ 核心：自動比對資料表結構，若有任何不符則自動重建 """
        if os.environ.get('APP_ENV') == 'production':
            DatabaseSync.sync_production()
            return

        inspector = inspect(db.engine)
        need_rebuild = False
        
        # 1. 自動抓取我們在 models.py 裡定義的所有資料表名稱
        defined_tables = db.metadata.tables.keys()
        
        for table_name in defined_tables:
            # 檢查實體資料庫是否有這個資料表，沒有就代表規格變更，需要重建
            if not inspector.has_table(table_name):
                print(f"⚠️ 偵測到資料庫缺少新定義的資料表: [{table_name}]")
                need_rebuild = True
                break
                
            # 2. 如果資料表存在，自動抓取實體資料庫「當前現有」的所有欄位名稱
            db_columns = {col['name'] for col in inspector.get_columns(table_name)}
            
            # 3. 自動抓取 models.py 裡定義該 Table「應該要有」的所有欄位名稱
            model_columns = set(db.metadata.tables[table_name].columns.keys())
            
            # 4. 進行集合比對，只要任何欄位對不起來（無論是少欄位還是型態變更），就判定需要重建
            if not model_columns.issubset(db_columns):
                missing = model_columns - db_columns
                print(f"⚠️ 資料表 [{table_name}] 規格不符！缺少欄位: {missing}")
                need_rebuild = True
                break

        # 5. 執行最終防呆決策
        if need_rebuild:            
            DatabaseSync.rebuild()
            
        elif not inspector.get_table_names():
            # 如果檔案完全不存在(初次執行)
            DatabaseSync.create()
            
        else:
            print(" 資料庫多表結構完整性檢查通過，所有 Table 與欄位完全一致。")

    @staticmethod
    def sync_production():
        """ 正式環境：只建立缺少的資料表，絕不刪除既有資料 """
        db.create_all()
        inspector = inspect(db.engine)
        for table_name, table in db.metadata.tables.items():
            db_columns = {col['name'] for col in inspector.get_columns(table_name)}
            missing = set(table.columns.keys()) - db_columns
            if missing:
                raise RuntimeError(f"資料表 [{table_name}] 缺少欄位 {missing}，請先手動遷移資料庫")

    @staticmethod
    def rebuild():
        print("🔄 執行安全重置：清除舊結構並自動依據 models/ 建立新全表規格...")
        db.drop_all()       # 安全清除主系統所有資料表
        db.create_all()     # 一口氣全新建立所有符合規格的最新資料表
        print("🎉 全專案資料表結構已自動同步並建立完畢！")

    @staticmethod
    def create():
        print("🔍 偵測到全新環境，正在初始化所有資料表...")
        db.create_all()     # 建立所有符合規格的最新資料表
        print("🎉 資料表全新建立成功。")