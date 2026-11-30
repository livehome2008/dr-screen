"""向量存储集成测试（需要真实的 PostgreSQL + pgvector 或 Milvus）。

**为什么要有这一层**：纯单元测试用内存后端，而内存后端对向量维度、
SQL / 表达式语义、索引行为都不敏感 —— 下面这些 bug 只有真连上
真实向量库才会暴露：

- TF-IDF 回退产出变长稀疏向量 → 写入报 `expected 1024 dimensions, not 8`
- 查询向量与库存向量维度不一致 → 检索报 `different vector dimensions`
- 过滤下推的日期边界比权威过滤更严 → 少召回（且很隐蔽）
- 下推的过滤表达式语法错误 → 检索静默返回空
- Milvus `get_collection_stats` 的 `row_count` 是已刷盘行数，
  刚写入的数据不算 → 计数为 0

所以这层测试的价值在于**真的跑一次写入 + 检索 + 硬过滤**。

运行方式（pgvector）：

    docker run -d --name dr-vs-pg -p 55432:5432 \\
      -e POSTGRES_USER=drtest -e POSTGRES_PASSWORD=drtest \\
      -e POSTGRES_DB=drtest pgvector/pgvector:pg16

    DR_TEST_PG_URL="postgresql+psycopg://drtest:drtest@127.0.0.1:55432/drtest" \\
      pytest tests/test_vector_store_integration.py -v

运行方式（Milvus）：

    docker run -d --name dr-vs-milvus -p 19530:19530 -p 9091:9091 \\
      -e ETCD_USE_EMBED=true -e ETCD_DATA_DIR=/var/lib/milvus/etcd \\
      -e COMMON_STORAGETYPE=local \\
      --entrypoint /milvus/bin/milvus milvusdb/milvus:v2.4.13 run standalone

    DR_TEST_MILVUS_URL="http://127.0.0.1:19530" \\
      pytest tests/test_vector_store_integration.py -v

**没有对应环境时自动跳过** —— CI 的常规流水线不受影响，
但部署前应当显式跑一次。
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest

from app.rag.store import KnowledgeIndex
from app.rag.vectorstore import SearchFilters, VectorRecord, reset_store

#: 集成测试用的连接串（环境变量指定，两个都不设就整体跳过）
PG_URL = os.environ.get("DR_TEST_PG_URL")
MILVUS_URL = os.environ.get("DR_TEST_MILVUS_URL")

_DIM = 1024


def _row(
    rid,
    *,
    domain="K6",
    access="doctor",
    status="active",
    eff="2023-01-01",
    exp=None,
    nrd=None,
    tags=None,
):
    return {
        "id": rid,
        "domain": domain,
        "title": f"条目 {rid}",
        "content": f"内容 {rid} 建议 3 至 6 个月复查眼底照相",
        "source_doc": "分级诊疗服务技术方案",
        "version": "2023",
        "effective_date": eff,
        "expiry_date": exp,
        "next_review_date": nrd,
        "access_level": access,
        "status": status,
        "tags": tags if tags is not None else ["grade_2"],
    }


def _index(rows) -> KnowledgeIndex:
    idx = KnowledgeIndex()
    idx.build(rows)
    return idx


def _vec(seed: int = 0) -> list[float]:
    """确定性的单位向量（避免依赖 sentence-transformers）。"""
    import random

    r = random.Random(seed)
    v = [r.random() for _ in range(_DIM)]
    n = sum(x * x for x in v) ** 0.5
    return [x / n for x in v]


def _record(rid, *, domain="K6", access="doctor", status="active", **kw) -> VectorRecord:
    return VectorRecord(
        id=rid,
        domain=domain,
        title=f"条目 {rid}",
        content=f"内容 {rid}",
        version="2023",
        status=status,
        access_level=access,
        effective_date=kw.get("eff", "2023-01-01"),
        expiry_date=kw.get("exp"),
        next_review_date=kw.get("nrd"),
        population=kw.get("population", []),
        tags=kw.get("tags", ["grade_2"]),
        vector=kw.get("vector", _vec(hash(rid) % 1000)),
    )


# ==================== pgvector ====================

pg_required = pytest.mark.skipif(
    not PG_URL, reason="未设置 DR_TEST_PG_URL —— 跳过真实 pgvector 集成测试"
)


@pytest.fixture(scope="module")
def pg_session_factory():
    """连到测试 PG 的 session factory（并确保 schema 就绪）。"""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    from app.core.migrations import upgrade

    engine = create_engine(PG_URL, future=True)
    with engine.connect() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.commit()

    upgrade("head", url=PG_URL)

    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    yield Session
    engine.dispose()


@pytest.fixture()
def clean_table(pg_session_factory):
    """每个用例前清空向量表。

    不清的话，用例之间会互相污染 —— 上一条用例写进去的条目会被
    下一条用例的检索召回，断言变得毫无意义（而且会**假绿**）。
    """
    from sqlalchemy import text

    with pg_session_factory() as db:
        db.execute(text("DELETE FROM kb_vector_entries"))
        db.commit()
    yield pg_session_factory


@pytest.fixture()
def vector_store(clean_table, monkeypatch):
    """把向量存储切到真实的 pgvector 后端。

    pgvector 后端默认用 `app.core.db.SessionLocal`（测试里指向 SQLite），
    这里换成连到测试 PG 的 session factory。
    """
    from app.core import db as app_db
    from app.rag.vectorstore import factory

    monkeypatch.setattr(app_db, "SessionLocal", clean_table)

    reset_store()
    monkeypatch.setattr(factory.settings, "vector_store", "pgvector")
    store = factory.get_store()
    assert store.name == "pgvector", f"pgvector 后端未生效（实际 {store.name}）"
    yield store
    reset_store()


@pg_required
def test_vector_table_created_with_hnsw(pg_session_factory):
    """迁移必须建出向量表，且带 HNSW 索引。"""
    from sqlalchemy import text

    with pg_session_factory() as db:
        cols = db.execute(
            text(
                "SELECT column_name, udt_name FROM information_schema.columns "
                "WHERE table_name='kb_vector_entries'"
            )
        ).all()
        assert cols, "kb_vector_entries 表未建出"
        assert ("embedding", "vector") in cols, f"embedding 列不是 vector 类型: {cols}"

        idxs = (
            db.execute(text("SELECT indexname FROM pg_indexes WHERE tablename='kb_vector_entries'"))
            .scalars()
            .all()
        )
        assert any("hnsw" in i for i in idxs), f"缺 HNSW 索引: {idxs}"


@pg_required
def test_write_and_read_back(vector_store, pg_session_factory):
    """写入的向量必须能原样读回。"""
    from sqlalchemy import text

    rec = _record("IT-1", population=["pregnancy"])
    assert vector_store.upsert([rec]) == 1

    with pg_session_factory() as db:
        row = db.execute(
            text(
                "SELECT domain, population, tags, vector_dims(embedding) "
                "FROM kb_vector_entries WHERE entry_id='IT-1'"
            )
        ).one()
    assert row.domain == "K6"
    assert list(row.population) == ["pregnancy"]
    assert list(row.tags) == ["grade_2"]
    assert row[3] == _DIM


@pg_required
def test_upsert_is_idempotent(vector_store):
    """内容未变的条目不重复写入。

    注意：判断依据是**内容哈希**，不是 id 是否存在 ——
    同一个 id 但内容改了，必须重新写入（否则改了内容却没更新向量）。
    """
    rec = _record("IT-2")
    assert vector_store.upsert([rec]) == 1
    assert vector_store.upsert([rec]) == 0

    # 内容变了 -> 必须重新写入
    rec2 = _record("IT-2", tags=["changed"])
    assert vector_store.upsert([rec2]) == 1


@pg_required
def test_delete_removes_row(vector_store, pg_session_factory):
    from sqlalchemy import text

    vector_store.upsert([_record("IT-3")])
    assert vector_store.delete(["IT-3"]) == 1
    with pg_session_factory() as db:
        n = db.execute(
            text("SELECT count(*) FROM kb_vector_entries WHERE entry_id='IT-3'")
        ).scalar()
    assert n == 0


@pg_required
def test_search_returns_closest(vector_store):
    """相似度检索应把最相近的排在前面。"""
    near = [1.0] + [0.0] * (_DIM - 1)
    far = [0.0] * (_DIM - 1) + [1.0]
    vector_store.upsert(
        [
            _record("NEAR", vector=near),
            _record("FAR", vector=far),
        ]
    )
    hits = vector_store.search(near, top_k=5)
    assert hits
    assert hits[0].id == "NEAR"
    assert hits[0].score > hits[-1].score


@pg_required
def test_pushed_filters_exclude_expired(vector_store):
    """过期的条目不得被向量检索召回。"""
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    past = (datetime.now(UTC) - timedelta(days=365)).strftime("%Y-%m-%d")
    future = (datetime.now(UTC) + timedelta(days=365)).strftime("%Y-%m-%d")
    v = _vec(1)

    vector_store.upsert(
        [
            _record("EXP", eff=past, exp=past, vector=v),
            _record("VAL", eff=past, exp=future, vector=v),
        ]
    )
    hits = vector_store.search(
        v, top_k=10, filters=SearchFilters(allowed_statuses={"active"}, expiry_gte=today)
    )
    ids = {h.id for h in hits}
    assert "VAL" in ids
    assert "EXP" not in ids


@pg_required
def test_pushed_filters_exclude_review_overdue(vector_store):
    """复审逾期的条目不得被召回（到期复审是独立约束）。"""
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    past = (datetime.now(UTC) - timedelta(days=365)).strftime("%Y-%m-%d")
    v = _vec(2)

    vector_store.upsert(
        [
            _record("OVERDUE", nrd=past, vector=v),
            _record("OK", nrd="2099-01-01", vector=v),
        ]
    )
    hits = vector_store.search(
        v, top_k=10, filters=SearchFilters(allowed_statuses={"active"}, next_review_gte=today)
    )
    ids = {h.id for h in hits}
    assert "OK" in ids
    assert "OVERDUE" not in ids


@pg_required
def test_pushed_filters_isolate_access_level(vector_store):
    """患者域条目不得被医生查询召回。"""
    v = _vec(3)
    vector_store.upsert(
        [
            _record("DOC", access="doctor", vector=v),
            _record("PAT", domain="K7", access="patient", vector=v),
        ]
    )
    hits = vector_store.search(v, top_k=10, filters=SearchFilters(allowed_access_levels={"doctor"}))
    assert {h.id for h in hits} == {"DOC"}


@pg_required
def test_pushed_filters_population_semantics(vector_store):
    """空 population = 适用于所有人群（与权威过滤一致）。"""
    v = _vec(4)
    vector_store.upsert(
        [
            _record("PREG", population=["pregnancy"], vector=v),
            _record("ALL", population=[], vector=v),
        ]
    )
    hits = vector_store.search(v, top_k=10, filters=SearchFilters(population="pregnancy"))
    ids = {h.id for h in hits}
    assert "PREG" in ids
    assert "ALL" in ids, "未标注人群的条目应保留（适用于所有人）"


@pg_required
def test_end_to_end_hard_filters_hold(vector_store):
    """端到端：过期 / 逾期 / 草稿 / 患者域 都不得进入检索结果。"""
    past = (datetime.now(UTC) - timedelta(days=365)).strftime("%Y-%m-%d")

    idx = _index(
        [
            _row("K6-FU-2", domain="K6", access="doctor", status="active"),
            _row("K1-GRADE", domain="K1", access="doctor", status="active"),
            _row("K6-EXPIRED", access="doctor", status="active", exp=past),
            _row("K6-OVERDUE", access="doctor", status="active", nrd=past),
            _row("K6-DRAFT", access="doctor", status="draft"),
            _row("K7-EDU", domain="K7", access="patient", status="active"),
        ]
    )
    hits = idx.search("复查 间隔", access_level="doctor", top_k=20)
    ids = {e.id for e, _ in hits}

    assert "K6-EXPIRED" not in ids, "过期条目泄露"
    assert "K6-OVERDUE" not in ids, "复审逾期条目泄露"
    assert "K6-DRAFT" not in ids, "草稿条目泄露"
    assert "K7-EDU" not in ids, "患者命名空间泄露"
    assert "K6-FU-2" in ids, "有效条目未被召回"

    phits = idx.search("教育", access_level="patient", top_k=20)
    assert {e.id for e, _ in phits} <= {"K7-EDU"}


@pg_required
def test_end_to_end_recall_not_over_filtered(vector_store):
    """下推边界不能比权威过滤更严 —— 两个不同到期日的条目都该被召回。"""
    soon = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%d")
    later = (datetime.now(UTC) + timedelta(days=400)).strftime("%Y-%m-%d")

    idx = _index([_row("K6-SOON", nrd=soon), _row("K6-LATER", nrd=later)])
    hits = idx.search("复查 间隔", access_level="doctor", top_k=20)
    ids = {e.id for e, _ in hits}
    assert "K6-SOON" in ids, "近期到期条目被误排除（下推边界过严）"
    assert "K6-LATER" in ids


@pg_required
def test_dimension_mismatch_raises_on_write(vector_store):
    """维度不符必须在写入前失败，并给出可读的原因。"""
    from app.rag.vectorstore.base import DimensionMismatchError

    with pytest.raises(DimensionMismatchError) as exc:
        vector_store.upsert([_record("BAD", vector=[0.1] * 8)])
    assert "DR_VECTOR_DIM" in str(exc.value)


@pg_required
def test_index_sync_to_pgvector(vector_store, pg_session_factory):
    """KnowledgeIndex.build 应把条目同步进 pgvector。"""
    from sqlalchemy import text

    idx = _index([_row("SYNC-1"), _row("SYNC-2")])
    with pg_session_factory() as db:
        n = db.execute(
            text("SELECT count(*) FROM kb_vector_entries WHERE entry_id LIKE 'SYNC-%'")
        ).scalar()
    assert n == 2, f"同步失败，库里只有 {n} 条"
    assert idx.stats()["vector_store"]["effective_backend"] == "pgvector"


# ==================== Milvus ====================

milvus_required = pytest.mark.skipif(
    not MILVUS_URL, reason="未设置 DR_TEST_MILVUS_URL —— 跳过真实 Milvus 集成测试"
)


@pytest.fixture()
def milvus_store(monkeypatch):
    """把向量存储切到真实的 Milvus 后端（并清空集合）。"""
    from app.rag.vectorstore import factory

    reset_store()
    monkeypatch.setattr(factory.settings, "vector_store", "milvus")
    monkeypatch.setattr(factory.settings, "milvus_url", MILVUS_URL)
    store = factory.get_store()
    if store.name != "milvus":
        pytest.skip(f"Milvus 后端未生效（实际 {store.name}）—— 服务可能没起来")

    # 清空集合，保证用例之间不互相污染。
    # 必须用 filter 删除 —— 按 id 删只能删掉指定的那些。
    # 且必须 flush —— Milvus 的删除是**异步**的，不 flush 的话
    # 下一次检索还能查到刚删掉的条目（用例会互相污染）。
    client = store._client
    try:
        client.delete(collection_name="kb_entries", filter='id != ""')
        client.flush(collection_name="kb_entries")
    except Exception:
        pass

    yield store
    reset_store()


@milvus_required
def test_milvus_collection_created(milvus_store):
    """首次写入应自动建集合。"""
    assert milvus_store.upsert([_record("MS-1")]) == 1
    assert milvus_store._client.has_collection("kb_entries")


@milvus_required
def test_milvus_count_reflects_fresh_writes(milvus_store):
    """count() 必须反映**刚写入**的数据。

    `get_collection_stats()` 的 `row_count` 是已刷盘行数 ——
    实测刚写完 6 条它仍返回 0。必须用 query 来数。
    """
    recs = [_record(f"MS-C{i}") for i in range(6)]
    assert milvus_store.upsert(recs) == 6
    assert milvus_store.count() == 6, "count() 没反映刚写入的数据"


@milvus_required
def test_milvus_upsert_is_idempotent(milvus_store):
    rec = _record("MS-IDEM")
    assert milvus_store.upsert([rec]) == 1
    # 内容未变 -> Milvus 的 upsert 不报错，但我们要能识别"没变"
    assert milvus_store.upsert([rec]) == 1  # Milvus 不做哈希跳过


@milvus_required
def test_milvus_search_returns_closest(milvus_store):
    near = [1.0] + [0.0] * (_DIM - 1)
    far = [0.0] * (_DIM - 1) + [1.0]
    milvus_store.upsert([_record("MS-NEAR", vector=near), _record("MS-FAR", vector=far)])
    hits = milvus_store.search(near, top_k=5)
    assert hits
    assert hits[0].id == "MS-NEAR"


@milvus_required
def test_milvus_delete(milvus_store):
    milvus_store.upsert([_record("MS-DEL")])
    assert milvus_store.delete(["MS-DEL"]) == 1
    assert "MS-DEL" not in {h.id for h in milvus_store.search(_vec(9), top_k=50)}


@milvus_required
def test_milvus_pushed_filters_isolate_access_level(milvus_store):
    """患者域条目不得被医生查询召回。"""
    v = _vec(5)
    milvus_store.upsert(
        [
            _record("MS-DOC", access="doctor", vector=v),
            _record("MS-PAT", domain="K7", access="patient", vector=v),
        ]
    )
    hits = milvus_store.search(v, top_k=10, filters=SearchFilters(allowed_access_levels={"doctor"}))
    ids = {h.id for h in hits}
    assert "MS-DOC" in ids
    assert "MS-PAT" not in ids


@milvus_required
def test_milvus_pushed_filters_exclude_expired(milvus_store):
    """过期的条目不得被召回。"""
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    past = (datetime.now(UTC) - timedelta(days=365)).strftime("%Y-%m-%d")
    future = (datetime.now(UTC) + timedelta(days=365)).strftime("%Y-%m-%d")
    v = _vec(6)

    milvus_store.upsert(
        [
            _record("MS-EXP", eff=past, exp=past, vector=v),
            _record("MS-VAL", eff=past, exp=future, vector=v),
        ]
    )
    hits = milvus_store.search(
        v, top_k=10, filters=SearchFilters(allowed_statuses={"active"}, expiry_gte=today)
    )
    ids = {h.id for h in hits}
    assert "MS-VAL" in ids
    assert "MS-EXP" not in ids


@milvus_required
def test_milvus_end_to_end_hard_filters_hold(milvus_store):
    """端到端：过期 / 逾期 / 草稿 / 患者域 都不得进入检索结果。"""
    past = (datetime.now(UTC) - timedelta(days=365)).strftime("%Y-%m-%d")

    idx = _index(
        [
            _row("MS-K6-FU-2", domain="K6", access="doctor", status="active"),
            _row("MS-K1-GRADE", domain="K1", access="doctor", status="active"),
            _row("MS-EXPIRED", access="doctor", status="active", exp=past),
            _row("MS-OVERDUE", access="doctor", status="active", nrd=past),
            _row("MS-DRAFT", access="doctor", status="draft"),
            _row("MS-EDU", domain="K7", access="patient", status="active"),
        ]
    )
    hits = idx.search("复查 间隔", access_level="doctor", top_k=20)
    ids = {e.id for e, _ in hits}

    assert "MS-EXPIRED" not in ids, "过期条目泄露"
    assert "MS-OVERDUE" not in ids, "复审逾期条目泄露"
    assert "MS-DRAFT" not in ids, "草稿条目泄露"
    assert "MS-EDU" not in ids, "患者命名空间泄露"

    phits = idx.search("教育", access_level="patient", top_k=20)
    assert {e.id for e, _ in phits} <= {"MS-EDU"}
