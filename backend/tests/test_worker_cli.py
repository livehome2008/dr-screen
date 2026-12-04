"""独立 worker 进程入口的单元测试（`python -m app.workers`）。

覆盖 CLI 的两种模式：
- `--once`：领一个任务处理完就退出（调试用）
- 常驻模式：起线程、收信号、优雅退出

用内存队列，不依赖 Redis。
"""

from __future__ import annotations

import threading

from app.workers.__main__ import main
from app.workers.queue import JOB_DONE, JOB_FAILED, JOB_PENDING, MemoryQueue, Worker


class TestWorkerOnceMode:
    def test_no_job_exits_cleanly(self, monkeypatch):
        """队列为空时正常退出（返回 0），不报错。"""
        q = MemoryQueue()
        monkeypatch.setattr("app.workers.__main__.get_queue", lambda: q)

        # `--claim-timeout 0`：队列本来就是空的，没必要等满默认的 30 秒。
        # 这条用例测的是「空队列时干净退出」，不是「等 30 秒」。
        assert main(["--once", "--claim-timeout", "0"]) == 0

    def test_processes_one_pending_job(self, monkeypatch):
        q = MemoryQueue()
        monkeypatch.setattr("app.workers.__main__.get_queue", lambda: q)

        handled: list[str] = []

        def handler(job):
            handled.append(job.id)
            return {"ok": True}

        # 把 handler 换成假的：CLI 内部会注册 inference_handler，
        # 这里直接替换模块级的 inference_handler
        monkeypatch.setattr("app.workers.__main__.inference_handler", lambda: handler)

        job = q.submit("inference", {"order_id": "o1"})
        assert main(["--once"]) == 0
        assert handled == [job.id]
        assert q.get(job.id).status == JOB_DONE

    def test_failed_job_is_recorded(self, monkeypatch):
        q = MemoryQueue()
        monkeypatch.setattr("app.workers.__main__.get_queue", lambda: q)

        def handler(job):
            raise RuntimeError("炸了")

        monkeypatch.setattr("app.workers.__main__.inference_handler", lambda: handler)

        job = q.submit("inference", {"order_id": "o1"})
        assert main(["--once"]) == 0
        assert q.get(job.id).status == JOB_FAILED
        assert "炸了" in q.get(job.id).error


class TestWorkerNamespaceOption:
    def test_namespace_argument_overrides_setting(self, monkeypatch):
        from app.core.config import settings

        q = MemoryQueue()
        monkeypatch.setattr("app.workers.__main__.get_queue", lambda: q)

        original = settings.queue_namespace
        try:
            # 空队列 -> `--claim-timeout 0` 立即返回，不浪费 30 秒。
            main(["--once", "--namespace", "dr:custom", "--claim-timeout", "0"])
            assert settings.queue_namespace == "dr:custom"
        finally:
            settings.queue_namespace = original


class TestWorkerDaemonMode:
    def test_starts_and_stops(self, monkeypatch):
        """常驻模式能起来也能停 —— 不留悬挂线程。

        主循环是 `while worker.running: sleep(0.5)`，
        所以用一个「跑一轮就停」的假 Worker 来驱动循环。
        """
        q = MemoryQueue()
        monkeypatch.setattr("app.workers.__main__.get_queue", lambda: q)
        monkeypatch.setattr("app.workers.__main__.inference_handler", lambda: lambda job: None)

        class FakeWorker:
            """跑一轮就报告 not running 的假 worker。"""

            def __init__(self, *_a, **_k):
                self._n = 0

            def register(self, *_a, **_k):
                return None

            def start(self):
                return None

            def stop(self, *_a, **_k):
                return None

            @property
            def running(self):
                self._n += 1
                return self._n <= 1  # 第二轮就退出

            processed = 0
            failed = 0

        monkeypatch.setattr("app.workers.__main__.Worker", FakeWorker)

        result: list[int] = []
        t = threading.Thread(target=lambda: result.append(main([])))
        t.start()
        t.join(timeout=10)
        assert not t.is_alive(), "worker 进程没有退出"
        assert result == [0]

    def test_signal_registration_failure_is_not_fatal(self, monkeypatch):
        """在非主线程里跑 main() 不应崩溃 ——
        signal.signal 只能在主线程注册，失败时要继续跑。
        """
        q = MemoryQueue()
        monkeypatch.setattr("app.workers.__main__.get_queue", lambda: q)
        monkeypatch.setattr("app.workers.__main__.inference_handler", lambda: lambda job: None)

        def boom(*_a, **_k):
            raise ValueError("signal only works in main thread")

        monkeypatch.setattr("app.workers.__main__.signal.signal", boom)

        class FakeWorker:
            def __init__(self, *_a, **_k):
                self._n = 0

            def register(self, *_a, **_k):
                return None

            def start(self):
                return None

            def stop(self, *_a, **_k):
                return None

            @property
            def running(self):
                self._n += 1
                return self._n <= 1

            processed = 0
            failed = 0

        monkeypatch.setattr("app.workers.__main__.Worker", FakeWorker)

        result: list[int] = []
        t = threading.Thread(target=lambda: result.append(main([])))
        t.start()
        t.join(timeout=10)
        assert not t.is_alive()
        assert result == [0]


class TestWorkerHandle:
    def test_handle_unknown_kind_fails_job(self):
        q = MemoryQueue()
        w = Worker(q, {})
        job = q.submit("unknown", {})
        w.handle(job)
        assert q.get(job.id).status == JOB_FAILED
        assert "未知任务类型" in q.get(job.id).error

    def test_handle_success_increments_processed(self):
        q = MemoryQueue()
        w = Worker(q, {"inference": lambda job: "ok"})
        job = q.submit("inference", {})
        w.handle(job)
        assert w.processed == 1
        assert w.failed == 0
        assert q.get(job.id).status == JOB_DONE

    def test_handle_failure_increments_failed(self):
        q = MemoryQueue()
        w = Worker(q, {"inference": lambda job: 1 / 0})
        job = q.submit("inference", {})
        w.handle(job)
        assert w.failed == 1
        assert w.processed == 0
        assert q.get(job.id).status == JOB_FAILED


class TestWorkerStop:
    def test_stop_is_safe_without_start(self):
        q = MemoryQueue()
        w = Worker(q, {})
        w.stop()
        assert w.running is False

    def test_processed_job_leaves_no_pending(self):
        """处理完的任务不应再留在 pending 状态。"""
        q = MemoryQueue()
        w = Worker(q, {"inference": lambda job: "ok"})
        job = q.submit("inference", {})
        assert q.get(job.id).status == JOB_PENDING
        w.handle(job)
        assert q.get(job.id).status == JOB_DONE
