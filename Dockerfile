# ---- 运行时镜像（docker compose 的 api 服务使用此目标）----
FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码、随附样例与脚本
COPY app ./app
COPY samples ./samples
COPY scripts ./scripts

RUN mkdir -p /app/data

ENV RECOVERY_DATA_DIR=/app/data \
    SAMPLES_DIR=/app/samples

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=8s --retries=6 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

# 服务启动命令；/docs 即 FastAPI 自动生成的 Swagger 交互文档
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

# ---- 自测镜像（docker compose --profile test run --rm selftest 使用）----
FROM runtime AS test

# TestClient 需要 httpx（运行时镜像不含）
COPY requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt

CMD ["python", "scripts/selftest.py"]
