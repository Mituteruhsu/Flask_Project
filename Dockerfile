FROM python:3.13-slim-trixie

# libzbar0：QR Code 解碼；libgl1 / libglib2.0-0t64：OpenCV
RUN apt-get update \
    && apt-get install -y --no-install-recommends libzbar0 libgl1 libglib2.0-0t64 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV APP_ENV=production PYTHONUNBUFFERED=1
EXPOSE 8000

# 單一 worker：避免 OCR 模型重複載入，並避免資料庫初始化互相競爭
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "4", "--timeout", "120", "run:app"]
