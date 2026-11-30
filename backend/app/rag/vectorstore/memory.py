"""内存向量后端（默认，零依赖回退）。

它是**基准实现**，也是其他后端的语义参照：
`tests/test_vector_store.py` 用同一组用例跑所有后端，确保它们行为一致。

注意：内存后端**不是**简单的"假装有向量库"。它真实实现了过滤下推
（`_matches()`），这样下推逻辑本身也被测试覆盖 —— 否则 pgvector 的下推
一旦写错，只有在生产环境才会被发现。
"""

from __future__ import annotations

from typing import Any

from app.core.logging import get_logger
from app.rag.vectorstore.base import (
    SearchFilters,
    SearchHit,
    VectorRecord,
    cosine,
    record_hash,
)

logger = get_logger(__name__)


class MemoryVectorStore:
    """进程内向量存储。"""

    name = "memory"

    def __init__(self) -> None:
        self._records: dict[str, VectorRecord] = {}
        self._hashes: dict[str, str] = {}

    # ---------- 写入 ----------
    def upsert(self, records: list[VectorRecord]) -> int:
        written = 0
        for r in records:
            h = record_hash(r)
            if self._hashes.get(r.id) == h:
                continue  # 内容未变，跳过
            self._records[r.id] = r
            self._hashes[r.id] = h
            written += 1
        if written:
            logger.info("memory_vector_upsert", written=written, total=len(self._records))
        return written

    def delete(self, ids: list[str]) -> int:
        n = 0
        for i in ids:
            if self._records.pop(i, None) is not None:
                self._hashes.pop(i, None)
                n += 1
        return n

    def clear(self) -> None:
        self._records.clear()
        self._hashes.clear()

    # ---------- 检索 ----------
    def search(
        self,
        vector: list[float],
        *,
        top_k: int,
        filters: SearchFilters | None = None,
    ) -> list[SearchHit]:
        cands = [r for r in self._records.values() if self._matches(r, filters)]
        scored = [(r, cosine(vector, r.vector)) for r in cands]
        scored.sort(key=lambda x: x[1], reverse=True)
        return [SearchHit(id=r.id, score=round(s, 6), meta=r.to_meta()) for r, s in scored[:top_k]]

    @staticmethod
    def _matches(r: VectorRecord, filters: SearchFilters | None) -> bool:
        """过滤下推 —— 与 Python 权威过滤语义保持一致。

        每条规则写成"不匹配则返回 False"，最后统一返回 True。
        """
        if filters is None:
            return True
        if filters.domains and r.domain not in filters.domains:
            return False
        if filters.allowed_access_levels and r.access_level not in filters.allowed_access_levels:
            return False
        if filters.allowed_statuses and r.status not in filters.allowed_statuses:
            return False
        if filters.exclude_deprecated and r.status == "deprecated":
            return False
        if filters.effective_lte and r.effective_date and r.effective_date > filters.effective_lte:
            return False
        if filters.expiry_gte and r.expiry_date and r.expiry_date < filters.expiry_gte:
            return False
        if (
            filters.next_review_gte
            and r.next_review_date
            and r.next_review_date < filters.next_review_gte
        ):
            return False
        # population 为空表示"适用于所有人群"（与权威过滤一致），
        # 不能因为列表为空就排除 —— 那会漏召回。
        return not (filters.population and r.population and filters.population not in r.population)

    # ---------- 状态 ----------
    def health(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "available": True,
            "degraded": False,
            "count": len(self._records),
            "detail": "进程内向量存储（零依赖回退）",
        }

    def count(self) -> int:
        return len(self._records)
