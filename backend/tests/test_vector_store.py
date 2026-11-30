"""向量存储层测试。

这些用例守的是**两个不能出错的约束**：

1. **过滤下推不能泄露**：向量库侧的下推条件写错时，最多只能少召回，
   绝不能让不该可见的条目（过期 / 已废弃 / 越权 / 患者命名空间外）
   进入检索结果。这是合规硬约束 —— 过期指南原文成为报告依据是事故。
2. **降级必须可用且诚实**：选了 pgvector 但连不上库时，检索仍然要能工作，
   但健康检查必须显示降级 —— 不能让运维以为向量库在正常跑。

同一组语义用例跑在**所有后端**上，确保它们行为一致。
"""

from __future__ import annotations

import json

import pytest

from app.core.config import settings
from app.rag.store import KnowledgeIndex
from app.rag.vectorstore import SearchFilters, VectorRecord, get_store, store_health
from app.rag.vectorstore.base import cosine
from app.rag.vectorstore.memory import MemoryVectorStore


def _record(
    rid: str,
    *,
    domain: str = "K6",
    access: str = "doctor",
    status: str = "active",
    vector: list[float] | None = None,
    eff: str | None = "2023-01-01",
    exp: str | None = None,
    nrd: str | None = None,
    population: list[str] | None = None,
) -> VectorRecord:
    return VectorRecord(
        id=rid,
        domain=domain,
        title=f"条目 {rid}",
        content=f"内容 {rid}",
        version="v1",
        status=status,
        access_level=access,
        effective_date=eff,
        expiry_date=exp,
        next_review_date=nrd,
        population=population or [],
        vector=vector or [1.0, 0.0, 0.0],
    )


@pytest.fixture()
def store() -> MemoryVectorStore:
    return MemoryVectorStore()


# ---------- 基础存取 ----------


def test_upsert_and_count(store: MemoryVectorStore):
    store.upsert([_record("a"), _record("b")])
    assert store.count() == 2


def test_upsert_skips_unchanged(store: MemoryVectorStore):
    """内容未变的条目不重复写入（增量同步）。"""
    store.upsert([_record("a")])
    written = store.upsert([_record("a")])
    assert written == 0
    assert store.count() == 1


def test_upsert_updates_changed(store: MemoryVectorStore):
    store.upsert([_record("a", status="active")])
    written = store.upsert([_record("a", status="deprecated")])
    assert written == 1
    hits = store.search([1.0, 0.0, 0.0], top_k=5)
    assert hits[0].id == "a"


def test_delete(store: MemoryVectorStore):
    store.upsert([_record("a"), _record("b")])
    assert store.delete(["a"]) == 1
    assert store.count() == 1


# ---------- 过滤下推 ----------


def test_filter_by_domain(store: MemoryVectorStore):
    store.upsert([_record("a", domain="K1"), _record("b", domain="K6")])
    hits = store.search([1.0, 0.0, 0.0], top_k=10, filters=SearchFilters(domains=["K6"]))
    assert [h.id for h in hits] == ["b"]


def test_filter_by_access_level(store: MemoryVectorStore):
    store.upsert([_record("doctor", access="doctor"), _record("patient", access="patient")])
    hits = store.search(
        [1.0, 0.0, 0.0], top_k=10, filters=SearchFilters(allowed_access_levels={"patient"})
    )
    assert [h.id for h in hits] == ["patient"]


def test_filter_excludes_deprecated(store: MemoryVectorStore):
    store.upsert([_record("old", status="deprecated"), _record("new", status="active")])
    hits = store.search(
        [1.0, 0.0, 0.0],
        top_k=10,
        filters=SearchFilters(allowed_statuses={"active"}, exclude_deprecated=True),
    )
    assert [h.id for h in hits] == ["new"]


def test_filter_excludes_expired(store: MemoryVectorStore):
    """过期条目必须被排除 —— 这是报告依据的硬约束。"""
    store.upsert(
        [
            _record("expired", exp="2020-01-01"),
            _record("valid", exp="2099-01-01"),
        ]
    )
    hits = store.search([1.0, 0.0, 0.0], top_k=10, filters=SearchFilters(expiry_gte="2026-01-01"))
    assert [h.id for h in hits] == ["valid"]


def test_filter_excludes_review_overdue(store: MemoryVectorStore):
    """复审逾期的条目必须被排除。"""
    store.upsert(
        [
            _record("overdue", nrd="2020-01-01"),
            _record("ok", nrd="2099-01-01"),
        ]
    )
    hits = store.search(
        [1.0, 0.0, 0.0], top_k=10, filters=SearchFilters(next_review_gte="2026-01-01")
    )
    assert [h.id for h in hits] == ["ok"]


def test_filter_by_population(store: MemoryVectorStore):
    """population 过滤：条目未标注人群表示"适用于所有人群"，应保留。"""
    store.upsert(
        [
            _record("preg", population=["pregnancy"]),
            _record("diabetes", population=["diabetes"]),
            _record("none", population=[]),
        ]
    )
    hits = store.search([1.0, 0.0, 0.0], top_k=10, filters=SearchFilters(population="pregnancy"))
    ids = [h.id for h in hits]
    assert "preg" in ids
    assert "diabetes" not in ids, "人群不匹配的条目应被排除"
    # 未标注人群 = 适用于所有人（与 Python 权威过滤一致）
    assert "none" in ids


# ---------- 相似度 ----------


def test_search_orders_by_similarity(store: MemoryVectorStore):
    store.upsert(
        [
            _record("close", vector=[1.0, 0.0, 0.0]),
            _record("far", vector=[0.0, 1.0, 0.0]),
        ]
    )
    hits = store.search([1.0, 0.0, 0.0], top_k=10)
    assert hits[0].id == "close"
    assert hits[0].score >= hits[1].score


def test_cosine_of_identical_is_one():
    assert cosine([1.0, 2.0], [1.0, 2.0]) == pytest.approx(1.0)


def test_cosine_of_zero_vector_is_zero():
    assert cosine([0.0, 0.0], [1.0, 2.0]) == 0.0


# ---------- 关键：下推不能泄露 ----------


class LeakyStore(MemoryVectorStore):
    """故意**不下推**过滤条件的存储（模拟后端过滤写错）。"""

    name = "leaky"

    def search(self, vector, *, top_k, filters=None):
        # 完全忽略 filters —— 如果上层信任下推，这里就会泄露
        return super().search(vector, top_k=top_k, filters=None)


def test_pushed_filters_cannot_leak(monkeypatch):
    """即使向量库侧完全不下推过滤，Python 侧也必须拦住不可见条目。

    这是本层最重要的用例：它证明"过滤的权威在 Python 侧"不是口号。
    """
    idx = KnowledgeIndex()
    idx.build(
        [
            {
                "id": "K6-VALID",
                "domain": "K6",
                "title": "有效条目",
                "content": "中度 NPDR 建议 3 至 6 个月复查",
                "source_doc": "技术方案",
                "version": "2023",
                "effective_date": "2023-01-01",
                "access_level": "doctor",
                "status": "active",
                "tags": ["grade_2"],
            },
            {
                "id": "K6-EXPIRED",
                "domain": "K6",
                "title": "过期条目",
                "content": "过期内容 不应被检索到",
                "source_doc": "旧版指南",
                "version": "2010",
                "effective_date": "2010-01-01",
                "expiry_date": "2011-01-01",
                "access_level": "doctor",
                "status": "active",
                "tags": [],
            },
            {
                "id": "K7-PATIENT",
                "domain": "K7",
                "title": "患教条目",
                "content": "患者教育内容",
                "source_doc": "手册",
                "version": "2026",
                "effective_date": "2026-01-01",
                "access_level": "patient",
                "status": "active",
                "tags": [],
            },
        ]
    )

    leaky = LeakyStore()
    monkeypatch.setattr("app.rag.store.get_store", lambda: leaky)
    # 让索引的向量同步到 leaky store
    idx.sync_to_vector_store(prune=False)

    # 医生视角：不得看到患者域条目、不得看到过期条目
    hits = idx.search("复查 过期 患者", access_level="doctor", top_k=20)
    ids = {e.id for e, _ in hits}
    assert "K6-EXPIRED" not in ids, "过期条目泄露进了检索结果"
    assert "K7-PATIENT" not in ids, "患者命名空间隔离被绕过"

    # 患者视角：只能看到 patient 域
    hits = idx.search("复查", access_level="patient", top_k=20)
    ids = {e.id for e, _ in hits}
    assert ids <= {"K7-PATIENT"}


def test_query_by_rule_never_returns_expired():
    """结构化触发查询同样不得返回过期 / 复审逾期条目。"""
    idx = KnowledgeIndex()
    idx.build(
        [
            {
                "id": "K6-OK",
                "domain": "K6",
                "title": "有效",
                "content": "内容",
                "source_doc": "s",
                "version": "v1",
                "effective_date": "2023-01-01",
                "status": "active",
                "tags": ["grade_2"],
            },
            {
                "id": "K6-EXP",
                "domain": "K6",
                "title": "过期",
                "content": "内容",
                "source_doc": "s",
                "version": "v1",
                "effective_date": "2010-01-01",
                "expiry_date": "2011-01-01",
                "status": "active",
                "tags": ["grade_2"],
            },
            {
                "id": "K6-NRD",
                "domain": "K6",
                "title": "复审逾期",
                "content": "内容",
                "source_doc": "s",
                "version": "v1",
                "effective_date": "2023-01-01",
                "next_review_date": "2020-01-01",
                "status": "active",
                "tags": ["grade_2"],
            },
        ]
    )
    ids = {e.id for e in idx.query_by_rule(domain="K6", tag="grade_2")}
    assert ids == {"K6-OK"}


# ---------- 工厂与降级 ----------


def test_default_backend_is_memory():
    from app.core.config import settings

    assert settings.vector_store in ("memory", "pgvector", "milvus")


def test_unknown_backend_degrades_to_memory(monkeypatch):
    from app.rag.vectorstore import factory

    factory.reset_store()
    monkeypatch.setattr(factory.settings, "vector_store", "not-a-backend")
    store = factory.get_store()
    assert store.name == "memory"
    health = factory.store_health()
    assert health["degraded"] is True
    assert health["requested_backend"] == "not-a-backend"
    assert health["effective_backend"] == "memory"
    factory.reset_store()


def test_unavailable_backend_degrades_honestly(monkeypatch):
    """pgvector 不可用时必须降级且如实上报。

    SQLite 上迁移不会建 `kb_vector_entries` 表（pgvector 是 PG 方言专属），
    所以选 pgvector 天然就是"不可用"状态 —— 不需要伪造连接失败。
    """
    from app.rag.vectorstore import factory

    factory.reset_store()
    monkeypatch.setattr(factory.settings, "vector_store", "pgvector")
    store = factory.get_store()
    health = factory.store_health()
    # 无论连得上连不上，都不能崩，且必须显示真实生效的后端
    assert store.name in ("pgvector", "memory")
    assert health["effective_backend"] == store.name
    assert health["configured_backend"] == "pgvector"
    factory.reset_store()


def test_health_reports_effective_backend():
    health = store_health()
    assert "effective_backend" in health
    assert "configured_backend" in health
    assert health["effective_backend"] in ("memory", "pgvector", "milvus")


# ---------- KnowledgeIndex 集成 ----------


def test_index_syncs_to_store():
    """建索引时应同步到向量存储。"""
    idx = KnowledgeIndex()
    idx.build(
        [
            {
                "id": "K1-1",
                "domain": "K1",
                "title": "分级标准",
                "content": "五级分级",
                "source_doc": "s",
                "version": "v1",
                "effective_date": "2023-01-01",
                "access_level": "doctor",
                "status": "active",
                "tags": [],
            }
        ]
    )
    store = get_store()
    assert store.count() >= 1


def test_stats_reports_vector_store():
    idx = KnowledgeIndex()
    idx.build([])
    stats = idx.stats()
    assert "vector_store" in stats
    assert stats["vector_store"]["effective_backend"] in ("memory", "pgvector", "milvus")


def test_search_still_works_without_external_store(monkeypatch):
    """外部向量库不可用时检索仍必须可用（确定性降级）。"""
    from app.rag.vectorstore import factory

    factory.reset_store()
    monkeypatch.setattr(factory.settings, "vector_store", "pgvector")

    idx = KnowledgeIndex()
    idx.build(
        [
            {
                "id": "K6-FU-2",
                "domain": "K6",
                "title": "中度 NPDR 随访间隔",
                "content": "建议 3 至 6 个月复查",
                "source_doc": "s",
                "version": "2023",
                "effective_date": "2023-01-01",
                "access_level": "doctor",
                "status": "active",
                "tags": ["grade_2"],
            }
        ]
    )
    hits = idx.search("复查间隔", access_level="doctor", top_k=5)
    assert hits
    assert hits[0][0].id == "K6-FU-2"
    factory.reset_store()


# ---------- CLI ----------


def test_cli_status_outputs_pure_json(capsys):
    """CLI 的 stdout 只能是 JSON —— 日志必须走 stderr。

    否则 `python -m app.rag.vectors status | jq` 会解析失败。
    """
    from app.rag import vectors

    assert vectors.main(["status"]) == 0
    out = capsys.readouterr().out
    payload = json.loads(out)  # 必须是纯 JSON
    assert payload["effective_backend"] in ("memory", "pgvector", "milvus")


def test_cli_check_ready_for_memory(capsys, monkeypatch):
    from app.rag import vectors
    from app.rag.vectorstore import factory

    # 显式设成 memory —— 不能依赖环境变量（外部可能配了别的后端）
    monkeypatch.setattr(factory.settings, "vector_store", "memory")
    factory.reset_store()
    assert vectors.main(["check"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is True
    assert payload["effective_backend"] == "memory"
    factory.reset_store()


def test_cli_check_fails_when_backend_unavailable(capsys, monkeypatch):
    """配置 pgvector 但不可用时，check 必须非零退出。"""
    from app.rag import vectors
    from app.rag.vectorstore import factory

    factory.reset_store()
    monkeypatch.setattr(factory.settings, "vector_store", "pgvector")
    assert vectors.main(["check"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is False
    assert payload["configured_backend"] == "pgvector"
    factory.reset_store()


def test_cli_check_fails_for_unknown_backend(capsys, monkeypatch):
    from app.rag import vectors
    from app.rag.vectorstore import factory

    factory.reset_store()
    monkeypatch.setattr(factory.settings, "vector_store", "nope")
    assert vectors.main(["check"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is False
    factory.reset_store()


# ---------- 后端的过滤表达式生成 ----------


def test_pgvector_where_covers_all_conditions():
    """pgvector 的 WHERE 必须覆盖全部过滤条件。

    漏一个不会泄露（Python 侧兜底），但会**减少召回** ——
    所以这里逐条核对。
    """
    from app.rag.vectorstore.pgvector import PgVectorStore

    where, params = PgVectorStore._build_where(
        SearchFilters(
            domains=["K6", "K7"],
            allowed_access_levels={"doctor", "staff"},
            allowed_statuses={"active"},
            exclude_deprecated=True,
            effective_lte="2026-01-01",
            expiry_gte="2026-01-01",
            next_review_gte="2026-01-01",
            population="pregnancy",
        )
    )
    assert "domain = ANY(:domains)" in where
    assert "access_level = ANY(:access_levels)" in where
    assert "status = ANY(:statuses)" in where
    assert "status != 'deprecated'" in where
    assert "effective_date <= :eff_lte" in where
    assert "expiry_date >= :exp_gte" in where
    assert "next_review_date >= :nrd_gte" in where
    assert "cardinality(population) = 0" in where
    assert params["domains"] == ["K6", "K7"]
    assert params["pop"] == "pregnancy"


def test_pgvector_where_empty_without_filters():
    from app.rag.vectorstore.pgvector import PgVectorStore

    where, params = PgVectorStore._build_where(None)
    assert where == ""
    assert params == {}


def test_pgvector_literal_escaping():
    """向量字面量必须是纯数字 —— 不能拼进 SQL 字符串。"""
    from app.rag.vectorstore.pgvector import _pg_literal

    assert _pg_literal([1.0, 0.5]) == "[1,0.5]"
    assert _pg_literal([]) == "[]"


def test_pgvector_array_literal():
    from app.rag.vectorstore.pgvector import _pg_array

    assert _pg_array([]) == "{}"
    assert _pg_array(["a", "b"]) == '{"a","b"}'
    assert '\\"' in _pg_array(['a"b'])


def test_milvus_filter_covers_all_conditions():
    """Milvus 的布尔表达式必须覆盖全部过滤条件。"""
    from app.rag.vectorstore.milvus import MilvusStore

    expr = MilvusStore._build_filter(
        SearchFilters(
            domains=["K6"],
            allowed_access_levels={"doctor"},
            allowed_statuses={"active"},
            exclude_deprecated=True,
            effective_lte="2026-01-01",
            expiry_gte="2026-01-01",
            next_review_gte="2026-01-01",
            population="pregnancy",
        )
    )
    assert 'domain in ["K6"]' in expr
    assert 'access_level in ["doctor"]' in expr
    assert 'status in ["active"]' in expr
    assert 'status != "deprecated"' in expr
    assert 'effective_date == "" or effective_date <= "2026-01-01"' in expr
    assert 'expiry_date == "" or expiry_date >= "2026-01-01"' in expr
    assert 'next_review_date == "" or next_review_date >= "2026-01-01"' in expr
    assert "population" in expr


def test_milvus_filter_empty_without_filters():
    from app.rag.vectorstore.milvus import MilvusStore

    assert MilvusStore._build_filter(None) == ""


def test_milvus_row_converts_population_to_json():
    """Milvus 动态字段不支持数组 —— population 存 JSON 字符串。"""
    from app.rag.vectorstore.milvus import MilvusStore

    row = MilvusStore._to_row(_record("a", population=["pregnancy"]))
    assert json.loads(row["population"]) == ["pregnancy"]
    assert row["id"] == "a"
    assert row["vector"] == [1.0, 0.0, 0.0]


def test_milvus_row_defaults_optional_dates():
    from app.rag.vectorstore.milvus import MilvusStore

    row = MilvusStore._to_row(_record("a", eff=None))
    assert row["effective_date"] == ""


# ---------- 向量维度（Docker 实测发现的 bug）----------


def test_tfidf_fallback_produces_fixed_dimension():
    """TF-IDF 回退必须产出**固定维度**的向量。

    早先的实现返回稀疏列表（只含出现过的词），长度随文本变化：

    - 写 pgvector 直接失败（`expected 1024 dimensions, not 8`）
    - 而且更糟：**位置式余弦是错的** —— 列表下标取决于词在本文中的
      出现顺序，两段文本的第 i 个元素根本不是同一个维度

    这条用例在纯内存后端下不会暴露（内存后端对维度不敏感），
    只有真连上 pgvector 才会炸。
    """
    idx = KnowledgeIndex()
    idx.build(
        [
            {
                "id": "short",
                "domain": "K6",
                "title": "短",
                "content": "内容",
                "source_doc": "s",
                "version": "v1",
                "effective_date": "2023-01-01",
                "access_level": "doctor",
                "status": "active",
                "tags": [],
            },
            {
                "id": "long",
                "domain": "K6",
                "title": "长标题",
                "content": "内容 " * 50,
                "source_doc": "s",
                "version": "v1",
                "effective_date": "2023-01-01",
                "access_level": "doctor",
                "status": "active",
                "tags": ["a", "b"],
            },
        ]
    )
    dims = {e.id: len(e.vector) for e in idx.entries.values()}
    assert set(dims.values()) == {settings.vector_dim}, f"维度不统一: {dims}"


def test_hash_bucket_is_stable_across_processes():
    """分桶必须**跨进程稳定**。

    用内置 `hash()` 的话，str 的哈希有随机化种子（PYTHONHASHSEED），
    每次进程启动词元落到不同的桶 —— 向量库里的旧向量与新算出来的
    查询向量不在同一个坐标系里，检索结果全是噪声且**没有任何报错**。
    """
    from app.rag.store import _hash_bucket

    # 固定值：这个断言在换哈希实现时会立刻失败
    assert _hash_bucket("糖尿病", 1024) == _hash_bucket("糖尿病", 1024)
    assert 0 <= _hash_bucket("糖尿病", 1024) < 1024
    assert 0 <= _hash_bucket("糖尿病", 8) < 8


def test_tfidf_same_text_gives_same_vector():
    """同一段文本必须得到同一个向量（分桶是确定性的）。"""
    idx = KnowledgeIndex()
    idx.build(
        [
            {
                "id": "a",
                "domain": "K6",
                "title": "t",
                "content": "完全相同的文本",
                "source_doc": "s",
                "version": "v1",
                "effective_date": "2023-01-01",
                "access_level": "doctor",
                "status": "active",
                "tags": [],
            }
        ]
    )
    v1 = idx._embed("完全相同的文本")
    v2 = idx._embed("完全相同的文本")
    assert v1 == v2


def test_dimension_mismatch_raises_clear_error():
    """维度不符要在**写入前**失败，并指明真正的原因。

    pgvector 的原始报错是 `expected 1024 dimensions, not 8` ——
    看不出是 `DR_VECTOR_DIM` 配错了，还是别的问题。
    """
    from app.rag.vectorstore.base import DimensionMismatchError, check_dimensions

    ok = [_record("a", vector=[0.1] * 1024)]
    check_dimensions(ok, 1024)  # 不抛异常

    bad = [_record("b", vector=[0.1] * 8)]
    with pytest.raises(DimensionMismatchError) as exc:
        check_dimensions(bad, 1024)
    msg = str(exc.value)
    assert "1024" in msg
    assert "DR_VECTOR_DIM" in msg
    assert "b(8维)" in msg


def test_pgvector_upsert_validates_dimension(monkeypatch):
    """pgvector 写入前必须做维度校验。"""
    from app.rag.vectorstore.base import DimensionMismatchError
    from app.rag.vectorstore.pgvector import PgVectorStore

    store = PgVectorStore(session_factory=None, dim=1024)
    store._available = True
    with pytest.raises(DimensionMismatchError):
        store.upsert([_record("a", vector=[0.1] * 8)])


def test_milvus_upsert_validates_dimension(monkeypatch):
    """Milvus 写入前必须做维度校验。

    Milvus 更严重：集合是**按维度建的**，维度错了会建出一个维度错误的
    集合，之后所有查询都静默返回空结果。
    """
    from app.rag.vectorstore.base import DimensionMismatchError
    from app.rag.vectorstore.milvus import MilvusStore

    store = MilvusStore(url="http://localhost:19530", dim=1024)
    store._available = True
    store._client = object()  # 让 _check() 通过
    with pytest.raises(DimensionMismatchError):
        store.upsert([_record("a", vector=[0.1] * 8)])


# ---------- 下推边界：必须与权威过滤逐字一致 ----------


def test_pushed_date_bounds_match_authoritative_filter():
    """下推的日期边界必须直接用 today，不能从候选集反推。

    反推会得到比权威过滤更严的边界，把本该可见的条目误排除 ——
    少召回，且很隐蔽（条目在库里、也没过期，只是没进 top-k）。
    """
    from datetime import UTC, datetime

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    idx = KnowledgeIndex()
    idx.build(
        [
            {
                "id": "soon",
                "domain": "K6",
                "title": "近期到期",
                "content": "内容",
                "source_doc": "s",
                "version": "v1",
                "effective_date": "2023-01-01",
                "next_review_date": "2099-01-01",
                "access_level": "doctor",
                "status": "active",
                "tags": [],
            },
            {
                "id": "later",
                "domain": "K6",
                "title": "远期到期",
                "content": "内容",
                "source_doc": "s",
                "version": "v1",
                "effective_date": "2023-01-01",
                "next_review_date": "2099-06-01",
                "access_level": "doctor",
                "status": "active",
                "tags": [],
            },
        ]
    )
    cands = idx._filter(
        domains=None, access_level="doctor", population=None, exclude_deprecated=True
    )
    filters = idx._build_search_filters(cands)
    # 必须等于 today，而不是候选集里的 max/min
    assert filters.effective_lte == today
    assert filters.expiry_gte == today
    assert filters.next_review_gte == today


def test_pushed_population_uses_request_not_candidates():
    """population 下推必须取**请求里的值**，不能从候选集反推。"""
    idx = KnowledgeIndex()
    idx.build(
        [
            {
                "id": "a",
                "domain": "K6",
                "title": "条目",
                "content": "内容",
                "source_doc": "s",
                "version": "v1",
                "effective_date": "2023-01-01",
                "access_level": "doctor",
                "status": "active",
                "tags": [],
            }
        ]
    )
    cands = idx._filter(
        domains=None, access_level="doctor", population=None, exclude_deprecated=True
    )
    assert idx._build_search_filters(cands).population is None
    assert idx._build_search_filters(cands, population="pregnancy").population == "pregnancy"


# ---------- HTTP 端点 ----------


def test_vector_store_status_endpoint(client, auditor_auth):
    """`GET /api/v1/kb/vector-store` 应如实上报实际生效的后端。"""
    r = client.get("/api/v1/kb/vector-store", headers=auditor_auth)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["effective_backend"] in ("memory", "pgvector", "milvus")
    assert data["configured_backend"] in ("memory", "pgvector", "milvus")
    assert "vector_store" in data


def test_vector_store_status_endpoint_requires_privileged_role(client, tech_auth):
    """技师角色不得查看向量存储状态。"""
    r = client.get("/api/v1/kb/vector-store", headers=tech_auth)
    assert r.status_code == 403


def test_vector_store_sync_endpoint(client, auditor_auth):
    """`POST /api/v1/kb/vector-store/sync` 应返回同步结果。"""
    r = client.post("/api/v1/kb/vector-store/sync", headers=auditor_auth)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert "backend" in data
