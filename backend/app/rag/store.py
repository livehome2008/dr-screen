"""知识索引：向量检索 + BM25 关键词检索 + RRF 融合 + 重排 + 上下文压缩。

实现要点（PRD §8.5 六个工程细节）：
1. 双通道入口：报告依据走规则模板查询，医生问答走自然语言检索
2. RRF 融合而非分数加权（量纲不同）
3. 元数据硬过滤先于语义排序（过期/无权限条目在检索阶段排除）
4. 上下文压缩：只留支撑句 + 条款号
5. 数值一致性校验（在 generator 层）
6. 生成降级链（在 generator 层）

向量库可插拔：
  - Milvus / pgvector（生产）
  - 内置 TF-IDF + 余弦相似度（本地零依赖回退）

**向量库只负责相似度检索，过滤的权威始终在本文件。**

这是本模块最重要的约束。接入外部向量库时最常见的错误是把
"过期条目不得作为报告依据"这类硬过滤也搬进向量库 —— 于是这条约束
变成了"向量库那边的过滤条件写对了没有"，一个数据库侧的疏忽就会让
过期指南原文成为报告依据。

所以这里的做法是：

1. `_filter()` 在 Python 侧算出**权威候选集**
2. 向量库侧可以**下推**过滤条件做性能优化（减少召回量）
3. 向量库返回的 id **再与权威候选集求交集** —— 下推写错只会让召回变少，
   绝不会让不该可见的条目变得可见

`tests/test_vector_store.py::test_pushed_filters_cannot_leak` 固化了第 3 步。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger
from app.rag.corpus import DOMAINS
from app.rag.vectorstore import SearchFilters, VectorRecord, get_store, store_health

logger = get_logger(__name__)

try:
    import jieba  # type: ignore

    jieba.setLogLevel(60)
except Exception:  # pragma: no cover
    jieba = None  # type: ignore


def tokenize(text: str) -> list[str]:
    """中文按字 + 2-gram，英文按词。"""
    en = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", text)]
    if jieba is not None:
        words = [w.strip() for w in jieba.lcut(text) if w.strip()]
    else:
        words = []
    cn = [ch for ch in text if "一" <= ch <= "鿿"]
    cn_bigrams = ["".join(cn[i : i + 2]) for i in range(len(cn) - 1)]
    return list(dict.fromkeys(en + words + cn + cn_bigrams))


@dataclass
class IndexedEntry:
    """索引中的知识条目。"""

    id: str
    domain: str
    title: str
    content: str
    clause_no: str | None
    section_path: str | None
    source_doc: str
    publisher: str | None
    version: str
    effective_date: str | None
    expiry_date: str | None
    evidence_level: str | None
    population: list[str] = field(default_factory=list)
    access_level: str = "staff"
    status: str = "active"
    tags: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    #: 下次复审到期日；到期未复核则该条目从检索中排除
    next_review_date: str | None = None
    tokens: list[str] = field(default_factory=list)
    tf: dict[str, int] = field(default_factory=dict)
    vector: list[float] = field(default_factory=list)

    @property
    def display_title(self) -> str:
        parts = [self.title]
        if self.clause_no:
            parts.append(f"§{self.clause_no}")
        return " ".join(parts)

    def to_citation(self, score: float = 0.0) -> dict[str, Any]:
        return {
            "entry_id": self.id,
            "title": self.display_title,
            "clause_no": self.clause_no,
            "source_doc": self.source_doc,
            "version": self.version,
            "effective_date": self.effective_date,
            "publisher": self.publisher,
            "domain": self.domain,
            "access_level": self.access_level,
            "score": round(float(score), 4),
        }


class KnowledgeIndex:
    """知识索引（内存版，支持持久化到 JSONL，生产可换 Milvus/pgvector）。"""

    def __invoke__(self) -> None:  # pragma: no cover
        raise NotImplementedError

    def __init__(self) -> None:
        self.entries: dict[str, IndexedEntry] = {}
        self._df: dict[str, int] = {}
        self._avg_len: float = 1.0
        self._idf_cache: dict[str, float] = {}
        self.index_hash: str = ""
        self._embedder = None
        self._embedder_failed = False
        #: 库存向量的维度（缓存探测结果，None = 未探测或维度不统一）
        self._vector_dim_cache: int | None = None

    # ---------- 构建 ----------
    def build(self, rows: list[dict[str, Any]]) -> None:
        self.entries.clear()
        for row in rows:
            e = IndexedEntry(
                id=str(row.get("id")),
                domain=row.get("domain", "K1"),
                title=row.get("title", ""),
                content=row.get("content", ""),
                clause_no=row.get("clause_no"),
                section_path=row.get("section_path"),
                source_doc=row.get("source_doc", ""),
                publisher=row.get("publisher"),
                version=row.get("version", "v1"),
                effective_date=row.get("effective_date"),
                expiry_date=row.get("expiry_date"),
                evidence_level=row.get("evidence_level"),
                population=list(row.get("population") or []),
                access_level=row.get("access_level", "staff"),
                status=row.get("status", "active"),
                tags=list(row.get("tags") or []),
                extra=dict(row.get("extra") or {}),
                next_review_date=row.get("next_review_date"),
            )
            text = f"{e.title}\n{e.content}\n{' '.join(e.tags)}"
            e.tokens = tokenize(text)
            e.tf = {}
            for t in e.tokens:
                e.tf[t] = e.tf.get(t, 0) + 1
            self.entries[e.id] = e

        self._df = {}
        for e in self.entries.values():
            for t in e.tf:
                self._df[t] = self._df.get(t, 0) + 1
        lens = [len(e.tokens) for e in self.entries.values()] or [1]
        self._avg_len = sum(lens) / len(lens)
        self._idf_cache = {
            t: math.log(1 + (len(self.entries) - df + 0.5) / (df + 0.5))
            for t, df in self._df.items()
        }
        self._embed_all()
        self._vector_dim_cache = None
        self.index_hash = self._compute_hash()
        self.sync_to_vector_store()
        logger.info("knowledge_index_built", entries=len(self.entries), hash=self.index_hash[:12])

    def sync_to_vector_store(self, *, prune: bool = True) -> dict[str, Any]:
        """把当前索引同步到向量存储。

        向量库缺失或不可用时**静默跳过**（不抛异常）——
        检索会退回内存向量，功能不缺失。
        """
        from app.rag.vectorstore import sync_to_store

        records = [
            VectorRecord(
                id=e.id,
                domain=e.domain,
                title=e.title,
                content=e.content,
                version=e.version,
                status=e.status,
                access_level=e.access_level,
                effective_date=e.effective_date,
                expiry_date=e.expiry_date,
                next_review_date=e.next_review_date,
                population=list(e.population),
                tags=list(e.tags),
                vector=list(e.vector),
            )
            for e in self.entries.values()
        ]
        try:
            result = sync_to_store(records, prune=prune)
            logger.info("vector_store_synced", **result)
            return result
        except Exception as exc:
            logger.warning("vector_store_sync_failed", error=str(exc))
            return {"backend": "unknown", "written": 0, "removed": 0, "total": 0, "error": str(exc)}

    def _compute_hash(self) -> str:
        h = hashlib.sha256()
        for eid in sorted(self.entries):
            e = self.entries[eid]
            h.update(f"{eid}|{e.content}|{e.version}|{e.effective_date}|{e.status}".encode())
        return h.hexdigest()

    # ---------- 向量化（可选） ----------
    def _load_embedder(self):
        if self._embedder is not None or self._embedder_failed:
            return self._embedder
        try:  # pragma: no cover - 需要模型下载
            from sentence_transformers import SentenceTransformer  # type: ignore

            self._embedder = SentenceTransformer(
                settings.embedding_model,
                device="cuda" if settings.device == "cuda" else "cpu",
            )
        except Exception as exc:
            logger.warning("embedder_unavailable_using_tfidf", error=str(exc))
            self._embedder_failed = True
            self._embedder = None
        return self._embedder

    def _embed(self, text: str) -> list[float]:
        model = self._load_embedder()
        if model is None:
            return self._tfidf_vector(text)
        try:  # pragma: no cover
            vec = model.encode([text], normalize_embeddings=True)[0]
            return [float(x) for x in vec]
        except Exception:
            return self._tfidf_vector(text)

    def _embed_all(self) -> None:
        model = self._load_embedder()
        if model is None:
            for e in self.entries.values():
                e.vector = self._tfidf_vector(f"{e.title} {e.content}")
            return
        try:  # pragma: no cover
            texts = [f"{e.title}\n{e.content}" for e in self.entries.values()]
            vecs = model.encode(texts, normalize_embeddings=True, batch_size=16)
            for e, v in zip(self.entries.values(), vecs, strict=False):
                e.vector = [float(x) for x in v]
        except Exception as exc:
            logger.warning("embed_batch_failed_using_tfidf", error=str(exc))
            for e in self.entries.values():
                e.vector = self._tfidf_vector(f"{e.title} {e.content}")

    def _tfidf_vector(self, text: str) -> list[float]:
        """TF-IDF 向量（嵌入模型缺失时的回退）。

        **必须固定维度** —— 否则写不进 pgvector / Milvus（它们的 schema
        声明了固定维度的向量列）。

        早期实现返回的是"稀疏列表"（只含出现过的词，长度随文本变化），
        这在纯内存检索里勉强能跑，但有两个致命问题：

        1. 维度不固定 → 写 pgvector 直接报 `expected 1024 dimensions, not 8`
        2. **位置式余弦是错的** —— 列表下标取决于词在本文中的出现顺序，
           两段文本的第 i 个元素根本不是同一个维度，相似度毫无意义

        所以这里改为**哈希分桶**（hashing trick）：把每个词映射到固定
        数量的桶里，同一个词永远落在同一个桶，维度固定且语义稳定。
        代价是有轻微的哈希碰撞 —— 对于"召回 + BM25 + 重排"的混合检索，
        这个代价可以接受；真正的语义能力要靠 sentence-transformers。
        """
        tokens = tokenize(text)
        tf: dict[str, int] = {}
        for t in tokens:
            tf[t] = tf.get(t, 0) + 1
        dim = settings.vector_dim
        vec = [0.0] * dim
        for t, c in tf.items():
            w = (1 + math.log(c)) * self._idf_cache.get(t, 0.0)
            vec[_hash_bucket(t, dim)] += w
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    @staticmethod
    def _cosine(a: list[float], b: list[float]) -> float:
        if not a or not b:
            return 0.0
        n = min(len(a), len(b))
        return sum(a[i] * b[i] for i in range(n)) / (
            math.sqrt(sum(x * x for x in a[:n])) * math.sqrt(sum(y * y for y in b[:n])) or 1.0
        )

    # ---------- 检索 ----------
    def _bm25(self, query: str, candidates: list[IndexedEntry]) -> list[tuple[str, float]]:
        q_tokens = tokenize(query)
        k1, b = 1.5, 0.75
        scores: list[tuple[str, float]] = []
        for e in candidates:
            score = 0.0
            for t in q_tokens:
                f = e.tf.get(t, 0)
                if not f:
                    continue
                idf = self._idf_cache.get(t, 0.0)
                dl = len(e.tokens) or 1
                score += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / self._avg_len))
            scores.append((e.id, score))
        scores.sort(key=lambda x: x[1], reverse=True)
        return scores

    def _vector_search(
        self, query: str, candidates: list[IndexedEntry], *, population: str | None = None
    ) -> list[tuple[str, float]]:
        """向量检索。

        优先走外部向量库（pgvector / Milvus）；不可用或未配置时走内存余弦。

        **安全约束**：无论走哪条路径，返回的 id 都必须落在 `candidates` 内。
        `candidates` 是 `_filter()` 算出的权威候选集 ——
        外部向量库下推的过滤条件只是优化，这里再做一次交集，
        保证下推写错时只会漏召回，不会泄露不可见条目。
        """
        qv = self._embed(query)
        allowed = {e.id for e in candidates}

        store = get_store()
        if store.name != "memory":
            # 查询向量的维度必须与库里存的一致，否则后端会直接报错
            # （"different vector dimensions 1024 and 7"）。
            # 这里提前判断并降级到内存检索 —— 检索仍然可用，只是
            # 语义召回变差，不会让整个 RAG 链路挂掉。
            stored_dim = self._stored_vector_dim()
            if stored_dim is not None and len(qv) != stored_dim:
                logger.warning(
                    "vector_dim_mismatch_fallback_to_memory",
                    query_dim=len(qv),
                    stored_dim=stored_dim,
                    backend=store.name,
                )
                qv = None
            else:
                filters = self._build_search_filters(candidates, population=population)
                try:
                    hits = store.search(qv, top_k=settings.vector_top_k, filters=filters)
                except Exception as exc:
                    logger.warning("vector_store_search_failed_fallback_to_memory", error=str(exc))
                    hits = []
                if hits:
                    # 关键：与权威候选集求交集
                    return [(h.id, h.score) for h in hits if h.id in allowed]

        if qv is None:
            qv = self._embed(query)
        scored = [(e.id, self._cosine(qv, e.vector)) for e in candidates]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored

    def _stored_vector_dim(self) -> int | None:
        """库里存的向量维度（探测不到则返回 None）。

        用来发现「查询向量与库存向量维度不一致」的情况 ——
        比如嵌入模型换了但库里的旧向量还没重建。
        """
        if self._vector_dim_cache is not None:
            return self._vector_dim_cache
        dims = {len(e.vector) for e in self.entries.values() if e.vector}
        self._vector_dim_cache = dims.pop() if len(dims) == 1 else None
        return self._vector_dim_cache

    @staticmethod
    def _build_search_filters(
        candidates: list[IndexedEntry], *, population: str | None = None
    ) -> SearchFilters:
        """从权威候选集反推过滤条件（下推到向量库）。

        注意方向：过滤条件是从**候选集**推出来的，所以它只会比权威过滤
        更严格或等价 —— 不会放宽可见性。

        **日期边界必须直接用 `today`，不能从候选集里推。**

        权威过滤（`_filter()`）用的判据是：

        | 字段 | 权威条件 |
        |---|---|
        | `effective_date` | `<= today` |
        | `expiry_date` | `>= today` |
        | `next_review_date` | `>= today` |

        早先的实现用 `max(候选的 effective_date)` / `min(候选的 expiry_date)` /
        `max(候选的 next_review_date)` 来推边界 —— 这是**错的**：

        候选集**已经**被 `today` 过滤过了，在它上面取 max/min 得到的
        是一个比 `today` 更严的边界，会把本该可见的条目误排除。

        例：两个候选的 next_review_date 是 2026-12-01 与 2027-06-01，
        权威条件 `>= today(2026-11-30)` 两者都合法；但下推 `>= max = 2027-06-01`
        会把 2026-12-01 那条**误排除** —— 少召回，且少得很隐蔽
        （条目确实在库里、也确实没过期，只是没进 top-k）。

        所以这里直接用 `today`，与权威过滤**逐字一致**。

        `population` 同理：**取请求里的值**，而不是从候选集反推。
        权威过滤的语义是「条目未标注人群 = 适用于所有人」，
        只有请求里的 `population` 才是真正的判据。
        """
        if not candidates:
            return SearchFilters()
        domains = sorted({e.domain for e in candidates})
        access = sorted({e.access_level for e in candidates})
        statuses = sorted({e.status for e in candidates})
        today = _today()
        return SearchFilters(
            domains=domains,
            allowed_access_levels=set(access),
            allowed_statuses=set(statuses),
            population=population,
            exclude_deprecated="deprecated" not in statuses,
            # 与权威过滤逐字一致
            effective_lte=today,
            expiry_gte=today,
            next_review_gte=today,
        )

    def search(
        self,
        query: str,
        *,
        domains: list[str] | None = None,
        access_level: str = "doctor",
        population: str | None = None,
        exclude_deprecated: bool = True,
        top_k: int | None = None,
    ) -> list[tuple[IndexedEntry, float]]:
        """混合检索：元数据硬过滤 → 向量 top-K + BM25 top-K → RRF 融合 → 重排。"""
        top_k = top_k or settings.rerank_top_k
        cands = self._filter(
            domains=domains,
            access_level=access_level,
            population=population,
            exclude_deprecated=exclude_deprecated,
        )
        if not cands:
            return []

        vec = self._vector_search(query, cands, population=population)[: settings.vector_top_k]
        bm = self._bm25(query, cands)[: settings.vector_top_k]

        # RRF 融合（量纲不同，不做分数加权）
        rrf: dict[str, float] = {}
        for rank, (eid, _) in enumerate(vec, start=1):
            rrf[eid] = rrf.get(eid, 0.0) + 1.0 / (60 + rank)
        for rank, (eid, _) in enumerate(bm, start=1):
            rrf[eid] = rrf.get(eid, 0.0) + 1.0 / (60 + rank)

        ranked = sorted(rrf.items(), key=lambda x: x[1], reverse=True)
        reranked = self._rerank(query, ranked)
        return [
            (self.entries[eid], score) for eid, score in reranked[:top_k] if eid in self.entries
        ]

    def _rerank(self, query: str, ranked: list[tuple[str, float]]) -> list[tuple[str, float]]:
        """重排。

        返回值归一化到 0~1 的**相关度**，而不是 RRF 原始分。
        RRF 分数量级约 0.03，若直接与 rag_min_relevance 比较会全部被判为不相关。
        归一化方式：score = 0.6 * 相对RRF份额 + 0.25 * 词元覆盖率 + 0.15 * 标题命中。
        """
        q_tokens = set(tokenize(query))
        if not ranked:
            return []
        max_base = max(base for _, base in ranked) or 1.0

        scored: list[tuple[str, float]] = []
        for eid, base in ranked:
            e = self.entries.get(eid)
            if e is None:
                continue
            overlap = len(q_tokens & set(e.tokens)) / (len(q_tokens) or 1)
            title_hit = 1.0 if q_tokens & set(tokenize(e.title)) else 0.0
            rel = 0.6 * (base / max_base) + 0.25 * overlap + 0.15 * title_hit
            scored.append((eid, round(rel, 6)))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored

    def _filter(
        self,
        *,
        domains: list[str] | None,
        access_level: str,
        population: str | None,
        exclude_deprecated: bool,
    ) -> list[IndexedEntry]:
        """元数据硬过滤（先于语义排序，PRD §8.5 细节 3）。"""
        if access_level == "admin":
            allowed = {"patient", "doctor", "staff"}
        elif access_level == "patient":
            allowed = {"patient"}
        else:
            allowed = {access_level, "staff"}
        today = _today()
        out: list[IndexedEntry] = []
        for e in self.entries.values():
            if domains and e.domain not in domains:
                continue
            if e.access_level not in allowed:
                continue
            if e.status not in {"active", "review"}:
                continue
            if exclude_deprecated and e.status == "deprecated":
                continue
            if e.effective_date and e.effective_date > today:
                continue
            if e.expiry_date and e.expiry_date < today:
                continue
            # 复审逾期未复核 -> 排除（知识库正式化的到期复审约束）
            if e.next_review_date and e.next_review_date < today:
                continue
            if population and e.population and population not in e.population:
                continue
            out.append(e)
        return out

    # ---------- 结构化触发查询（报告依据走确定性路径） ----------
    def query_by_rule(self, **filters: Any) -> list[IndexedEntry]:
        out = []
        today = _today()
        for e in self.entries.values():
            if e.status != "active":
                continue
            # 过期 / 复审逾期 的条目不得作为报告依据
            if e.effective_date and e.effective_date > today:
                continue
            if e.expiry_date and e.expiry_date < today:
                continue
            if e.next_review_date and e.next_review_date < today:
                continue
            if filters.get("domain") and e.domain != filters["domain"]:
                continue
            if filters.get("clause_no") and e.clause_no != filters["clause_no"]:
                continue
            if filters.get("tag") and filters["tag"] not in e.tags:
                continue
            if filters.get("tag_all") and not all(t in e.tags for t in filters["tag_all"]):
                continue
            out.append(e)
        return out

    # ---------- 上下文压缩（PRD §8.5 细节 4） ----------
    def compress(self, entry: IndexedEntry, query: str, max_chars: int = 400) -> str:
        """只保留支撑句 + 条款号。"""
        sentences = re.split(r"(?<=[。；！？\n])", entry.content)
        q_tokens = set(tokenize(query))
        scored = []
        for idx, s in enumerate(sentences):
            s = s.strip()
            if not s:
                continue
            overlap = len(q_tokens & set(tokenize(s)))
            scored.append((overlap, -idx, s))
        scored.sort(reverse=True)
        text = "".join(s for _, _, s in scored[:4])
        if len(text) > max_chars:
            text = text[:max_chars].rstrip() + "…"
        prefix = f"§{entry.clause_no} " if entry.clause_no else ""
        return prefix + text

    # ---------- 统计 ----------
    def stats(self) -> dict[str, Any]:
        by_domain: dict[str, int] = {}
        for e in self.entries.values():
            by_domain[e.domain] = by_domain.get(e.domain, 0) + 1
        return {
            "total": len(self.entries),
            "by_domain": by_domain,
            "active_domains": sorted(by_domain),
            "index_hash": self.index_hash,
            "embedder": "sentence-transformers" if self._embedder is not None else "tfidf-fallback",
            "vector_store": self.vector_store_status(),
        }

    @staticmethod
    def vector_store_status() -> dict[str, Any]:
        """向量存储状态（如实上报实际生效的后端）。

        选 pgvector 但连不上库时，这里必须显示 `effective_backend: memory`
        与 `degraded: true` —— 不能让运维以为在用 pgvector。
        """
        try:
            return store_health()
        except Exception as exc:
            return {
                "backend": "unknown",
                "available": False,
                "degraded": True,
                "error": str(exc),
            }

    def domain_access_level(self, domain: str) -> str:
        return DOMAINS.get(domain, DOMAINS["K1"]).access_level


def _today() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%d")


def _hash_bucket(token: str, dim: int) -> int:
    """把词元稳定地映射到 [0, dim) 的桶。

    用 `hashlib` 而不是内置 `hash()` —— 内置 hash 对 str 有随机化种子
    （PYTHONHASHSEED），**每次进程启动都会变**。那意味着同一个词在
    不同进程里落到不同的桶，向量库里的旧向量与新算出来的查询向量
    根本不在同一个坐标系里 —— 检索结果会莫名其妙地全是噪声，
    而且没有任何报错。
    """
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") % dim


knowledge_index = KnowledgeIndex()


# ---------- 持久化 ----------
def export_entries_jsonl(path: Path) -> int:
    """把当前索引导出成 JSONL 语料文件，返回导出行数。

    ## 刻意**不含** `status`

    语料文件是**基线**：加载时一律当作基线处理，
    条目的状态（draft/active）由数据库决定。

    如果把 `status` 一起导出，那么下次 `import` 时
    这些条目会被当成"已存在的条目"而**跳过** ——
    于是"这条到底复核过没有"这个问题被掩盖了。

    导出索引（基线 + 已发布条目的内容，不含状态）就没这个问题。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8") as f:
        for e in knowledge_index.entries.values():
            f.write(
                json.dumps(
                    {
                        "id": e.id,
                        "domain": e.domain,
                        "title": e.title,
                        "content": e.content,
                        "clause_no": e.clause_no,
                        "section_path": e.section_path,
                        "source_doc": e.source_doc,
                        "publisher": e.publisher,
                        "version": e.version,
                        "effective_date": e.effective_date,
                        "expiry_date": e.expiry_date,
                        "evidence_level": e.evidence_level,
                        "population": e.population,
                        "access_level": e.access_level,
                        "tags": e.tags,
                        "extra": e.extra,
                        "next_review_date": e.next_review_date,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            count += 1
    return count


def load_entries_jsonl(path: Path) -> int:
    if not path.exists():
        return 0
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    knowledge_index.build(rows)
    return len(rows)
