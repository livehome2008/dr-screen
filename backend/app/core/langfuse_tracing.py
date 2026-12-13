"""Langfuse 追踪（RAG / LLM 可观测性，仅自建）。

## 设计原则

1. **只连本机自建**：默认 `http://127.0.0.1:3100`
   （`deploy/docker-compose.langfuse.yml`），不连云端。
2. **可降级**：自建未起、没装包或上报失败时 no-op，不阻断主链路。
3. **不改调用形态**：本仓 LLM 走 `httpx`，由本模块显式记 generation。

配置（`DR_` 前缀）：

| 变量 | 含义 |
|---|---|
| `LANGFUSE_ENABLED` | 开关，默认 true（自建就绪时） |
| `LANGFUSE_PUBLIC_KEY` | 项目公钥（compose 预置） |
| `LANGFUSE_SECRET_KEY` | 项目私钥（compose 预置） |
| `LANGFUSE_HOST` | 自建地址，默认 `http://127.0.0.1:3100` |
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass
class _NullObs:
    """未启用时的空观察对象。"""

    id: str | None = None
    trace_id: str | None = None

    def update(self, **_kwargs: Any) -> None:
        return None

    def end(self, **_kwargs: Any) -> None:
        return None


@dataclass
class TraceHandle:
    """一次 RAG 调用的顶层 trace。"""

    id: str | None = None
    _trace: Any = field(default=None, repr=False)

    def span(self, name: str, *, input: Any = None, metadata: dict | None = None) -> Any:
        if self._trace is None:
            return _NullObs(trace_id=self.id)
        try:
            return self._trace.span(name=name, input=input, metadata=metadata or {})
        except Exception as exc:  # pragma: no cover
            logger.warning("langfuse_span_failed", error=str(exc))
            return _NullObs(trace_id=self.id)

    def generation(
        self,
        name: str,
        *,
        model: str | None = None,
        input: Any = None,
        metadata: dict | None = None,
        model_parameters: dict | None = None,
    ) -> Any:
        if self._trace is None:
            return _NullObs(trace_id=self.id)
        try:
            return self._trace.generation(
                name=name,
                model=model,
                input=input,
                metadata=metadata or {},
                model_parameters=model_parameters or {},
            )
        except Exception as exc:  # pragma: no cover
            logger.warning("langfuse_generation_failed", error=str(exc))
            return _NullObs(trace_id=self.id)

    def update(self, **kwargs: Any) -> None:
        if self._trace is None:
            return
        try:
            self._trace.update(**kwargs)
        except Exception as exc:  # pragma: no cover
            logger.warning("langfuse_trace_update_failed", error=str(exc))


_client: Any | None = None
_client_failed = False
#: 当前请求上下文中的 trace（供 LLMClient 挂 generation）
_active_trace: TraceHandle | None = None


def enabled() -> bool:
    """是否应尝试上报。"""
    return bool(
        settings.langfuse_enabled
        and settings.langfuse_public_key
        and settings.langfuse_secret_key
    )


def get_client() -> Any | None:
    """懒加载 Langfuse 客户端；失败则永久降级为本进程 no-op。"""
    global _client, _client_failed
    if not enabled():
        return None
    if _client_failed:
        return None
    if _client is not None:
        return _client
    try:
        from langfuse import Langfuse

        _client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            host=settings.langfuse_host,
            enabled=True,
            environment=settings.env,
        )
        logger.info("langfuse_client_ready", host=settings.langfuse_host)
        return _client
    except Exception as exc:
        _client_failed = True
        logger.warning("langfuse_client_unavailable", error=str(exc))
        return None


def status() -> dict[str, Any]:
    """运维可读状态（不发起网络探测）。"""
    return {
        "enabled_flag": settings.langfuse_enabled,
        "configured": bool(settings.langfuse_public_key and settings.langfuse_secret_key),
        "active": enabled() and get_client() is not None and not _client_failed,
        "host": settings.langfuse_host,
        "package_failed": _client_failed,
    }


@contextlib.contextmanager
def trace(
    name: str,
    *,
    user_id: str | None = None,
    session_id: str | None = None,
    metadata: dict | None = None,
    tags: list[str] | None = None,
    input: Any = None,
) -> Iterator[TraceHandle]:
    """创建顶层 trace，并设为当前上下文（LLM 调用会挂到这条 trace 下）。"""
    global _active_trace
    client = get_client()
    handle = TraceHandle()
    previous = _active_trace
    if client is None:
        _active_trace = handle
        try:
            yield handle
        finally:
            _active_trace = previous
        return

    try:
        raw = client.trace(
            name=name,
            user_id=user_id,
            session_id=session_id,
            metadata=metadata or {},
            tags=tags or [],
            input=input,
        )
        handle = TraceHandle(id=getattr(raw, "id", None), _trace=raw)
    except Exception as exc:
        logger.warning("langfuse_trace_failed", error=str(exc))
        handle = TraceHandle()

    _active_trace = handle
    try:
        yield handle
    finally:
        _active_trace = previous
        try:
            client.flush()
        except Exception as exc:  # pragma: no cover
            logger.warning("langfuse_flush_failed", error=str(exc))


def current_trace() -> TraceHandle | None:
    return _active_trace


def record_generation(
    *,
    name: str,
    model: str,
    messages: list[dict[str, str]],
    output: str | None,
    metadata: dict | None = None,
    model_parameters: dict | None = None,
    level: str = "DEFAULT",
    status_message: str | None = None,
) -> None:
    """在当前 trace 下记录一次 LLM generation；无 active trace 则单独起一条。"""
    client = get_client()
    if client is None:
        return

    handle = _active_trace
    try:
        if handle is not None and handle._trace is not None:
            gen = handle.generation(
                name=name,
                model=model,
                input=messages,
                metadata=metadata,
                model_parameters=model_parameters,
            )
        else:
            # 孤立调用（测试/直接调 LLMClient）
            gen = client.generation(
                name=name,
                model=model,
                input=messages,
                metadata=metadata or {},
                model_parameters=model_parameters or {},
            )
        if hasattr(gen, "end"):
            gen.end(
                output=output,
                level=level,
                status_message=status_message,
            )
        elif hasattr(gen, "update"):
            gen.update(output=output, level=level, status_message=status_message)
    except Exception as exc:  # pragma: no cover
        logger.warning("langfuse_record_generation_failed", error=str(exc))


def reset_for_tests() -> None:
    """测试用：清掉单例与失败标志。"""
    global _client, _client_failed, _active_trace
    _client = None
    _client_failed = False
    _active_trace = None
