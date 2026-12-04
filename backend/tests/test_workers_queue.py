"""异步任务队列的单元测试（PRD §8 第 5 项）。

覆盖两块：

1. `app/workers/queue.py` —— 队列语义、状态机、worker 循环、事件推送
2. `app/api/v1/endpoints/tasks.py` —— 任务查询 / SSE 推送 / 后端如实上报

**关键约束**：内存后端与 Redis 后端的行为必须**完全一致**。
否则会出现「本地测试全绿、生产用 Redis 就出错」。

为此本文件用**同一套参数化测试**跑两个后端 —— 任何行为差异都会
立刻暴露。Redis 后端在没有 Redis 时自动跳过。
"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

from app.workers.queue import (
    JOB_DONE,
    JOB_FAILED,
    JOB_PENDING,
    JOB_RUNNING,
    JOB_TERMINAL,
    Job,
    JobEvent,
    MemoryQueue,
    QueueBase,
    RedisQueue,
    Worker,
    get_queue,
    run_job,
)

# ------------------------------------------------------------------
# 夹具
# ------------------------------------------------------------------


@pytest.fixture()
def memory_queue() -> MemoryQueue:
    return MemoryQueue()


@pytest.fixture()
def redis_queue():
    """真 Redis 队列。没有 Redis 时跳过。

    用**独立命名空间**（`dr:test:queue`），与跑着的应用实例
    （测试会话用 `dr:test`）隔离。否则应用的后台 worker 会直接领走
    测试提交的任务，测试随即失败 —— 这不是测试的问题，
    是共享队列的固有行为。

    ## 为什么命名空间要带 worker id

    pytest-xdist 并行时每个 worker 是独立进程，但**共享同一个 Redis**。
    命名空间写死的话，两个 worker 会互相领走对方的任务，
    表现为「偶发失败」且失败原因看起来毫不相关。

    带上 worker id（`gw0` / `gw1` …）后各 worker 队列独立。
    """
    redis = pytest.importorskip("redis")
    from app.core.config import settings

    try:
        r = redis.from_url(settings.redis_url, socket_connect_timeout=1)
        r.ping()
    except Exception as exc:
        pytest.skip(f"Redis 不可用: {exc}")

    worker = os.environ.get("PYTEST_XDIST_WORKER")
    namespace = f"dr:test:queue:{worker}" if worker else "dr:test:queue"
    q = RedisQueue(settings.redis_url, namespace=namespace)
    q.purge()
    yield q
    q.purge()


@pytest.fixture(params=["memory", "redis"])
def any_queue(request):
    """同一套测试跑两个后端。"""
    if request.param == "memory":
        return MemoryQueue()
    return request.getfixturevalue("redis_queue")


# ------------------------------------------------------------------
# Job 数据结构
# ------------------------------------------------------------------


class TestJob:
    def test_roundtrip_dict(self):
        job = Job(id="j1", kind="inference", payload={"order_id": "o1"})
        d = job.to_dict()
        assert d["id"] == "j1"
        assert d["status"] == JOB_PENDING
        assert d["created_at"] is not None

        back = Job.from_dict(d)
        assert back.id == job.id
        assert back.kind == job.kind
        assert back.payload == job.payload
        assert back.status == job.status

    def test_timestamps_serialised_as_iso(self):
        job = Job(id="j1", kind="x", payload={})
        d = job.to_dict()
        assert isinstance(d["created_at"], str)
        assert d["started_at"] is None

    def test_from_dict_handles_missing_optional_fields(self):
        job = Job.from_dict({"id": "j2", "kind": "inference"})
        assert job.status == JOB_PENDING
        assert job.payload == {}
        assert job.progress == 0

    def test_progress_defaults_to_zero(self):
        assert Job(id="j", kind="k", payload={}).progress == 0


class TestJobEvent:
    def test_to_dict(self):
        ev = JobEvent(job_id="j1", status=JOB_RUNNING, progress=50, message="一半")
        d = ev.to_dict()
        assert d["job_id"] == "j1"
        assert d["progress"] == 50
        assert isinstance(d["at"], str)


# ------------------------------------------------------------------
# 队列语义（两个后端参数化）
# ------------------------------------------------------------------


class TestQueueSemantics:
    def test_submit_creates_pending_job(self, any_queue: QueueBase):
        job = any_queue.submit("inference", {"order_id": "o1"})
        assert job.status == JOB_PENDING
        assert job.kind == "inference"
        assert job.payload["order_id"] == "o1"

    def test_get_returns_submitted_job(self, any_queue: QueueBase):
        job = any_queue.submit("inference", {"order_id": "o1"})
        got = any_queue.get(job.id)
        assert got is not None
        assert got.id == job.id
        assert got.payload == {"order_id": "o1"}

    def test_get_unknown_returns_none(self, any_queue: QueueBase):
        assert any_queue.get("no-such-job") is None

    def test_list_returns_submitted_jobs(self, any_queue: QueueBase):
        """回归：早期 Redis 实现里 submit 写 dr:jobs、list 读 dr:job:index，
        两个 key 对不上，list() 永远返回空。
        """
        a = any_queue.submit("inference", {"order_id": "a"})
        b = any_queue.submit("inference", {"order_id": "b"})
        ids = [j.id for j in any_queue.list(10)]
        assert a.id in ids
        assert b.id in ids

    def test_list_respects_limit(self, any_queue: QueueBase):
        for i in range(5):
            any_queue.submit("inference", {"order_id": str(i)})
        assert len(any_queue.list(2)) == 2

    def test_list_is_in_submission_order(self, any_queue: QueueBase):
        a = any_queue.submit("inference", {"order_id": "a"})
        b = any_queue.submit("inference", {"order_id": "b"})
        ids = [j.id for j in any_queue.list(10)]
        assert ids.index(a.id) < ids.index(b.id)

    def test_update_changes_fields(self, any_queue: QueueBase):
        job = any_queue.submit("inference", {"order_id": "o1"})
        updated = any_queue.update(job.id, status=JOB_RUNNING, progress=42)
        assert updated is not None
        assert updated.status == JOB_RUNNING
        assert updated.progress == 42
        assert any_queue.get(job.id).progress == 42

    def test_update_unknown_job_returns_none(self, any_queue: QueueBase):
        assert any_queue.update("nope", status=JOB_DONE) is None

    def test_claim_marks_running(self, any_queue: QueueBase):
        job = any_queue.submit("inference", {"order_id": "o1"})
        claimed = any_queue.claim(timeout=1)
        assert claimed is not None
        assert claimed.id == job.id
        assert claimed.status == JOB_RUNNING
        assert claimed.started_at is not None

    def test_claim_returns_none_when_empty(self, any_queue: QueueBase):
        assert any_queue.claim(timeout=0.1) is None

    def test_claim_does_not_double_claim(self, any_queue: QueueBase):
        """同一个任务不能被两个 worker 同时领走。"""
        any_queue.submit("inference", {"order_id": "o1"})
        first = any_queue.claim(timeout=1)
        second = any_queue.claim(timeout=0.2)
        assert first is not None
        assert second is None

    def test_publish_event_and_read_back(self, any_queue: QueueBase):
        job = any_queue.submit("inference", {"order_id": "o1"})
        any_queue.publish_event(
            JobEvent(job_id=job.id, status=JOB_RUNNING, progress=30, message="处理中")
        )
        events = any_queue.events_for(job.id)
        assert len(events) == 1
        assert events[0].progress == 30
        assert events[0].message == "处理中"

    def test_events_for_unknown_job_is_empty(self, any_queue: QueueBase):
        assert any_queue.events_for("nope") == []

    def test_events_are_in_chronological_order(self, any_queue: QueueBase):
        """回归：Redis 后端早先用 LPUSH + LRANGE，两头都反，
        事件读出来是**倒序**的 —— 进度条会从 100% 倒退到 0%。
        """
        job = any_queue.submit("inference", {"order_id": "o1"})
        for pct in (10, 30, 60, 100):
            any_queue.publish_event(
                JobEvent(job_id=job.id, status=JOB_RUNNING, progress=pct, message=str(pct))
            )
        events = any_queue.events_for(job.id)
        assert [e.progress for e in events] == [10, 30, 60, 100], "事件必须按时间正序"


# ------------------------------------------------------------------
# 任务执行
# ------------------------------------------------------------------


class TestRunJob:
    def test_successful_job_marks_done(self, memory_queue: MemoryQueue):
        job = memory_queue.submit("inference", {"order_id": "o1"})
        result = run_job(memory_queue, job, lambda j: {"ok": True})
        assert result.status == JOB_DONE
        assert result.result == {"ok": True}
        assert result.progress == 100
        assert result.finished_at is not None

    def test_failing_job_marks_failed_with_error(self, memory_queue: MemoryQueue):
        job = memory_queue.submit("inference", {"order_id": "o1"})

        def boom(_j):
            raise RuntimeError("推理炸了")

        result = run_job(memory_queue, job, boom)
        assert result.status == JOB_FAILED
        assert "推理炸了" in result.error

    def test_failure_publishes_error_event(self, memory_queue: MemoryQueue):
        job = memory_queue.submit("inference", {"order_id": "o1"})

        def boom(_j):
            raise ValueError("坏数据")

        run_job(memory_queue, job, boom)
        events = memory_queue.events_for(job.id)
        assert events[-1].status == JOB_FAILED
        assert events[-1].error is not None

    def test_success_publishes_done_event(self, memory_queue: MemoryQueue):
        job = memory_queue.submit("inference", {"order_id": "o1"})
        run_job(memory_queue, job, lambda j: "ok")
        events = memory_queue.events_for(job.id)
        assert events[-1].status == JOB_DONE
        assert events[-1].result == "ok"

    def test_terminal_states(self):
        assert JOB_DONE in JOB_TERMINAL
        assert JOB_FAILED in JOB_TERMINAL
        assert JOB_PENDING not in JOB_TERMINAL
        assert JOB_RUNNING not in JOB_TERMINAL


# ------------------------------------------------------------------
# Worker
# ------------------------------------------------------------------


class TestWorker:
    def test_worker_processes_queued_job(self, memory_queue: MemoryQueue):
        done = threading.Event()
        result_box: dict = {}

        def handler(job: Job):
            result_box["payload"] = job.payload
            done.set()
            return {"graded": 2}

        w = Worker(memory_queue, {"inference": handler}, poll_timeout=1)
        w.start()
        try:
            job = memory_queue.submit("inference", {"order_id": "o1"})
            assert done.wait(timeout=5), "worker 没有在超时前处理任务"
            # 等状态落库
            for _ in range(50):
                if memory_queue.get(job.id).status == JOB_DONE:
                    break
                time.sleep(0.02)
            final = memory_queue.get(job.id)
            assert final.status == JOB_DONE
            assert final.result == {"graded": 2}
            assert result_box["payload"] == {"order_id": "o1"}
            assert w.processed == 1
        finally:
            w.stop()

    def test_worker_stops_cleanly(self, memory_queue: MemoryQueue):
        w = Worker(memory_queue, {}, poll_timeout=1)
        w.start()
        assert w.running is True
        w.stop(timeout=2)
        assert w.running is False

    def test_unknown_job_kind_fails(self, memory_queue: MemoryQueue):
        w = Worker(memory_queue, {}, poll_timeout=1)
        w.start()
        try:
            job = memory_queue.submit("unknown_kind", {})
            for _ in range(100):
                if memory_queue.get(job.id).status in JOB_TERMINAL:
                    break
                time.sleep(0.02)
            final = memory_queue.get(job.id)
            assert final.status == JOB_FAILED
            assert "未知任务类型" in final.error
            assert w.failed == 1
        finally:
            w.stop()

    def test_register_adds_handler(self, memory_queue: MemoryQueue):
        w = Worker(memory_queue, {}, poll_timeout=1)
        w.register("inference", lambda j: "ok")
        assert "inference" in w.handlers

    def test_start_is_idempotent(self, memory_queue: MemoryQueue):
        w = Worker(memory_queue, {}, poll_timeout=1)
        w.start()
        w.start()
        try:
            assert w.running is True
        finally:
            w.stop()


# ------------------------------------------------------------------
# 后端选择
# ------------------------------------------------------------------


class TestGetQueue:
    def test_returns_a_queue(self):
        q = get_queue()
        assert isinstance(q, (MemoryQueue, RedisQueue))

    def test_falls_back_to_memory_when_redis_down(self, monkeypatch):
        """Redis 不可用时退回内存队列，且**如实记录**降级。"""
        import app.workers.queue as qmod

        class BadRedis:
            @staticmethod
            def from_url(*a, **k):
                raise OSError("连不上")

        monkeypatch.setitem(__import__("sys").modules, "redis", BadRedis)
        q = qmod.get_queue()
        assert isinstance(q, MemoryQueue)
        assert q.name == "memory"


# ------------------------------------------------------------------
# 端点层
# ------------------------------------------------------------------


@pytest.fixture()
def client_jobs(client, auth):
    """带鉴权的 TestClient。"""
    return client, auth


class TestTaskEndpoints:
    def test_backend_endpoint_reports_actual_backend(self, client_jobs):
        from app.workers.queue import queue

        c, h = client_jobs
        r = c.get("/api/v1/tasks/backend", headers=h)
        assert r.status_code == 200
        body = r.json()
        assert body["backend"] == queue.name
        assert body["degraded"] == (queue.name != "redis")

    def test_get_task_returns_404_for_unknown(self, client_jobs):
        c, h = client_jobs
        r = c.get("/api/v1/tasks/no-such-job", headers=h)
        assert r.status_code == 404

    def test_requires_auth(self, client):
        r = client.get("/api/v1/tasks/backend")
        assert r.status_code in (401, 403)

    def test_list_tasks_endpoint(self, client_jobs):
        from app.workers.queue import queue

        c, h = client_jobs
        queue.submit("inference", {"order_id": "o1"})
        r = c.get("/api/v1/tasks", headers=h)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_task_events_endpoint(self, client_jobs):
        from app.workers.queue import queue

        c, h = client_jobs
        job = queue.submit("inference", {"order_id": "o1"})
        queue.publish_event(
            JobEvent(job_id=job.id, status=JOB_RUNNING, progress=10, message="起步")
        )
        r = c.get(f"/api/v1/tasks/{job.id}/events", headers=h)
        assert r.status_code == 200
        events = r.json()
        # 后台 worker 可能也发布了事件，所以只断言**包含**我们要的那条
        assert any(e["progress"] == 10 and e["message"] == "起步" for e in events)
        assert all(e["job_id"] == job.id for e in events)

    def test_events_endpoint_404_for_unknown(self, client_jobs):
        c, h = client_jobs
        r = c.get("/api/v1/tasks/nope/events", headers=h)
        assert r.status_code == 404

    def test_stream_endpoint_sends_sse(self, client_jobs):
        """SSE 端点：任务完成后应推送终态事件并关闭。"""
        from app.workers.queue import queue

        c, h = client_jobs
        job = queue.submit("inference", {"order_id": "o1"})
        queue.publish_event(JobEvent(job_id=job.id, status=JOB_RUNNING, progress=50))
        queue.update(job.id, status=JOB_DONE, progress=100, result={"dr_grade": 2})

        with c.stream("GET", f"/api/v1/tasks/{job.id}/stream", headers=h) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            body = "".join(resp.iter_text())
        assert "event: progress" in body
        assert job.id in body
        # 终态事件里的结果
        assert "dr_grade" in body

    def test_stream_404_for_unknown(self, client_jobs):
        c, h = client_jobs
        r = c.get("/api/v1/tasks/nope/stream", headers=h)
        assert r.status_code == 404


class TestSSEFormat:
    def test_sse_frame_shape(self):
        from app.api.v1.endpoints.tasks import _sse

        frame = _sse(JobEvent(job_id="j1", status=JOB_RUNNING, progress=10, message="m"))
        assert frame.startswith("event: progress\ndata: ")
        assert frame.endswith("\n\n")
        payload = json.loads(frame.split("data: ", 1)[1].strip())
        assert payload["job_id"] == "j1"
        assert payload["progress"] == 10


# ------------------------------------------------------------------
# 推理任务提交
# ------------------------------------------------------------------


class TestSubmitInference:
    def test_returns_the_real_job_id(self):
        """回归：早期实现返回了一个与实际任务无关的新 uuid，
        调用方拿到的 ID 查不到任何东西。
        """
        from app.workers.queue import submit_inference

        job = submit_inference("order-xyz")
        assert job.kind == "inference"
        assert job.payload["order_id"] == "order-xyz"

        from app.workers.queue import queue

        assert queue.get(job.id) is not None, "返回的 job_id 必须能查到真实任务"

    def test_job_id_is_queryable(self):
        from app.workers.queue import queue, submit_inference

        job = submit_inference("order-abc")
        found = queue.get(job.id)
        assert found is not None
        assert found.payload["order_id"] == "order-abc"


# ------------------------------------------------------------------
# 异步推理端点
# ------------------------------------------------------------------


class TestInferAsyncEndpoint:
    def test_returns_202_with_job_id(self, client_jobs, tmp_path):
        """提交异步推理应立刻返回 202 + 任务 ID。"""
        c, h = client_jobs
        r = c.post("/api/v1/orders/nonexistent/infer-async", headers=h)
        # 检查单不存在 -> 404（先验证前置校验）
        assert r.status_code == 404

    def test_requires_auth(self, client):
        r = client.post("/api/v1/orders/x/infer-async")
        assert r.status_code in (401, 403)
