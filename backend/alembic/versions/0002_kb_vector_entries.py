"""pgvector 向量表

为知识条目的向量检索提供持久化存储（`DR_VECTOR_STORE=pgvector`）。

**条件执行**：只有 PostgreSQL 方言才建表，且 `CREATE EXTENSION vector`
失败时**不阻断迁移** —— 扩展装不上不应该让整个 schema 迁移失败。
向量库不可用时检索会退回内存索引，功能不缺失。

为什么用 Alembic 而不是让 pgvector 后端自己建表：
schema 必须只有**一个**来源。自建表会让 `autogenerate` 检测不到漂移，
和 §11 解决的 `create_all` 问题是同一类。

Revision ID: 0002_kb_vector_entries
Revises: 0001_baseline
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_kb_vector_entries"
down_revision: str | None = "0001_baseline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "kb_vector_entries"


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _has_pgvector() -> bool:
    """pgvector 扩展是否可用。"""
    if not _is_postgres():
        return False
    try:
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    except Exception:
        # 扩展装不上（权限不足 / 包未安装）—— 不阻断迁移
        return False
    return True


def upgrade() -> None:
    if not _has_pgvector():
        # SQLite / 无 pgvector 扩展的 PG：跳过向量表
        # 检索退回内存索引（app.rag.vectorstore.factory 的降级路径）
        return

    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {TABLE} (
            entry_id VARCHAR(64) PRIMARY KEY,
            domain VARCHAR(8) NOT NULL,
            title VARCHAR(512) NOT NULL,
            content TEXT NOT NULL,
            version VARCHAR(64) NOT NULL,
            status VARCHAR(16) NOT NULL,
            access_level VARCHAR(32) NOT NULL,
            effective_date VARCHAR(32),
            expiry_date VARCHAR(32),
            next_review_date VARCHAR(32),
            population TEXT[] NOT NULL DEFAULT '{{}}',
            tags TEXT[] NOT NULL DEFAULT '{{}}',
            content_hash VARCHAR(64) NOT NULL,
            embedding vector(1024) NOT NULL
        )
        """
    )

    # 标量过滤下推的索引（与 app/rag/vectorstore/pgvector.py 的 WHERE 条件对应）
    op.execute(f"CREATE INDEX IF NOT EXISTS ix_kb_vector_domain ON {TABLE} (domain)")
    op.execute(f"CREATE INDEX IF NOT EXISTS ix_kb_vector_status ON {TABLE} (status)")
    op.execute(f"CREATE INDEX IF NOT EXISTS ix_kb_vector_access ON {TABLE} (access_level)")
    op.execute(
        f"CREATE INDEX IF NOT EXISTS ix_kb_vector_next_review ON {TABLE} (next_review_date)"
    )
    # HNSW 索引：余弦距离，支撑 ORDER BY embedding <=> ?
    op.execute(
        f"CREATE INDEX IF NOT EXISTS ix_kb_vector_embedding_hnsw "
        f"ON {TABLE} USING hnsw (embedding vector_cosine_ops)"
    )


def downgrade() -> None:
    if not _is_postgres():
        return
    op.execute(f"DROP TABLE IF EXISTS {TABLE}")
