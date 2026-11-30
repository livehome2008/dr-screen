"""PostgreSQL + pgvector 后端。

选它的理由（相对 Milvus）：知识库与业务数据同库 → **过滤下推可以走 SQL**，
而且没有额外的服务需要运维。知识条目通常在万级以内，pgvector 的 HNSW 索引
在这个量级上完全够用。

前提：数据库需要 `CREATE EXTENSION vector`。
迁移脚本 `alembic/versions/0002_*.py` 会**条件执行** ——
SQLite 上跳过、PG 上尝试创建扩展。这样本地 SQLite 开发不受影响。

**过滤下推是优化，不是信任。** 返回结果仍会被 Python 侧再过滤一次
（见 `app.rag.store.KnowledgeIndex._filter`），所以即使这里的 WHERE 写漏了，
过期条目也不会成为报告依据 —— 只会召回变多、召回不足。
"""

from __future__ import annotations

from typing import Any

from app.core.logging import get_logger
from app.rag.vectorstore.base import (
    SearchFilters,
    SearchHit,
    VectorRecord,
    check_dimensions,
    record_hash,
)

logger = get_logger(__name__)

#: 向量表名（与迁移脚本一致）
TABLE = "kb_vector_entries"

#: 维度校验的别名（便于在模块内引用）
_check_dimensions = check_dimensions


def _pgvector_available() -> bool:
    try:
        from pgvector.sqlalchemy import Vector  # type: ignore # noqa: F401

        return True
    except Exception:
        return False


class PgVectorStore:
    """pgvector 后端。

    `sessionmaker` 由调用方注入 —— 这里不自己建引擎，
    避免和 `app.core.db` 的连接池重复管理。
    """

    name = "pgvector"

    def __init__(self, session_factory, dim: int = 1024) -> None:
        self._session_factory = session_factory
        self._dim = dim
        self._available: bool | None = None
        self._error: str | None = None

    # ---------- 可用性 ----------
    def _check(self) -> bool:
        if self._available is not None:
            return self._available
        try:
            from sqlalchemy import text

            with self._session_factory() as db:
                db.execute(text(f"SELECT 1 FROM {TABLE} LIMIT 1"))
            self._available = True
        except Exception as exc:
            self._available = False
            self._error = str(exc)
            logger.warning("pgvector_unavailable", error=self._error)
        return self._available

    # ---------- 写入 ----------
    def upsert(self, records: list[VectorRecord]) -> int:
        if not self._check():
            return 0
        from sqlalchemy import text

        # 写入前先校验维度 —— pgvector 的报错是
        # "expected 1024 dimensions, not 8"，看不出是哪个环节出的问题。
        # 这里提前失败，并明确指出是 DR_VECTOR_DIM 与嵌入模型不匹配。
        _check_dimensions(records, self._dim)

        written = 0
        with self._session_factory() as db:
            for r in records:
                vec = _pg_literal(r.vector)
                result = db.execute(
                    text(
                        f"""
                        INSERT INTO {TABLE}
                            (entry_id, domain, title, content, version, status, access_level,
                             effective_date, expiry_date, next_review_date, population, tags,
                             content_hash, embedding)
                        VALUES (:eid, :domain, :title, :content, :version, :status, :access,
                                :eff, :exp, :nrd, :pop, :tags, :hash, CAST(:vec AS vector))
                        ON CONFLICT (entry_id) DO UPDATE SET
                            domain = EXCLUDED.domain,
                            title = EXCLUDED.title,
                            content = EXCLUDED.content,
                            version = EXCLUDED.version,
                            status = EXCLUDED.status,
                            access_level = EXCLUDED.access_level,
                            effective_date = EXCLUDED.effective_date,
                            expiry_date = EXCLUDED.expiry_date,
                            next_review_date = EXCLUDED.next_review_date,
                            population = EXCLUDED.population,
                            tags = EXCLUDED.tags,
                            content_hash = EXCLUDED.content_hash,
                            embedding = EXCLUDED.embedding
                        WHERE {TABLE}.content_hash IS DISTINCT FROM EXCLUDED.content_hash
                        """
                    ),
                    {
                        "eid": r.id,
                        "domain": r.domain,
                        "title": r.title,
                        "content": r.content,
                        "version": r.version,
                        "status": r.status,
                        "access": r.access_level,
                        "eff": r.effective_date,
                        "exp": r.expiry_date,
                        "nrd": r.next_review_date,
                        "pop": _pg_array(r.population),
                        "tags": _pg_array(r.tags),
                        "hash": record_hash(r),
                        "vec": vec,
                    },
                )
                # rowcount 反映**实际变更的行数**：ON CONFLICT 的
                # `WHERE content_hash IS DISTINCT FROM ...` 让未变更的行
                # 走"不更新"分支，rowcount 为 0。
                # 直接 `written += 1` 会把"尝试写入"谎报成"实际写入" ——
                # 调用方（sync_to_store）据此判断是否需要重建索引。
                written += result.rowcount or 0
            db.commit()
        logger.info("pgvector_upsert", written=written)
        return written

    def delete(self, ids: list[str]) -> int:
        if not self._check() or not ids:
            return 0
        from sqlalchemy import text

        with self._session_factory() as db:
            res = db.execute(
                text(f"DELETE FROM {TABLE} WHERE entry_id = ANY(:ids)"),
                {"ids": list(ids)},
            )
            db.commit()
            return res.rowcount or 0

    # ---------- 检索 ----------
    def search(
        self,
        vector: list[float],
        *,
        top_k: int,
        filters: SearchFilters | None = None,
    ) -> list[SearchHit]:
        if not self._check():
            return []
        from sqlalchemy import text

        where, params = self._build_where(filters)
        sql = f"""
            SELECT entry_id,
                   1 - (embedding <=> CAST(:vec AS vector)) AS score
            FROM {TABLE}
            {where}
            ORDER BY embedding <=> CAST(:vec AS vector)
            LIMIT :top_k
        """
        params["vec"] = _pg_literal(vector)
        params["top_k"] = top_k
        try:
            with self._session_factory() as db:
                rows = db.execute(text(sql), params).mappings().all()
        except Exception as exc:
            logger.warning("pgvector_search_failed", error=str(exc))
            return []

        return [SearchHit(id=r["entry_id"], score=round(float(r["score"]), 6)) for r in rows]

    @staticmethod
    def _build_where(filters: SearchFilters | None) -> tuple[str, dict[str, Any]]:
        """把过滤条件下推到 SQL。

        注意：这里即使写漏了也不会造成数据泄露（Python 侧会再过滤），
        但写漏会**减少召回** —— 所以条件要覆盖完整。
        """
        if filters is None:
            return "", {}
        clauses: list[str] = []
        params: dict[str, Any] = {}

        if filters.domains:
            clauses.append("domain = ANY(:domains)")
            params["domains"] = list(filters.domains)
        if filters.allowed_access_levels:
            clauses.append("access_level = ANY(:access_levels)")
            params["access_levels"] = sorted(filters.allowed_access_levels)
        if filters.allowed_statuses:
            clauses.append("status = ANY(:statuses)")
            params["statuses"] = sorted(filters.allowed_statuses)
        if filters.exclude_deprecated:
            clauses.append("status != 'deprecated'")
        if filters.effective_lte:
            clauses.append("(effective_date IS NULL OR effective_date <= :eff_lte)")
            params["eff_lte"] = filters.effective_lte
        if filters.expiry_gte:
            clauses.append("(expiry_date IS NULL OR expiry_date >= :exp_gte)")
            params["exp_gte"] = filters.expiry_gte
        if filters.next_review_gte:
            clauses.append("(next_review_date IS NULL OR next_review_date >= :nrd_gte)")
            params["nrd_gte"] = filters.next_review_gte
        if filters.population:
            # population 为空表示"适用于所有人群"（与权威过滤一致）
            clauses.append("(cardinality(population) = 0 OR population @> ARRAY[:pop]::text[])")
            params["pop"] = filters.population

        if not clauses:
            return "", params
        return "WHERE " + " AND ".join(clauses), params

    # ---------- 状态 ----------
    def health(self) -> dict[str, Any]:
        available = self._check()
        return {
            "backend": self.name,
            "available": available,
            "degraded": not available,
            "count": self.count() if available else 0,
            "detail": self._error or "PostgreSQL + pgvector",
        }

    def count(self) -> int:
        if not self._check():
            return 0
        from sqlalchemy import text

        try:
            with self._session_factory() as db:
                return db.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar() or 0
        except Exception:
            return 0


def _pg_literal(vector: list[float]) -> str:
    """把向量转成 pgvector 的字面量形式 `'[1,2,3]'`。

    用参数绑定传字符串再 CAST，比拼接更安全（避免注入）。
    """
    return "[" + ",".join(f"{float(x):.8g}" for x in vector) + "]"


def _pg_array(values: list[str]) -> str:
    """把字符串数组转成 PG 数组字面量。"""
    if not values:
        return "{}"
    escaped = [v.replace("\\", "\\\\").replace('"', '\\"') for v in values]
    return "{" + ",".join(f'"{v}"' for v in escaped) + "}"
