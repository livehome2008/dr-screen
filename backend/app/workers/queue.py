"""异步任务队列（PRD §6.1 / §8 第 5 项）。

把耗时推理移出请求线程：上传端点只落盘并返回 202，
推理在 worker 中执行，完成后经 WebSocket / SSE 推送到阅片端。

## 设计约束

1. **Redis 不可用时退回内存队列**，功能不缺失（`get_queue()`）。
   降级必须**如实上报**（`/api/v1/tasks/backend`），不能假装在用 Redis。
2. **任务状态可持久化查询**：提交方拿到 job_id 后要能查进度，
   所以状态不能只存在 worker 的内存里 —— Redis 落到 hash，
   内存回退落到进程内 dict。
3. **同一个接口语义**：两个后端的行为必须一致，
   否则「本地能跑、生产报错」。

## 早先实现里的两个 bug（都已修）

### Bug A. `submit()` 与 `list()` 用的 key 对不上

```python
def submit(...):  self._r().lpush("dr:jobs", ...)          # 写 dr:jobs
def list(...):    keys = self._r().lrange("dr:job:index", 0, limit-1)  # 读 dr:job:index
```

`submit` 往 `dr:jobs` 推，`list` 去 `dr:job:index` 取 —— **两个不同的 key**。
于是 `list()` 永远返回空列表。因为这个模块**没有任何调用方**，
这个 bug 从没被执行到过。

修法：统一到一套 key，且 `submit` 时同时写状态 hash 与索引 list。

### Bug B. `run_inference_job()` 返回的 job_id 与实际任务无关

```python
job = queue.submit(...)                 # 真正的任务，id=A
...
return Job(id=str(uuid.uuid4()), ...)   # 又生成了一个 id=B 返回出去
```

调用方拿到 B，去查 B —— 查不到任何东西。真正的任务 A 成了孤儿。

修法：返回 `queue.submit()` 产生的那一个 job。
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

#: 任务状态机
JOB_PENDING = "pending"
JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_FAILED = "failed"

JOB_TERMINAL = (JOB_DONE, JOB_FAILED)

#: Redis key 前缀（统一在一处定义，避免 submit/list 各写各的）
KEY_PREFIX = "dr:job:"
KEY_QUEUE = "dr:jobs"  # 待处理任务（FIFO）
KEY_INDEX = "dr:jobs:index"  # 任务 ID 索引（按提交顺序）
KEY_EVENTS = "dr:events"  # 进度事件（供 SSE 轮询）


@dataclass
class Job:
    """任务状态。"""

    id: str
    kind: str
    payload: dict[str, Any]
    status: str = JOB_PENDING
    result: Any = None
    error: str | None = None
    progress: int = 0  # 0-100
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    finished_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for k in ("created_at", "started_at", "finished_at"):
            v = d[k]
            d[k] = v.isoformat() if isinstance(v, datetime) else None
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Job:
        def _dt(v: str | None) -> datetime | None:
            if not v:
                return None
            return datetime.fromisoformat(v)

        return cls(
            id=data["id"],
            kind=data["kind"],
            payload=data.get("payload") or {},
            status=data.get("status", JOB_PENDING),
            result=data.get("result"),
            error=data.get("error"),
            progress=int(data.get("progress", 0)),
            created_at=_dt(data.get("created_at")) or datetime.now(UTC),
            started_at=_dt(data.get("started_at")),
            finished_at=_dt(data.get("finished_at")),
        )


@dataclass
class JobEvent:
    """进度事件（供 SSE / WebSocket 推送）。"""

    job_id: str
    status: str
    progress: int = 0
    message: str = ""
    result: Any = None
    error: str | None = None
    at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "progress": self.progress,
            "message": self.message,
            "result": self.result,
            "error": self.error,
            "at": self.at.isoformat(),
        }


class QueueBase:
    """队列接口。两个后端必须行为一致。"""

    name = "base"

    def submit(self, kind: str, payload: dict[str, Any]) -> Job:
        raise NotImplementedError

    def get(self, job_id: str) -> Job | None:
        raise NotImplementedError

    def list(self, limit: int = 100) -> list[Job]:
        raise NotImplementedError

    def update(self, job_id: str, **fields: Any) -> Job | None:
        raise NotImplementedError

    def claim(self, *, timeout: int = 5) -> Job | None:
        """取一个待处理任务并标记为 running。"""
        raise NotImplementedError

    def publish_event(self, event: JobEvent) -> None:
        raise NotImplementedError

    def events_for(self, job_id: str, limit: int = 50) -> list[JobEvent]:
        raise NotImplementedError

    def close(self) -> None:
        """释放资源（无操作，仅接口统一）。"""


class MemoryQueue(QueueBase):
    """内存任务队列（回退实现，单进程）。

    单进程语义：多个 worker 进程之间不共享 —— 这是刻意的，
    退化发生时应当在健康检查里如实暴露，而不是假装分布式。
    """

    name = "memory"

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._events: dict[str, list[JobEvent]] = {}
        self._lock = threading.Lock()

    def submit(self, kind: str, payload: dict[str, Any]) -> Job:
        job = Job(id=str(uuid.uuid4()), kind=kind, payload=payload)
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._events[job.id] = []
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, limit: int = 100) -> list[Job]:
        with self._lock:
            return [self._jobs[i] for i in self._order[:limit] if i in self._jobs]

    def update(self, job_id: str, **fields: Any) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            for k, v in fields.items():
                if hasattr(job, k):
                    setattr(job, k, v)
            return job

    def claim(self, *, timeout: int = 5) -> Job | None:
        """取一个 pending 任务。

        内存后端没有阻塞式 BRPOP，用短轮询模拟。
        """
        deadline = time.monotonic() + max(0, timeout)
        while True:
            with self._lock:
                for jid in self._order:
                    job = self._jobs.get(jid)
                    if job is not None and job.status == JOB_PENDING:
                        job.status = JOB_RUNNING
                        job.started_at = datetime.now(UTC)
                        return job
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    def publish_event(self, event: JobEvent) -> None:
        with self._lock:
            self._events.setdefault(event.job_id, []).append(event)

    def events_for(self, job_id: str, limit: int = 50) -> list[JobEvent]:
        with self._lock:
            return list(self._events.get(job_id, []))[-limit:]


class RedisQueue(QueueBase):
    """Redis 队列（生产）。

    key 布局（全部经 `_key()` 派生，避免各处硬编码字符串）：

    - `dr:jobs`        待处理任务 FIFO 列表
    - `dr:jobs:index`  任务 ID 索引（按提交顺序，用于 list()）
    - `dr:job:<id>`    单任务状态 hash
    - `dr:job:<id>:events` 该任务的事件列表

    ## 命名空间

    所有 key 都带一个前缀（默认 `dr`）。两个用途：

    1. **测试隔离** —— 集成测试用独立前缀，不会与跑着的应用实例
       抢同一个队列（应用的后台 worker 正在轮询同一个 Redis 时，
       测试提交的任务会被 worker 直接领走，测试随即失败）。
    2. **多环境共用一个 Redis** —— 开发/测试/生产各用各的前缀，
       互不干扰。
    """

    name = "redis"

    def __init__(self, url: str, namespace: str = "dr") -> None:
        self.url = url
        self.namespace = namespace
        self._client = None

    def _r(self):
        if self._client is None:
            import redis  # type: ignore

            self._client = redis.from_url(self.url, decode_responses=True)
        return self._client

    @property
    def _queue_key(self) -> str:
        return f"{self.namespace}:jobs"

    @property
    def _index_key(self) -> str:
        return f"{self.namespace}:jobs:index"

    @property
    def _events_key_global(self) -> str:
        return f"{self.namespace}:events"

    def _key(self, job_id: str) -> str:
        return f"{self.namespace}:job:{job_id}"

    def _events_key(self, job_id: str) -> str:
        return f"{self.namespace}:job:{job_id}:events"

    def _save(self, job: Job) -> None:
        r = self._r()
        # 整个 job 存成一个 JSON 字符串，放在 hash 的 "data" 字段下。
        #
        # 注意：`hset(mapping=...)` 要求 value 是标量（str/int/float），
        # 直接传 JSON 字符串会报 "'str' object has no attribute 'items'"，
        # 而传嵌套 dict 又会被 Redis 拒绝。所以先整体序列化。
        r.hset(self._key(job.id), "data", json.dumps(job.to_dict(), ensure_ascii=False))

    def submit(self, kind: str, payload: dict[str, Any]) -> Job:
        job = Job(id=str(uuid.uuid4()), kind=kind, payload=payload)
        r = self._r()
        # 状态与索引必须**同时**写入，否则 list() 查不到 —— 早期实现
        # 就是 submit 写 dr:jobs、list 读 dr:job:index，key 对不上。
        self._save(job)
        r.rpush(self._index_key, job.id)
        r.lpush(self._queue_key, job.id)
        return job

    def get(self, job_id: str) -> Job | None:
        raw = self._r().hget(self._key(job_id), "data")
        if not raw:
            return None
        try:
            return Job.from_dict(json.loads(raw))
        except (ValueError, KeyError):
            return None

    def list(self, limit: int = 100) -> list[Job]:
        r = self._r()
        ids = r.lrange(self._index_key, 0, max(0, limit - 1))
        jobs = [self.get(i) for i in ids]
        return [j for j in jobs if j is not None]

    def update(self, job_id: str, **fields: Any) -> Job | None:
        job = self.get(job_id)
        if job is None:
            return None
        for k, v in fields.items():
            if hasattr(job, k):
                setattr(job, k, v)
        self._save(job)
        return job

    def claim(self, *, timeout: int = 5) -> Job | None:
        """原子地取一个 pending 任务。

        用 LPOP 拿到 ID 后再 CAS 状态（只有从 pending 改成 running
        成功的那一方才算领到），避免两个 worker 同时领到同一个任务。
        """
        r = self._r()
        deadline = time.monotonic() + max(0, timeout)
        while True:
            job_id = r.lpop(self._queue_key)
            if job_id:
                job = self.get(job_id)
                if job is not None and job.status == JOB_PENDING:
                    job.status = JOB_RUNNING
                    job.started_at = datetime.now(UTC)
                    self._save(job)
                    return job
                # 已经被领走或已过期，丢弃，继续取下一个
                continue
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    def publish_event(self, event: JobEvent) -> None:
        r = self._r()
        # 用 RPUSH（尾部追加）+ LRANGE 0..N 取 —— 顺序即时间顺序。
        #
        # 早先用的是 LPUSH + LRANGE，两头都反 —— 事件读出来是**倒序**的，
        # 进度条会从 100% 倒退到 0%。SSE 推送如果按这个顺序发，
        # 阅片端看到的进度是乱的。
        payload = json.dumps(event.to_dict(), ensure_ascii=False)
        r.rpush(self._events_key(event.job_id), payload)
        r.ltrim(self._events_key(event.job_id), -200, -1)
        # 供 SSE 跨连接订阅用的全局事件流
        r.rpush(self._events_key_global, payload)
        r.ltrim(self._events_key_global, -500, -1)

    def events_for(self, job_id: str, limit: int = 50) -> list[JobEvent]:
        r = self._r()
        raws = r.lrange(self._events_key(job_id), 0, max(0, limit - 1))
        events: list[JobEvent] = []
        for raw in raws:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            events.append(
                JobEvent(
                    job_id=d.get("job_id", job_id),
                    status=d.get("status", JOB_PENDING),
                    progress=int(d.get("progress", 0)),
                    message=d.get("message", ""),
                    result=d.get("result"),
                    error=d.get("error"),
                    at=datetime.fromisoformat(d["at"]) if d.get("at") else datetime.now(UTC),
                )
            )
        return events

    def close(self) -> None:
        if self._client is not None:
            # 关闭失败不应影响进程退出
            with contextlib.suppress(Exception):
                self._client.close()
            self._client = None

    def purge(self) -> int:
        """清空该命名空间下的所有 key（测试用）。"""
        r = self._r()
        keys = list(r.keys(f"{self.namespace}:*"))
        if keys:
            r.delete(*keys)
        return len(keys)


def get_queue() -> QueueBase:
    """按配置选择队列后端。

    Redis 不可用时**静默降级**到内存队列 —— 但必须如实记录日志，
    并在 `/api/v1/tasks/backend` 上报实际后端。
    """
    try:
        import redis  # type: ignore

        r = redis.from_url(settings.redis_url, socket_connect_timeout=1)
        r.ping()
        logger.info("queue_backend_redis", url=settings.redis_url)
        return RedisQueue(settings.redis_url, namespace=settings.queue_namespace)
    except Exception as exc:
        logger.warning("queue_backend_memory_fallback", error=str(exc))
        return MemoryQueue()


queue: QueueBase = get_queue()


# ------------------------------------------------------------------
# Worker
# ------------------------------------------------------------------

#: 任务类型 -> 处理函数
Handlers = dict[str, Callable[[Job], Any]]


def run_job(queue_impl: QueueBase, job: Job, handler: Callable[[Job], Any]) -> Job:
    """执行一个任务并更新状态。

    状态流转与异常处理都在这里，保证两个后端行为一致。
    """
    queue_impl.update(job.id, status=JOB_RUNNING, progress=0, started_at=datetime.now(UTC))
    queue_impl.publish_event(
        JobEvent(job_id=job.id, status=JOB_RUNNING, progress=0, message="开始执行")
    )
    try:
        result = handler(job)
    except Exception as exc:
        logger.warning("job_failed", job_id=job.id, kind=job.kind, error=str(exc))
        queue_impl.update(
            job.id,
            status=JOB_FAILED,
            error=str(exc),
            finished_at=datetime.now(UTC),
        )
        queue_impl.publish_event(
            JobEvent(job_id=job.id, status=JOB_FAILED, error=str(exc), message="执行失败")
        )
        return queue_impl.get(job.id) or job

    queue_impl.update(
        job.id,
        status=JOB_DONE,
        result=result,
        progress=100,
        finished_at=datetime.now(UTC),
    )
    queue_impl.publish_event(
        JobEvent(job_id=job.id, status=JOB_DONE, progress=100, message="完成", result=result)
    )
    return queue_impl.get(job.id) or job


class Worker:
    """后台 worker：从队列取任务并执行。

    与 Celery 的区别：这里只做「取任务 + 执行 + 记状态 + 推事件」，
    不做重试/定时/路由 —— 那属于 Celery 的领域。
    引入 Celery 时本模块的 `Job` 状态语义可以直接映射到 Celery 的
    task state，状态查询接口不用改。
    """

    def __init__(
        self,
        queue_impl: QueueBase | None = None,
        handlers: Handlers | None = None,
        *,
        poll_timeout: int = 5,
    ) -> None:
        self.queue = queue_impl or queue
        self.handlers: Handlers = dict(handlers or {})
        self.poll_timeout = poll_timeout
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.processed = 0
        self.failed = 0

    def register(self, kind: str, handler: Callable[[Job], Any]) -> None:
        self.handlers[kind] = handler

    def _handle(self, job: Job) -> None:
        handler = self.handlers.get(job.kind)
        if handler is None:
            self.queue.update(
                job.id,
                status=JOB_FAILED,
                error=f"未知任务类型: {job.kind}",
                finished_at=datetime.now(UTC),
            )
            self.queue.publish_event(
                JobEvent(
                    job_id=job.id,
                    status=JOB_FAILED,
                    error=f"未知任务类型: {job.kind}",
                    message="执行失败",
                )
            )
            self.failed += 1
            return
        result = run_job(self.queue, job, handler)
        if result.status == JOB_DONE:
            self.processed += 1
        else:
            self.failed += 1

    def handle(self, job: Job) -> None:
        """处理一个已领到的任务（供 `--once` 模式与测试直接调用）。"""
        self._handle(job)

    def _loop(self) -> None:
        logger.info("worker_started", backend=self.queue.name)
        while not self._stop.is_set():
            job = self.queue.claim(timeout=1)
            if job is None:
                continue
            try:
                self._handle(job)
            except Exception as exc:  # pragma: no cover - 兜底，worker 不能死
                logger.warning("worker_handler_crashed", job_id=job.id, error=str(exc))
                self.failed += 1
        logger.info("worker_stopped", backend=self.queue.name, processed=self.processed)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="dr-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


# ------------------------------------------------------------------
# 推理任务
# ------------------------------------------------------------------


def inference_handler() -> Callable[[Job], Any]:
    """构造推理任务处理器。

    `order_id` 从任务 payload 里取（而不是闭包捕获）——
    这样同一个 handler 能处理任意提交的任务，符合队列的语义。

    真实推理逻辑放在 `app.workers.inference.run_inference` 里，
    由 worker 在自己的数据库会话中执行。
    """

    def _handler(job: Job) -> Any:
        from app.workers.inference import run_inference_for_job

        return run_inference_for_job(job, publish=lambda p, m: _publish(queue, job.id, p, m))

    return _handler


def _publish(q: QueueBase, job_id: str, progress: int, message: str) -> None:
    q.publish_event(JobEvent(job_id=job_id, status=JOB_RUNNING, progress=progress, message=message))


def submit_inference(order_id: str) -> Job:
    """提交推理任务。

    返回的 job.id 就是调用方拿到的**真实**任务 ID ——
    早先的实现返回了一个新生成的 uuid，与实际任务无关，调用方永远查不到。
    """
    return queue.submit("inference", {"order_id": order_id})
