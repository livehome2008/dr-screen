"""周期任务调度器（失访预警扫描）。

## 为什么不用 Celery beat

本项目已经有一个 Redis 队列（`app.workers.queue`）。
再引入 Celery 意味着两套队列语义、两套重试逻辑、两套监控面板，
以及**一个新的部署组件**（对要私有化部署的医院系统是实打实的成本）。

这里的做法是：**一个纯 Python 的定时线程**，周期性提交一个
"扫描随访计划"的队列任务，由 worker 执行。

## 代价（必须说清楚）

**没有精确的 cron 语义。** 不是"每天 8:00 整"，而是
"每 N 秒检查一次，如果距上次扫描超过 M 分钟就跑一次"。
对失访预警这类"提前 14 天提醒"的场景，分钟级的偏差无所谓。
但如果将来要做"每天 8 点整生成日报"，这个调度器就不够了，
那时应该换 Celery beat 或系统 cron。

## 为什么默认关闭

与 PACS 服务端同理：长驻定时器在开发机/单元测试里默认拉起会
干扰测试（后台线程会写库）。生产用 `DR_ENABLE_FOLLOWUP_SCHEDULER=true` 打开。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass
class SchedulerStats:
    """调度器运行统计（供健康检查端点如实上报）。"""

    runs: int = 0
    errors: int = 0
    last_run_at: float | None = None
    last_error: str | None = None


class FollowUpScheduler:
    """失访预警扫描的定时线程。

    ## 单实例问题

    多副本部署时，每个副本都会跑这个定时器 ——
    会导致同一条随访计划被提醒多次。

    现在的处理方式是**幂等的**：`mark_reminded()` 把状态改成 `reminded`，
    下一次扫描就不会再选中它。所以多副本最多是"多扫几遍"，
    不会"多发几条提醒"。

    更严格的方案是加 Redis 分布式锁，那是另一个话题。
    """

    def __init__(
        self,
        *,
        interval_seconds: int = 3600,
        days_before: int | None = None,
        enabled: bool | None = None,
    ) -> None:
        self.interval_seconds = interval_seconds
        self.days_before = days_before if days_before is not None else settings.followup_days_before
        self.enabled = enabled if enabled is not None else settings.enable_followup_scheduler
        self.stats = SchedulerStats()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> list[dict]:
        """执行一次扫描。

        自己开会话、自己提交 —— 不能复用请求线程的会话。
        """
        from app.core.db import SessionLocal
        from app.followup.reminder import run_overdue_scan

        with SessionLocal() as db:
            results = run_overdue_scan(db, days_before=self.days_before)
            db.commit()
            return results

    def purge_challenges(self) -> int:
        """清理过期的二次验证挑战。

        ## 为什么这件事必须有

        `login_challenges` 表**每次需要 2FA 的登录都会写一行** ——
        包括验证失败的那次。过期挑战留着无害（验的时候会被拒），
        但表会**无限增长**：一天几万次登录就是几万行。

        而这个函数原本只有定义、没有调用方 —— 和本项目之前修过的
        几个缺陷同一个形状：**存在被当成了生效**。
        它自己写在 docstring 里的话更有说服力：
        "定期清理是必要的 —— 这张表每天都会写入。"

        挂在扫描器上是因为这个线程本来就在跑，
        顺手做掉比再拉一个线程便宜。
        """
        from app.core.db import SessionLocal
        from app.core.twofactor import purge_expired

        with SessionLocal() as db:
            removed = purge_expired(db)
            db.commit()
            return removed

    def _loop(self) -> None:
        logger.info(
            "followup_scheduler_starting",
            interval_seconds=self.interval_seconds,
            days_before=self.days_before,
        )
        while not self._stop.is_set():
            try:
                results = self.run_once()
                self.stats.runs += 1
                self.stats.last_run_at = time.time()
                if results:
                    logger.info("followup_scheduler_found", count=len(results))
                # 顺手清理过期的 2FA 挑战（同一线程，省一个）。
                # 失败不影响扫描 —— 两件事互不相干。
                try:
                    removed = self.purge_challenges()
                    if removed:
                        logger.info("two_factor_challenges_purged", count=removed)
                except Exception as exc:
                    logger.warning("two_factor_purge_failed", error=str(exc))
            except Exception as exc:
                # 调度器**不能死** —— 死了就再也不会有失访预警，
                # 而且不会有任何报错（静默失效）。
                self.stats.errors += 1
                self.stats.last_error = str(exc)
                logger.warning("followup_scheduler_failed", error=str(exc))
            # 用 Event.wait 而不是 time.sleep —— 前者能被 stop() 立刻打断。
            self._stop.wait(self.interval_seconds)
        logger.info("followup_scheduler_stopped", runs=self.stats.runs, errors=self.stats.errors)

    def start(self) -> None:
        if not self.enabled:
            logger.info("followup_scheduler_disabled")
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="dr-followup", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict:
        """健康检查用的状态快照。"""
        return {
            "enabled": self.enabled,
            "running": self.running,
            "interval_seconds": self.interval_seconds,
            "days_before": self.days_before,
            "runs": self.stats.runs,
            "errors": self.stats.errors,
            "last_error": self.stats.last_error,
        }


#: 全局单例（由 `app.main` 的 lifespan 启停）
scheduler = FollowUpScheduler()
