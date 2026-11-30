"""向量存储抽象层。

为什么要有这一层：
`KnowledgeIndex` 原本把向量和元数据都放在内存里。知识库上千条时
内存检索尚可，但**生产上向量库是必需的**（百万级条目、需要持久化、
需要多副本共享）。把向量库接进来时，最容易犯的错是**把过滤逻辑也搬进向量库** ——
于是"过期条目不得作为报告依据"这条硬约束就变成了"向量库那边的过滤条件写对了没有"，
一个数据库侧的疏忽就会让过期指南原文成为报告依据。

所以本层的分工是明确的：

- **向量库只负责相似度检索**（ANN / 余弦相似度），返回 (id, score)
- **过滤的权威始终在 Python 侧**（`app.rag.store.KnowledgeIndex._filter`）
- 向量库侧可以**下推**过滤条件做性能优化，但那是**优化，不是信任**

因此 `VectorStore.search()` 的返回值**必须**再经过一次 Python 侧过滤，
下推只影响召回量，不影响最终结果。`tests/test_vector_store.py` 里
`test_pushed_filters_cannot_leak` 固化了这一点。

后端选择（`DR_VECTOR_STORE`）：

| 取值 | 后端 | 依赖 |
|---|---|---|
| `memory` | 进程内（默认） | 无 |
| `pgvector` | PostgreSQL + pgvector | `pgvector` 扩展 |
| `milvus` | Milvus 2.x（standalone / Lite / cluster） | `pymilvus` |

无论选哪个，**不可用时都自动降级到 `memory`**，并在 `health()` 里如实上报
实际生效的后端 —— 不能让健康检查显示 pgvector、实际跑的是内存检索。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.core.logging import get_logger

logger = get_logger(__name__)

#: 向量维度：与 `settings.embedding_model`（BAAI/bge-m3）一致
DEFAULT_DIM = 1024


@dataclass
class VectorRecord:
    """一条可向量化的知识条目。"""

    id: str
    domain: str
    title: str
    content: str
    version: str
    status: str = "active"
    access_level: str = "staff"
    effective_date: str | None = None
    expiry_date: str | None = None
    next_review_date: str | None = None
    population: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    vector: list[float] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_meta(self) -> dict[str, Any]:
        """可序列化到向量库标量字段的元数据。"""
        return {
            "domain": self.domain,
            "title": self.title,
            "version": self.version,
            "status": self.status,
            "access_level": self.access_level,
            "effective_date": self.effective_date,
            "expiry_date": self.expiry_date,
            "next_review_date": self.next_review_date,
            "population": list(self.population),
            "tags": list(self.tags),
        }


@dataclass
class SearchFilters:
    """检索过滤条件。

    这些条件是**元数据硬过滤**（PRD §8.5 细节 3）—— 必须先于语义排序生效。
    向量库侧可以下推其中一部分做性能优化，但 Python 侧会**再过滤一次**。
    """

    domains: list[str] | None = None
    #: 允许的 access_level 集合（已按角色展开）
    allowed_access_levels: set[str] = field(default_factory=set)
    population: str | None = None
    exclude_deprecated: bool = True
    #: 生效日期下界（含）
    effective_lte: str | None = None
    #: 失效日期下界（含）
    expiry_gte: str | None = None
    #: 复审到期日下界（含）—— 逾期条目必须排除
    next_review_gte: str | None = None
    #: 只返回这些状态
    allowed_statuses: set[str] = field(default_factory=lambda: {"active", "review"})

    def is_empty(self) -> bool:
        return not (
            self.domains
            or self.allowed_access_levels
            or self.population
            or self.expiry_gte
            or self.next_review_gte
            or self.effective_lte
            or self.exclude_deprecated
        )


@dataclass
class SearchHit:
    """检索命中。"""

    id: str
    score: float
    meta: dict[str, Any] = field(default_factory=dict)


class VectorStore(Protocol):
    """向量存储协议。

    实现必须满足：

    1. `search()` 返回的 id 集合**是候选集**，调用方会再过滤一次
    2. 过滤条件**不得**决定最终可见性 —— 它只是性能优化
    3. `health()` 如实上报实际可用性
    """

    name: str

    def upsert(self, records: list[VectorRecord]) -> int: ...

    def delete(self, ids: list[str]) -> int: ...

    def search(
        self,
        vector: list[float],
        *,
        top_k: int,
        filters: SearchFilters | None = None,
    ) -> list[SearchHit]: ...

    def health(self) -> dict[str, Any]: ...

    def count(self) -> int: ...


# ---------- 工具 ----------


def record_hash(record: VectorRecord) -> str:
    """条目内容哈希（用于增量同步时判断是否需要更新）。"""
    payload = json.dumps(
        {
            "id": record.id,
            "domain": record.domain,
            "title": record.title,
            "content": record.content,
            "version": record.version,
            "status": record.status,
            "access_level": record.access_level,
            "effective_date": record.effective_date,
            "expiry_date": record.expiry_date,
            "next_review_date": record.next_review_date,
            "population": record.population,
            "tags": record.tags,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def cosine(a: list[float], b: list[float]) -> float:
    """余弦相似度。维度不等时按较短的对齐（与旧实现一致）。"""
    if not a or not b:
        return 0.0
    n = min(len(a), len(b))
    dot = sum(a[i] * b[i] for i in range(n))
    na = math.sqrt(sum(x * x for x in a[:n]))
    nb = math.sqrt(sum(y * y for y in b[:n]))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


class DimensionMismatchError(ValueError):
    """向量维度与后端 schema 不匹配。"""


def check_dimensions(records: list[VectorRecord], expected: int) -> None:
    """校验所有记录的向量维度。

    **必须提前失败**：pgvector 的报错是
    `expected 1024 dimensions, not 8` —— 看不出是哪个环节出的问题，
    很容易被误判成"数据库装错了"。这里提前失败并指明真正的成因：
    `DR_VECTOR_DIM` 与嵌入模型输出维度不一致。

    维度不一致有两种成因：

    1. `DR_VECTOR_DIM` 配错了（没跟着 embedding 模型改）
    2. 嵌入模型没装上，走的是 TF-IDF 回退 —— 回退必须产出固定维度，
       否则同样会撞上这个错
    """
    bad = [(r.id, len(r.vector)) for r in records if len(r.vector) != expected]
    if not bad:
        return
    sample = ", ".join(f"{rid}({dim}维)" for rid, dim in bad[:5])
    raise DimensionMismatchError(
        f"向量维度不匹配：期望 {expected} 维，实际有 {len(bad)} 条不符（{sample}）。"
        f"请检查 DR_VECTOR_DIM 是否与 embedding 模型（settings.embedding_model）"
        f"的输出维度一致；若嵌入模型未安装，TF-IDF 回退也应产出固定 {expected} 维。"
    )
