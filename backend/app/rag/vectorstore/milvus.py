"""Milvus 2.x 后端。

选它的理由（相对 pgvector）：知识库规模到**十万级以上**、或需要独立扩容时，
Milvus 的分布式 ANN 更有优势。

依赖 `pymilvus`。支持三种部署形态，用同一套 URL 配置：

- standalone：`http://localhost:19530`
- Milvus Lite（本地嵌入式）：`./milvus_lite.db`
- cluster（Zilliz Cloud 等）：`https://...`

**过滤下推是优化，不是信任。** Milvus 的标量过滤表达式由本层生成，
但返回结果仍会被 Python 侧再过滤一次 —— 表达式写错只会影响召回，
不会让过期条目成为报告依据。
"""

from __future__ import annotations

import json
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

#: 集合名（Milvus 是 schema-less 的，不需要迁移脚本）
COLLECTION = "kb_entries"

#: `query` 的返回上限（Milvus 单次 query 的 limit 上限）
_QUERY_LIMIT = 16384

#: 维度校验的别名（便于在模块内引用）
_check_dimensions = check_dimensions


def _pymilvus_available() -> bool:
    try:
        import pymilvus  # type: ignore # noqa: F401

        return True
    except Exception:
        return False


class MilvusStore:
    """Milvus 后端。"""

    name = "milvus"

    def __init__(self, url: str, dim: int = 1024, token: str | None = None) -> None:
        self._url = url
        self._dim = dim
        self._token = token
        self._client = None
        self._available: bool | None = None
        self._error: str | None = None

    # ---------- 连接 ----------
    def _connect(self):
        if self._client is not None:
            return self._client
        try:
            from pymilvus import MilvusClient  # type: ignore

            kwargs: dict[str, Any] = {"uri": self._url}
            if self._token:
                kwargs["token"] = self._token
            self._client = MilvusClient(**kwargs)
            self._available = True
        except Exception as exc:
            self._available = False
            self._error = str(exc)
            logger.warning("milvus_unavailable", error=self._error)
        return self._client

    def _check(self) -> bool:
        if self._available is not None:
            return self._available
        client = self._connect()
        if client is None:
            return False
        try:
            client.list_collections()
        except Exception as exc:
            self._available = False
            self._error = str(exc)
            return False
        return True

    def _ensure_collection(self, client) -> None:
        """集合不存在就建（幂等）。"""
        try:
            if client.has_collection(COLLECTION):
                return
        except Exception:
            pass
        client.create_collection(
            collection_name=COLLECTION,
            dimension=self._dim,
            id_type="string",
            max_length=64,
            metric_type="COSINE",
            auto_id=False,
            enable_dynamic_field=True,
        )
        logger.info("milvus_collection_created", collection=COLLECTION, dim=self._dim)

    # ---------- 写入 ----------
    def upsert(self, records: list[VectorRecord]) -> int:
        if not self._check():
            return 0
        client = self._connect()
        if client is None:
            return 0
        # 写入前校验维度 —— Milvus 集合是按维度建的，维度错了会建出
        # 一个维度错误的集合，之后所有查询都静默返回空结果。
        _check_dimensions(records, self._dim)
        try:
            self._ensure_collection(client)
            rows = [self._to_row(r) for r in records]
            if rows:
                client.upsert(collection_name=COLLECTION, data=rows)
                # **必须 flush** —— Milvus 的写入是异步的（先进 growing
                # segment），不 flush 的话紧接着的 search **查不到刚写的
                # 数据**。实测：upsert 后立刻 search 返回空，flush 后才
                # 能查到。
                # 这不只是测试问题 —— 生产上"发布知识条目 -> 立刻检索"
                # 也会查不到，用户会以为条目没发布成功。
                client.flush(collection_name=COLLECTION)
        except Exception as exc:
            logger.warning("milvus_upsert_failed", error=str(exc))
            return 0
        logger.info("milvus_upsert", written=len(records))
        return len(records)

    def delete(self, ids: list[str]) -> int:
        if not self._check() or not ids:
            return 0
        client = self._connect()
        if client is None:
            return 0
        try:
            client.delete(collection_name=COLLECTION, ids=list(ids))
            # 同 upsert —— 删除也是异步的，不 flush 的话被删的条目
            # 仍会被检索到（"已删除的指南还在报告里出现"是严重问题）。
            client.flush(collection_name=COLLECTION)
        except Exception as exc:
            logger.warning("milvus_delete_failed", error=str(exc))
            return 0
        return len(ids)

    @staticmethod
    def _to_row(r: VectorRecord) -> dict[str, Any]:
        """转成 Milvus 行。

        `population` 存成 JSON 字符串 —— Milvus 的动态字段不支持数组类型，
        过滤时用 `like` 匹配（见 `_build_filter`）。
        """
        return {
            "id": r.id,
            "vector": list(r.vector),
            "domain": r.domain,
            "title": r.title,
            "content": r.content,
            "version": r.version,
            "status": r.status,
            "access_level": r.access_level,
            "effective_date": r.effective_date or "",
            "expiry_date": r.expiry_date or "",
            "next_review_date": r.next_review_date or "",
            "population": json.dumps(r.population, ensure_ascii=False),
            "tags": json.dumps(r.tags, ensure_ascii=False),
            "content_hash": record_hash(r),
        }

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
        client = self._connect()
        if client is None:
            return []
        expr = self._build_filter(filters)
        try:
            results = client.search(
                collection_name=COLLECTION,
                data=[vector],
                limit=top_k,
                output_fields=["domain", "status", "access_level"],
                filter=expr or "",
            )
        except Exception as exc:
            logger.warning("milvus_search_failed", error=str(exc))
            return []

        hits: list[SearchHit] = []
        for group in results or []:
            for hit in group:
                hits.append(
                    SearchHit(
                        id=str(hit.get("id")),
                        score=round(float(hit.get("distance", 0.0)), 6),
                        meta=hit.get("entity", {}) or {},
                    )
                )
        return hits

    @staticmethod
    def _build_filter(filters: SearchFilters | None) -> str:
        """生成 Milvus 布尔表达式。

        同样只是优化 —— 表达式写错只影响召回量。
        """
        if filters is None:
            return ""
        clauses: list[str] = []
        if filters.domains:
            vals = ", ".join(f'"{d}"' for d in filters.domains)
            clauses.append(f"domain in [{vals}]")
        if filters.allowed_access_levels:
            vals = ", ".join(f'"{a}"' for a in sorted(filters.allowed_access_levels))
            clauses.append(f"access_level in [{vals}]")
        if filters.allowed_statuses:
            vals = ", ".join(f'"{s}"' for s in sorted(filters.allowed_statuses))
            clauses.append(f"status in [{vals}]")
        if filters.exclude_deprecated:
            clauses.append('status != "deprecated"')
        if filters.effective_lte:
            clauses.append(f'(effective_date == "" or effective_date <= "{filters.effective_lte}")')
        if filters.expiry_gte:
            clauses.append(f'(expiry_date == "" or expiry_date >= "{filters.expiry_gte}")')
        if filters.next_review_gte:
            clauses.append(
                f'(next_review_date == "" or next_review_date >= "{filters.next_review_gte}")'
            )
        if filters.population:
            # population 为空表示"适用于所有人群"（与权威过滤一致）
            safe = filters.population.replace('"', '\\"')
            clauses.append(f'(population == "" or population like "%{safe}%")')

        return " and ".join(clauses)

    # ---------- 状态 ----------
    def health(self) -> dict[str, Any]:
        available = self._check()
        return {
            "backend": self.name,
            "available": available,
            "degraded": not available,
            "count": self.count() if available else 0,
            "detail": self._error or f"Milvus @ {self._url}",
        }

    def count(self) -> int:
        """集合里的条目数。

        **不能用 `get_collection_stats()` 的 `row_count`** ——
        实测（Milvus 2.4.13）：集合刚写完 6 条数据，
        `get_collection_stats` 仍返回 `row_count: 0`。
        那个值是 segment 的**已刷盘行数**，不是逻辑行数，
        刚写入的数据还在内存 segment 里没落盘。

        用 `query` 数才准（能立刻看到刚写的数据）。
        `query` 有返回上限，所以用 limit 上限 + 计数作为近似。
        """
        if not self._check():
            return 0
        client = self._connect()
        if client is None:
            return 0
        try:
            rows = client.query(
                collection_name=COLLECTION,
                filter="id != ''",
                output_fields=["id"],
                limit=_QUERY_LIMIT,
            )
            return len(rows)
        except Exception:
            # 集合还不存在时 query 会抛错 —— 回退到 stats
            try:
                stats = client.get_collection_stats(collection_name=COLLECTION)
                return int(stats.get("row_count", 0))
            except Exception:
                return 0
