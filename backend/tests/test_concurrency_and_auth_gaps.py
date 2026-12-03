"""并发安全与鉴权缺口的回归测试。

## 背景

这几个用例都对应**真实复现过的缺陷**，不是假想：

### 缺陷 1：并发签名竞态（严重）

签名是终态且不可逆的操作（FR-7-04：签名后锁定）。
在没有行锁时，两个医师同时提交签名会**双双返回 200**：

    线程A 读 report.signed_at is None -> 通过
    线程B 读 report.signed_at is None -> 也通过（读的是同一份旧状态）

实测（PostgreSQL）：两个请求都 200，复核记录里留下 **2 条 signed=True**，
而报告只剩一个签名 —— 一位医师的签名被**静默丢弃**。

修复：`lock_order_for_review` 用 `SELECT ... FOR UPDATE` 加行锁，
签名前再从数据库读一次真实签名状态（`_assert_not_already_signed`）。

### 缺陷 2：SSE 端点漏了鉴权

`app/api/v1/endpoints/tasks.py` 里所有端点都有 `Depends(get_current_user)`，
唯独 `GET /tasks/{job_id}/stream` 没有 —— 属于遗漏。
SSE 推送的任务结果里含分级与病灶信息，属于患者数据。

### 缺陷 3：CORS 允许任意来源 + 带凭据

`allow_origins=["*"]` 配 `allow_credentials=True` 时，
任意网站的 JS 都能带着用户凭据调我们的 API。

**注意 SQLite 的限制**：SQLite 不支持 `SELECT ... FOR UPDATE`，
写操作本身是串行的，所以缺陷 1 在 SQLite 上复现不了 ——
这正是必须在 PostgreSQL 上手工验证的原因（见下方 `test_lock_helper_is_noop_on_sqlite`）。
"""

from __future__ import annotations

import threading
from uuid import uuid4

import pytest


@pytest.fixture()
def app_db(client):
    """与 `client` 同库的会话（与 test_endpoints_orders.py 的同名 fixture 一致）。"""
    from app.core.db import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()


# ==================================================================
# 缺陷 1：并发签名
# ==================================================================


class TestConcurrentSigning:
    """并发签名必须只有一个成功。"""

    def _make_non_pdr_order(self, client, app_db, auth, order_no: str) -> str:
        """造一个**非 PDR**、且**有完整报告**的病例。

        PDR 会触发双人复核守卫（另一条 403 路径），测不到签名竞态。
        报告必须字段完整，否则会先被 422 拦掉。
        """
        from app.models.entities import (
            DMELevel,
            ExamOrder,
            ExamStatus,
            ImageAsset,
            InferenceResult,
            Laterality,
            Report,
        )

        r = client.post(
            "/api/v1/orders",
            headers=auth,
            json={
                "patient": {
                    "name": f"并发测试患者{order_no[-2:]}",
                    "id_card": f"11010119900101{order_no[-4:]}",
                    "age": 58,
                    "hba1c": 8.6,
                },
                "apply_department": "内分泌门诊",
            },
        )
        assert r.status_code == 200, r.text
        order_id = r.json()["id"]

        # 影像（InferenceResult.image_id 是 NOT NULL）
        img = ImageAsset(
            order_id=order_id,
            eye=Laterality.RIGHT,
            storage_uri=f"/tmp/{order_no}.jpg",
            source_format="jpg",
        )
        app_db.add(img)
        app_db.flush()

        app_db.add(
            InferenceResult(
                order_id=order_id,
                image_id=img.id,
                model_version="heuristic-v1",
                kb_version="kb-v1",
                engine="heuristic",
                dr_grade=2,
                dme_level=DMELevel.NONE,
                confidence=0.9,
            )
        )
        app_db.flush()

        # 字段完整的报告（否则 check_report_completeness 会拦下）
        # report_no 有唯一约束 —— 加随机后缀避免重复跑时冲突
        report_no = f"RP{order_no}-{uuid4().hex[:8]}"
        app_db.add(
            Report(
                order_id=order_id,
                report_no=report_no,
                summary_line="未见明显视网膜病变",
                findings_text="双眼视网膜未见明显异常",
                patient_text="本次筛查未见明显异常",
                advice_text="建议每年复查",
                evidence_text="依据 4:2:1 法则",
                citations=[{"doc": "DRS-Guideline", "clause": "4.2", "text": "4:2:1 法则"}],
                kb_version="v1",
                model_version="heuristic",
            )
        )
        app_db.flush()

        order = app_db.get(ExamOrder, order_id)
        order.status = ExamStatus.DRAFT
        app_db.commit()
        return order_id

    def test_concurrent_sign_only_one_succeeds(self, client, app_db, auth):
        """两个医师并发签名 -> 必须**只有一个** 200，另一个 409。

        修复前：两个都 200，留下 2 条 signed=True 的复核记录。
        """
        from app.core.security import create_access_token
        from app.models.entities import User, UserRole

        order_id = self._make_non_pdr_order(client, app_db, auth, "ORD-RACE-1")

        # 造两个**不同**医师的令牌
        reviewers = (
            app_db.query(User)
            .filter(User.role.in_([UserRole.OPHTHALMOLOGIST, UserRole.READING_CENTER_DOCTOR]))
            .limit(5)
            .all()
        )
        assert len(reviewers) >= 2, "种子数据里需要至少两个复核医师"
        tokens = [create_access_token(u) for u in reviewers[:2]]

        results: list[tuple[int, str]] = []
        lock = threading.Lock()

        def do_sign(tok: str) -> None:
            from fastapi.testclient import TestClient

            from app.main import app

            c = TestClient(app)
            r = c.post(
                f"/api/v1/orders/{order_id}/review",
                headers={"Authorization": f"Bearer {tok}"},
                json={"action": "adopt", "signature": "SIGN"},
            )
            with lock:
                results.append((r.status_code, r.text))

        threads = [threading.Thread(target=do_sign, args=(t,)) for t in tokens]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        codes = sorted(c for c, _ in results)
        assert len(results) == 2, results
        # 关键断言：不能两个都成功
        assert codes.count(200) == 1, f"并发签名出现了多于一次成功: {codes}\n{results}"
        assert codes.count(409) == 1, f"第二个请求应被 409 拒绝: {codes}\n{results}"

    def test_only_one_signed_review_record(self, client, app_db, auth):
        """签名成功后**只能有 1 条** signed=True 的复核记录。

        修复前会出现 2 条（其中一条是孤儿 —— 签名被静默覆盖）。
        """
        from app.core.security import create_access_token
        from app.models.entities import ExamOrder, User, UserRole

        order_id = self._make_non_pdr_order(client, app_db, auth, "ORD-RACE-2")

        reviewers = (
            app_db.query(User)
            .filter(User.role.in_([UserRole.OPHTHALMOLOGIST, UserRole.READING_CENTER_DOCTOR]))
            .limit(5)
            .all()
        )
        tokens = [create_access_token(u) for u in reviewers[:2]]

        results: list[int] = []
        lock = threading.Lock()

        def do_sign(tok: str) -> None:
            from fastapi.testclient import TestClient

            from app.main import app

            c = TestClient(app)
            r = c.post(
                f"/api/v1/orders/{order_id}/review",
                headers={"Authorization": f"Bearer {tok}"},
                json={"action": "adopt", "signature": "SIGN"},
            )
            with lock:
                results.append(r.status_code)

        threads = [threading.Thread(target=do_sign, args=(t,)) for t in tokens]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        app_db.expire_all()
        order = app_db.get(ExamOrder, order_id)
        signed_records = [r for r in order.reviews if (r.payload or {}).get("signed")]
        assert len(signed_records) == 1, (
            f"应有且仅有 1 条签名复核记录，实际 {len(signed_records)} 条 —— "
            "说明出现了孤儿记录（签名被静默覆盖）"
        )

    def test_signed_report_rejects_second_review(self, client, app_db, auth):
        """报告签发后再复核 -> 409（顺序场景，FR-7-04 锁定）。"""
        from app.core.security import create_access_token
        from app.models.entities import User, UserRole

        order_id = self._make_non_pdr_order(client, app_db, auth, "ORD-RACE-3")

        reviewers = (
            app_db.query(User)
            .filter(User.role.in_([UserRole.OPHTHALMOLOGIST, UserRole.READING_CENTER_DOCTOR]))
            .limit(5)
            .all()
        )
        tokens = [create_access_token(u) for u in reviewers[:2]]

        r1 = client.post(
            f"/api/v1/orders/{order_id}/review",
            headers={"Authorization": f"Bearer {tokens[0]}"},
            json={"action": "adopt", "signature": "SIGN"},
        )
        assert r1.status_code == 200, r1.text

        r2 = client.post(
            f"/api/v1/orders/{order_id}/review",
            headers={"Authorization": f"Bearer {tokens[1]}"},
            json={"action": "adopt", "signature": "SIGN"},
        )
        assert r2.status_code == 409, f"第二个签名应被拒绝，实际 {r2.status_code}: {r2.text}"


class TestLockHelper:
    """行锁辅助函数本身的行为。"""

    def test_lock_helper_returns_none_for_missing(self, app_db):
        """不存在的订单返回 None（而不是抛异常）。"""
        from app.workflow.service import lock_order_for_review

        assert lock_order_for_review(app_db, "no-such-order") is None

    def test_lock_helper_is_noop_on_sqlite(self, client, app_db, auth):
        """SQLite 上不报错（不支持 FOR UPDATE，会被忽略）。

        SQLite 只用于本地开发与测试；生产是 PostgreSQL。
        """

        from app.workflow.service import lock_order_for_review

        r = client.post(
            "/api/v1/orders",
            headers=auth,
            json={
                "patient": {
                    "name": "行锁测试患者",
                    "id_card": "110101199001019999",
                    "age": 58,
                },
                "apply_department": "内分泌门诊",
            },
        )
        assert r.status_code == 200, r.text
        order_id = r.json()["id"]

        # 不抛异常就是通过 —— 重点是别把 SQLite 环境搞崩
        got = lock_order_for_review(app_db, order_id)
        assert got is not None
        assert got.id == order_id


class TestRowLockIsReal:
    """**确定性**验证：`lock_order_for_review` 真的会给行加锁。

    ## 为什么要单独测这个

    线程并发测试是**时序相关**的 —— 两个线程不一定真的重叠，
    于是「移除修复后测试仍然通过」，成了假阳性。

    这个用例直接调用**被测函数本身**，并检查它发出的 SQL 里带
    `FOR UPDATE`。这样：
    - 不依赖线程调度（确定性）
    - 真的在测 `lock_order_for_review`，而不是复刻一遍它的逻辑
    """

    def _make_order(self, client, auth, name: str, id_card: str) -> str:
        r = client.post(
            "/api/v1/orders",
            headers=auth,
            json={
                "patient": {"name": name, "id_card": id_card, "age": 58},
                "apply_department": "内分泌门诊",
            },
        )
        assert r.status_code == 200, r.text
        return r.json()["id"]

    def test_lock_helper_emits_for_update(self, client, app_db, auth):
        """被测函数发出的 SQL 必须含 FOR UPDATE。

        用 SQLAlchemy 的事件钩子**捕获实际执行的 SQL** ——
        这样测的是函数的真实行为，而不是复刻它的实现。
        """
        from sqlalchemy import event

        from app.workflow.service import lock_order_for_review

        bind = app_db.get_bind()
        if bind.dialect.name == "sqlite":
            pytest.skip("SQLite 不支持 FOR UPDATE")

        order_id = self._make_order(client, auth, "行锁SQL测试患者", "110101199001017777")

        captured: list[str] = []

        @event.listens_for(bind, "before_cursor_execute")
        def _record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
            if "exam_orders" in statement.lower():
                captured.append(statement)

        try:
            got = lock_order_for_review(app_db, order_id)
        finally:
            event.remove(bind, "before_cursor_execute", _record)

        assert got is not None
        assert got.id == order_id
        assert captured, "没有捕获到查 exam_orders 的 SQL"
        sql = captured[-1].upper()
        assert "FOR UPDATE" in sql, f"被测函数未发出 FOR UPDATE，实际 SQL: {captured[-1]}"

    def test_second_transaction_blocks_on_locked_row(self, client, app_db, auth):
        """第二个事务拿同一行的锁会被阻塞 -> 证明锁真的生效。

        事务 A 用**被测函数**拿锁（不提交），
        事务 B 再拿同一行的锁就应该被阻塞。
        """
        from sqlalchemy import select
        from sqlalchemy.orm import Session

        from app.models.entities import ExamOrder
        from app.workflow.service import lock_order_for_review

        bind = app_db.get_bind()
        if bind.dialect.name == "sqlite":
            pytest.skip("SQLite 不支持 FOR UPDATE，无法验证阻塞行为")

        order_id = self._make_order(client, auth, "行锁阻塞测试患者", "110101199001018888")

        # 事务 A：用被测函数拿锁，不提交
        conn_a = bind.connect()
        tx_a = conn_a.begin()
        session_a = Session(bind=conn_a)
        assert lock_order_for_review(session_a, order_id) is not None

        # 事务 B：拿同一行的锁 —— 应该被 A 阻塞
        conn_b = bind.connect()
        tx_b = conn_b.begin()
        got_lock = threading.Event()

        def try_lock():
            try:
                conn_b.execute(select(ExamOrder).where(ExamOrder.id == order_id).with_for_update())
                got_lock.set()
            except Exception:
                pass  # 超时/报错也算「没拿到锁」

        t = threading.Thread(target=try_lock, daemon=True)
        t.start()
        got_lock.wait(timeout=3)

        try:
            assert not got_lock.is_set(), (
                "第二个事务在第一个持锁期间就拿到了锁 —— 行锁没生效，并发签名仍会双双成功"
            )
        finally:
            session_a.rollback()
            session_a.close()
            tx_a.rollback()
            conn_a.close()
            tx_b.rollback()
            conn_b.close()
            t.join(timeout=5)


# ==================================================================
# 缺陷 2：SSE 端点鉴权
# ==================================================================


class TestTaskStreamAuth:
    """SSE 端点必须和其他任务端点一样要求认证。"""

    def test_stream_requires_auth(self, client):
        """未认证访问 SSE -> 401/403。"""
        r = client.get("/api/v1/tasks/whatever/stream")
        assert r.status_code in (401, 403), f"未认证不应放行，实际 {r.status_code}"

    def test_stream_with_auth_reaches_handler(self, client, auth):
        """带认证 -> 走到 handler（404 表示任务不存在，而非 401）。"""
        r = client.get("/api/v1/tasks/does-not-exist/stream", headers=auth)
        assert r.status_code == 404, f"应返回 404（任务不存在），实际 {r.status_code}: {r.text}"

    def test_other_task_endpoints_require_auth(self, client):
        """对照：其他任务端点本来就要求认证 —— 保证一致性。"""
        for path in ("/api/v1/tasks", "/api/v1/tasks/xyz", "/api/v1/tasks/backend"):
            r = client.get(path)
            assert r.status_code in (401, 403), f"{path} 未认证不应放行"


# ==================================================================
# 缺陷 3：CORS
# ==================================================================


class TestCorsConfiguration:
    """CORS 不能是「任意来源 + 带凭据」。"""

    def test_wildcard_origin_not_enabled_by_default(self):
        """默认配置里不含 `*`。"""
        from app.core.config import settings

        origins = [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()]
        assert "*" not in origins, f"默认 CORS 不应包含 '*': {origins}"

    def test_evil_origin_rejected(self, client):
        """任意第三方站点不应拿到允许凭据的 CORS 响应头。"""
        r = client.get(
            "/api/v1/health",
            headers={"Origin": "https://evil.example.com"},
        )
        allow_origin = r.headers.get("access-control-allow-origin")
        allow_creds = r.headers.get("access-control-allow-credentials")
        # 要么不给 CORS 头，要么不给凭据 —— 不能两个都给任意源
        assert not (allow_origin == "https://evil.example.com" and allow_creds == "true"), (
            f"任意源竟被允许带凭据: origin={allow_origin}, creds={allow_creds}"
        )

    def test_configured_origin_allowed(self, client):
        """配置内的来源仍然正常放行（别把功能改坏了）。"""
        from app.core.config import settings

        origins = [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()]
        if not origins or "*" in origins:
            pytest.skip("当前配置不含具体来源")
        r = client.get("/api/v1/health", headers={"Origin": origins[0]})
        assert r.headers.get("access-control-allow-origin") == origins[0]
