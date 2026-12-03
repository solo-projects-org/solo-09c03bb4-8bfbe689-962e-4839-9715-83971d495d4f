FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装依赖以利用层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 再拷应用（含 app/data 下的跳题规则与匿名答卷样例）
COPY app ./app

RUN mkdir -p /data

ENV HEATING_DB_PATH=/data/heating.db \
    AUTO_SEED=1 \
    ALLOW_RESET=1 \
    HEATING_DATA_DIR=/app/app/data

EXPOSE 8000

# 容器内健康检查不依赖 curl，直接用标准库探测 /health
HEALTHCHECK --interval=5s --timeout=5s --start-period=8s --retries=20 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
