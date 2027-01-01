# Render 免費方案用的測試站映像檔
# 映像檔裡不放 invoices.db、uploads/ 與收據照片（見 .dockerignore），每次啟動都是全新的測試資料庫
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    # 預設的測試資料庫放在程式資料夾外面，Render 免費方案重開就清空；
    # 在 Render 設定環境變數 DATABASE_URL（例如 Neon 的 Postgres 網址）就會改用它，資料重開也留得住
    DATABASE_URL=sqlite:////data/test.db \
    # 免費方案只有 512 MB 記憶體：文字辨識用的照片長邊縮到 2000、OCR 偵測用 1600、只開一個運算執行緒；
    # QR Code 很小，讀 QR Code 時照片長邊保留到 4032（一般手機照片不縮）
    IMAGE_MAX_SIDE=2000 \
    QR_MAX_SIDE=4032 \
    OCR_MAX_SIDE=1600 \
    OCR_THREADS=1 \
    # 限制 glibc 的記憶體區塊數，多執行緒時記憶體不會越用越多
    MALLOC_ARENA_MAX=2

# pyzbar 需要系統的 zbar 函式庫來讀 QR Code
RUN apt-get update \
    && apt-get install -y --no-install-recommends libzbar0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# psycopg2-binary 讓程式能連 Postgres（Neon）
RUN pip install --no-cache-dir -r requirements.txt gunicorn==27.0.1 psycopg2-binary==2.9.13

COPY . .
RUN mkdir -p /data

# Render 會用環境變數 PORT 告訴程式要聽哪個埠（預設 10000）
# 記憶體小，只開一個 worker，讓 OCR 模型只載入一份；辨識可能較慢，timeout 放寬
CMD gunicorn run:app --bind 0.0.0.0:${PORT:-10000} --workers 1 --threads 2 --timeout 180
