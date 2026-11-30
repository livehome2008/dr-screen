"""向量存储层（可插拔后端）。

- `memory`：进程内，零依赖回退（默认）
- `pgvector`：PostgreSQL + pgvector 扩展
- `milvus`：Milvus 2.x

**过滤的权威始终在 Python 侧**（`app.rag.store.KnowledgeIndex._filter`）。
向量库侧的过滤下推只影响召回量，不影响最终可见性 ——
见 `app/rag/vectorstore/base.py` 的模块说明。
"""

from app.rag.vectorstore.base import (
    SearchFilters,
    SearchHit,
    VectorRecord,
    VectorStore,
    cosine,
    normalize,
    record_hash,
)
from app.rag.vectorstore.factory import (
    get_store,
    reset_store,
    store_health,
    sync_to_store,
)

__all__ = [
    "SearchFilters",
    "SearchHit",
    "VectorRecord",
    "VectorStore",
    "cosine",
    "get_store",
    "normalize",
    "record_hash",
    "reset_store",
    "store_health",
    "sync_to_store",
]
