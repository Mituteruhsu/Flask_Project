from sqlalchemy import DateTime, inspect, literal
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.schema import CreateColumn, UniqueConstraint
from core.database import db


class SchemaSyncError(RuntimeError):
    """ 資料庫無法安全升級時丟出，讓程式停止啟動，而不是犧牲既有資料 """


# ====================
#       資料庫比對
# ====================
class DatabaseSync:
    @staticmethod
    def sync_datatable():
        """
        核心：比對 models 與實體資料庫，只補上缺少的資料表與欄位。
        絕不刪除資料表或資料；全部在同一個交易內完成，任何一步失敗就整批還原並停止啟動。
        """
        with db.engine.connect() as conn:
            if conn.dialect.name == "sqlite":
                # Python 的 sqlite3 不會替 ALTER TABLE 自動開啟交易，要自己開才能整批還原
                conn.exec_driver_sql("BEGIN IMMEDIATE")

            missing = DatabaseSync._missing_columns(conn)
            problems = [
                f"[{column.table.name}.{column.name}] {reason}"
                for column in missing
                if (reason := DatabaseSync._unsafe_reason(column))
            ]
            if problems:
                raise SchemaSyncError(DatabaseSync._stop_message("；".join(problems)))

            try:
                db.metadata.create_all(conn)     # 只會建立不存在的資料表
                for column in missing:
                    print(f"⚠️ 資料表 [{column.table.name}] 補上新欄位: {column.name}")
                    DatabaseSync._add_column(conn, column)
                DatabaseSync._add_indexes(conn, missing)
                conn.commit()
            except SQLAlchemyError as e:
                conn.rollback()
                raise SchemaSyncError(DatabaseSync._stop_message(str(e))) from e
        print("✅ 資料庫結構檢查完成，既有資料皆已保留。")

    @staticmethod
    def _missing_columns(conn):
        """ 已存在的資料表中，models 有定義但資料庫沒有的欄位 """
        inspector = inspect(conn)
        missing = []
        for table in db.metadata.sorted_tables:
            if inspector.has_table(table.name):
                existing = {col["name"] for col in inspector.get_columns(table.name)}
                missing += [column for column in table.columns if column.name not in existing]
        return missing

    @staticmethod
    def _unsafe_reason(column):
        """ 無法安全補上時回傳原因，可以補上時回傳 None """
        if column.primary_key:
            return "是主鍵，無法加到既有資料表"
        if (not column.nullable and column.server_default is None
                and DatabaseSync._existing_row_value(column) is None):
            return "不可為空，但沒有可以填入既有資料的預設值"
        return None

    @staticmethod
    def _existing_row_value(column):
        """ 既有資料列在新欄位要填入的值，沒有合適的值時回傳 None """
        default = column.default
        if default is None:
            return None
        if default.is_scalar:
            return default.arg
        if default.is_callable and isinstance(column.type, DateTime):
            return default.arg(None)     # 例如 created_at：既有資料以升級當下的時間填入
        return None

    @staticmethod
    def _add_column(conn, column):
        quote = conn.dialect.identifier_preparer
        ddl = str(CreateColumn(column).compile(dialect=conn.dialect))
        value = DatabaseSync._existing_row_value(column)
        if value is not None and column.server_default is None:
            ddl += " DEFAULT " + str(literal(value, column.type).compile(
                dialect=conn.dialect, compile_kwargs={"literal_binds": True}))
        for key in column.foreign_keys:
            ddl += f" REFERENCES {quote.format_table(key.column.table)} ({quote.format_column(key.column)})"
        conn.exec_driver_sql(f"ALTER TABLE {quote.format_table(column.table)} ADD COLUMN {ddl}")

    @staticmethod
    def _add_indexes(conn, columns):
        """ 補上新欄位的索引與唯一限制（SQLite 不能在 ADD COLUMN 時直接加 UNIQUE） """
        quote = conn.dialect.identifier_preparer
        for table in {column.table for column in columns}:
            added = {column.name for column in columns if column.table is table}
            for index in table.indexes:
                if added & set(index.columns.keys()):
                    index.create(conn)
            for constraint in table.constraints:
                if isinstance(constraint, UniqueConstraint) and added & set(constraint.columns.keys()):
                    names = constraint.columns.keys()
                    name = quote.quote(constraint.name or f"uq_{table.name}_{'_'.join(names)}")
                    fields = ", ".join(quote.quote(field) for field in names)
                    conn.exec_driver_sql(
                        f"CREATE UNIQUE INDEX {name} ON {quote.format_table(table)} ({fields})")

    @staticmethod
    def _stop_message(detail):
        return (f"資料庫無法安全升級，程式已停止啟動，既有資料完全沒有變動。原因：{detail}。"
                "請先備份資料庫檔案，再請工程師處理。")
