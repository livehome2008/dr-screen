#!/bin/bash
# 初始化 pgvector 扩展（PostgreSQL 首次启动时执行）。
#
# **失败不阻断启动**：pgvector 装不上时，PostgreSQL 仍要能起来 ——
# 向量检索会自动退回内存实现（app/rag/vectorstore/factory 的降级路径），
# 并在 /api/v1/kb/vector-store 里如实上报 degraded=true。
# 业务功能不受影响。
#
# 装了 pgvector 之后还需要：
#   python -m app.migrate upgrade head   # 建 kb_vector_entries 表
#   python -m app.rag.vectors sync        # 把知识库灌进向量表

set -u

echo "[init-pgvector] 尝试安装 pgvector 扩展…"

if psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  <<-'EOSQL'
	CREATE EXTENSION IF NOT EXISTS vector;
EOSQL
then
  echo "[init-pgvector] pgvector 扩展已就绪。"
else
  echo "[init-pgvector] 警告：pgvector 扩展安装失败（镜像可能不含该扩展）。"
  echo "[init-pgvector] 向量检索将退回内存实现，功能不缺失。"
  echo "[init-pgvector] 如需启用，请使用带 pgvector 的 PostgreSQL 镜像，例如："
  echo "[init-pgvector]   pgvector/pgvector:pg16"
fi
