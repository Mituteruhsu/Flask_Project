# core/secret_key.py
"""取得固定的 SECRET_KEY，重新啟動後使用者仍保持登入。"""
import os
import secrets
import tempfile


def load_secret_key(path):
    """ 優先使用環境變數 SECRET_KEY；沒有設定時，使用（或第一次建立）本機檔案中的金鑰 """
    key = os.environ.get("SECRET_KEY", "").strip()
    if key:
        return key
    key = _read(path)
    if key:
        return key

    # 先寫好暫存檔再一次換上，中途當機也不會留下不完整的金鑰；mkstemp 建立的檔案只有本人能讀取
    handle, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=os.path.basename(path))
    with os.fdopen(handle, "w", encoding="utf-8") as file:
        file.write(secrets.token_hex(32))
    os.replace(temporary, path)
    return _read(path)


def _read(path):
    try:
        with open(path, encoding="utf-8") as file:
            return file.read().strip()
    except FileNotFoundError:
        return ""
