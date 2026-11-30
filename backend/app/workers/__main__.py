"""独立 worker 进程入口。

    python -m app.workers

与 API 进程内跑的 worker 语义相同，只是独立进程：
推理负载与接口隔离，可以独立扩容。

用法：
    python -m app.workers                 # 常驻 worker
    python -m app.workers --once          # 处理一个任务后退出（调试用）
"""

from __future__ import annotations

import argparse
import signal
import sys
import time

from app.core.logging import configure_logging, get_logger
from app.workers.queue import Worker, get_queue, inference_handler

configure_logging()
logger = get_logger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.workers", description="DR-Screen 推理 worker")
    parser.add_argument("--once", action="store_true", help="只处理一个任务后退出")
    parser.add_argument(
        "--namespace",
        default=None,
        help="队列命名空间（默认读 DR_QUEUE_NAMESPACE）",
    )
    args = parser.parse_args(argv)

    if args.namespace:
        from app.core.config import settings

        settings.queue_namespace = args.namespace

    queue = get_queue()
    worker = Worker(queue)
    worker.register("inference", inference_handler())

    if args.once:
        job = queue.claim(timeout=30)
        if job is None:
            logger.info("no_job_available")
            return 0
        logger.info("job_claimed", job_id=job.id, kind=job.kind)
        worker.handle(job)
        logger.info("job_done", job_id=job.id, processed=worker.processed, failed=worker.failed)
        return 0

    def _shutdown(signum, _frame):
        logger.info("worker_shutdown_signal", signal=signum)
        worker.stop()

    # signal.signal 只能在**主线程**注册。
    # 在线程里调用会抛 ValueError —— 单元测试里我们会在子线程里跑 main()，
    # 真实场景里 worker 也可能被库以线程方式启动。
    # 捕获这个异常并继续（只是失去 SIGTERM 的优雅退出能力）。
    try:
        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)
    except ValueError as exc:
        logger.warning("worker_signal_handler_unavailable", error=str(exc))

    logger.info("worker_starting", backend=queue.name)
    worker.start()
    try:
        while worker.running:
            time.sleep(0.5)
    except KeyboardInterrupt:  # pragma: no cover
        pass
    finally:
        worker.stop()
        logger.info("worker_stopped", processed=worker.processed, failed=worker.failed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
