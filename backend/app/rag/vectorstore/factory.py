"""向量存储工厂：按配置选后端，不可用时**确定性降级**到内存。

降级原则（与本项目其他"无 GPU / 无 LLM"降级一致）：
**功能不缺失，能力如实上报。** 选 pgvector 但连不上库时，
检索仍然工作（走内存索引），但 `health()` 必须报 `degraded=true`
并说明实际生效的后端是 memory —— 不能让运维以为在用 pgvector。
"""

from __future__ import annotations

from typing import Any

from app.core.config import settings
from app.core.logging import get_logger
from app.rag.vectorstore.base import SearchFilters, SearchHit, VectorRecord, VectorStore

logger = get_logger(__name__)

#: 当前生效的向量存储（进程级单例）
_store: VectorStore | None = None
_requested_backend: str = "memory"
_degraded_reason: str | None = None


def _build_store(backend: str) -> tuple[VectorStore, str | None]:
    """构造后端。返回 (store, 降级原因)。"""
    backend = (backend or "memory").lower()

    if backend == "memory":
        from app.rag.vectorstore.memory import MemoryVectorStore

        return MemoryVectorStore(), None

    if backend == "pgvector":
        try:
            from app.core.db import SessionLocal
            from app.rag.vectorstore.pgvector import PgVectorStore

            store = PgVectorStore(SessionLocal, dim=settings.vector_dim)
            h = store.health()
            if h["available"]:
                return store, None
            return _fallback(f"pgvector 不可用: {h.get('detail')}")
        except Exception as exc:
            return _fallback(f"pgvector 初始化失败: {exc}")

    if backend == "milvus":
        try:
            from app.rag.vectorstore.milvus import MilvusStore

            store = MilvusStore(
                url=settings.milvus_url,
                dim=settings.vector_dim,
                token=settings.milvus_token,
            )
            h = store.health()
            if h["available"]:
                return store, None
            return _fallback(f"Milvus 不可用: {h.get('detail')}")
        except Exception as exc:
            return _fallback(f"Milvus 初始化失败: {exc}")

    return _fallback(f"未知后端 {backend!r}")


def _fallback(reason: str) -> tuple[VectorStore, str]:
    from app.rag.vectorstore.memory import MemoryVectorStore

    logger.warning("vector_store_degraded", reason=reason, fallback="memory")
    return MemoryVectorStore(), reason


def get_store() -> VectorStore:
    """获取当前生效的向量存储（惰性构造）。"""
    global _store, _requested_backend, _degraded_reason
    if _store is None:
        _requested_backend = settings.vector_store
        _store, _degraded_reason = _build_store(settings.vector_store)
        logger.info(
            "vector_store_ready",
            requested=_requested_backend,
            effective=_store.name,
            degraded=_degraded_reason is not None,
        )
    return _store


def reset_store() -> None:
    """重置后端（配置变更或测试用）。"""
    global _store, _requested_backend, _degraded_reason
    _store = None
    _requested_backend = "memory"
    _degraded_reason = None


def store_health() -> dict[str, Any]:
    """向量存储健康状态（如实上报实际生效的后端）。"""
    store = get_store()
    info = store.health()
    info["requested_backend"] = _requested_backend
    info["effective_backend"] = store.name
    info["degraded_reason"] = _degraded_reason
    info["configured_backend"] = settings.vector_store
    info["vector_dim"] = settings.vector_dim
    # 降级判定：请求的后端与实际生效的后端不一致 —— 必须报降级。
    # 后端自身的 health() 也可能报 degraded（比如运行中途掉线）。
    fell_back = _degraded_reason is not None or _requested_backend != store.name
    info["degraded"] = bool(info.get("degraded")) or fell_back
    return info


def sync_to_store(records: list[VectorRecord], *, prune: bool = False) -> dict[str, Any]:
    """把条目同步到向量存储。

    `prune=True` 时会删除向量库中不在 `records` 里的条目
    （条目被废弃/删除后要从索引里清掉）。
    """
    store = get_store()
    written = store.upsert(records)

    removed = 0
    if prune:
        keep = {r.id for r in records}
        existing = _existing_ids(store)
        stale = [i for i in existing if i not in keep]
        if stale:
            removed = store.delete(stale)

    return {
        "backend": store.name,
        "written": written,
        "removed": removed,
        "total": store.count(),
    }


def _existing_ids(store: VectorStore) -> list[str]:
    """列出向量库里已有的 id（用于 prune）。

    各后端暴露方式不同，这里用 duck typing 探测；
    探测不到就返回空列表（跳过 prune，不影响正确性 —— 只是留了垃圾）。
    """
    if hasattr(store, "_records"):
        return list(store._records.keys())
    if hasattr(store, "_client"):
        try:
            client = store._client
            rows = client.query(
                collection_name="kb_entries",
                filter="id != ''",
                output_fields=["id"],
                limit=16384,
            )
            return [str(r["id"]) for r in rows]
        except Exception:
            return []
    return []


__all__ = [
    "SearchFilters",
    "SearchHit",
    "VectorRecord",
    "VectorStore",
    "get_store",
    "reset_store",
    "store_health",
    "sync_to_store",
]
