"""应用日志（结构化，便于 Loki/ELK 采集）。"""

from __future__ import annotations

import logging
import sys

import structlog

from app.core.config import settings


def configure_logging(*, stream=None) -> None:
    """配置日志。

    `stream` 默认 stdout（容器环境惯例）。CLI 工具应传 `sys.stderr` ——
    否则日志会混进 JSON 输出里，把 `python -m app.migrate check | jq` 这类
    用法弄坏。

    实现要点：structlog 的 `WriteLoggerFactory` 会在**创建时**绑定文件，
    而 structlog 的 logger 有缓存（`cache_logger_on_first_use`）——
    重新 configure 之后，老的 logger 仍然写向旧的（可能已关闭的）流。
    所以这里用 `structlog.stdlib.LoggerFactory`：真正的写入交给标准库
    logging，输出流在**每次调用时**由 root handler 决定，
    重新 configure 立即生效。
    """
    log_stream = stream if stream is not None else sys.stdout
    level = logging.DEBUG if settings.debug else logging.INFO

    # 重置 root handler —— 让输出流立刻切到新的 stream
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(log_stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)
    root.setLevel(level)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.dev.ConsoleRenderer(colors=log_stream.isatty()),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str = "dr_screen"):
    return structlog.get_logger(name)
