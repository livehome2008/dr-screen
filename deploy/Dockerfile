FROM python:3.11-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

RUN apt-get update && apt-get install -y --no-install-recommends \
      curl libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# ---------- 依赖层 ----------
COPY backend/pyproject.toml ./backend/pyproject.toml
COPY backend/app ./backend/app
RUN pip install --upgrade pip \
    && pip install "./backend[dev,storage]"

# ---------- 代码层 ----------
COPY backend ./backend
COPY knowledge ./knowledge
COPY deploy ./deploy

ENV PYTHONPATH=/app/backend
ENV DR_ENV=docker
ENV DR_STORAGE_ROOT=/app/data

WORKDIR /app/backend

# 知识语料在构建期生成（幂等）；数据库 schema **不在**这里迁移 ——
# 迁移必须在容器启动时对着真实数据库执行，不能固化的构建期。
RUN python -m app.seed.knowledge_seed

# 迁移脚本必须在镜像里（Alembic 运行时需要 alembic.ini + alembic/versions/）
RUN test -f alembic.ini && test -d alembic/versions

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/v1/health || exit 1

# entrypoint：先跑迁移，再拉起服务。
# 迁移失败必须让容器启动失败 —— schema 不对的服务比不启动的服务危险得多。
ENTRYPOINT ["/app/deploy/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
