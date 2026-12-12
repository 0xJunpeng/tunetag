# syntax=docker/dockerfile:1

# ---------- 阶段 1：前端构建 ----------
# 镜像里只留 dist，不带 node_modules / 源码
FROM node:22-alpine AS web
WORKDIR /app/web
COPY web/package.json web/package-lock.json* ./
RUN npm ci --no-audit --no-fund || npm install --no-audit --no-fund
COPY web/ ./
RUN npm run build


# ---------- 阶段 2：Python 运行时 ----------
FROM python:3.13-slim AS runtime
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TUNETAG_DATA_DIR=/data \
    TUNETAG_HOST=0.0.0.0 \
    TUNETAG_PORT=8003

WORKDIR /app

# 不装额外系统包：Pillow / pycryptodome 在 slim 上直接走 wheel，
# 健康检查用 Python 标准库（镜像自带），避免 apt 受代理影响导致构建失败。

COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./
COPY --from=web /app/web/dist ./web/dist
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh \
 && useradd -u 10001 -m tunetag \
 && mkdir -p /data \
 && chown -R tunetag:tunetag /data /app

USER tunetag
VOLUME ["/data"]
EXPOSE 8003

# 健康检查：和 /api/health 保持一致，应用没起来时不会误判健康
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8003/api/health', timeout=4).status==200 else 1)"

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8003"]
