"""异步任务端点（PRD §8 第 5 项）。

- `POST /api/v1/orders/{id}/infer-async` 提交推理任务（202）
- `GET  /api/v1/tasks/{job_id}` 查询任务状态
- `GET  /api/v1/tasks/{job_id}/stream` SSE 推送进度
- `GET  /api/v1/tasks` 列出任务
- `GET  /api/v1/tasks/backend` 上报**实际**队列后端

## 为什么用 SSE 而不是 WebSocket

阅片端只需要「服务端 -> 客户端」单向进度通知，不需要客户端上行消息。
SSE 走普通 HTTP，自带断线重连，浏览器端 `EventSource` 直接用，
不需要额外的 WS 库与鉴权握手。

需要双向交互时再上 WebSocket —— 那时本模块的 `JobEvent` 结构可以直接复用。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.api.schemas import TaskEventOut, TaskOut
from app.core.logging import get_logger
from app.core.security import get_current_user
from app.models.entities import User
from app.workers.queue import JOB_TERMINAL, JobEvent, queue

logger = get_logger(__name__)
router = APIRouter(prefix="/tasks", tags=["tasks"])

#: SSE 轮询间隔（秒）
POLL_INTERVAL = 0.5
#: SSE 最长保持时间（秒）—— 防止连接无限挂起
MAX_STREAM_SECONDS = 300


def _job_to_out(job_id: str) -> TaskOut:
    job = queue.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return TaskOut(
        job_id=job.id,
        kind=job.kind,
        status=job.status,
        progress=job.progress,
        result=job.result,
        error=job.error,
        created_at=job.created_at.isoformat() if job.created_at else None,
        started_at=job.started_at.isoformat() if job.started_at else None,
        finished_at=job.finished_at.isoformat() if job.finished_at else None,
        backend=queue.name,
    )


@router.get("/backend")
def backend_info(user: User = Depends(get_current_user)) -> dict[str, Any]:
    """上报**实际**队列后端。

    Redis 不可用时会退回内存队列 —— 这个接口必须如实反映当前后端，
    不能让运维以为自己在用分布式队列。
    """
    return {
        "backend": queue.name,
        "degraded": queue.name != "redis",
    }


@router.get("/{job_id}", response_model=TaskOut)
def get_task(job_id: str, user: User = Depends(get_current_user)) -> TaskOut:
    """查询任务状态。"""
    return _job_to_out(job_id)


@router.get("", response_model=list[TaskOut])
def list_tasks(
    limit: int = Query(50, ge=1, le=500),
    user: User = Depends(get_current_user),
) -> list[TaskOut]:
    """列出任务（按提交顺序）。"""
    return [
        TaskOut(
            job_id=j.id,
            kind=j.kind,
            status=j.status,
            progress=j.progress,
            result=j.result,
            error=j.error,
            created_at=j.created_at.isoformat() if j.created_at else None,
            started_at=j.started_at.isoformat() if j.started_at else None,
            finished_at=j.finished_at.isoformat() if j.finished_at else None,
            backend=queue.name,
        )
        for j in queue.list(limit)
    ]


@router.get("/{job_id}/events", response_model=list[TaskEventOut])
def task_events(
    job_id: str,
    limit: int = Query(50, ge=1, le=200),
    user: User = Depends(get_current_user),
) -> list[TaskEventOut]:
    """查询已记录的任务事件（轮询式客户端用这个）。"""
    if queue.get(job_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return [
        TaskEventOut(
            job_id=e.job_id,
            status=e.status,
            progress=e.progress,
            message=e.message,
            result=e.result,
            error=e.error,
            at=e.at.isoformat(),
        )
        for e in queue.events_for(job_id, limit)
    ]


@router.get("/{job_id}/stream")
async def stream_task(
    job_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    """SSE 推送任务进度。

    事件流在任务进入终态（done / failed）后自动关闭。

    ## 为什么这里要认证

    本模块其他端点都有 `Depends(get_current_user)`，唯独这里原先没有 ——
    属于遗漏，不是设计。SSE 流会推送任务结果，其中包含分级与病灶信息，
    属于患者数据；未授权访问等于绕过 RBAC 直接拿到 PHI。

    注意浏览器 `EventSource` **不能自定义请求头**，所以前端无法用
    `Authorization: Bearer` 头。认证只能靠 cookie 或查询参数 ——
    目前前端没有用 SSE，这里先保证后端默认拒绝未认证访问。
    """
    if queue.get(job_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")

    async def _gen() -> AsyncIterator[str]:
        elapsed = 0.0
        seen = 0
        while elapsed < MAX_STREAM_SECONDS:
            if await request.is_disconnected():
                break
            events = queue.events_for(job_id, limit=100)
            # 只推没推过的事件
            for ev in events[seen:]:
                yield _sse(ev)
            seen = len(events)

            job = queue.get(job_id)
            if job is not None and job.status in JOB_TERMINAL:
                # 终态再补一次最终状态
                yield _sse(
                    JobEvent(
                        job_id=job.id,
                        status=job.status,
                        progress=job.progress,
                        message=job.error or "完成",
                        result=job.result,
                        error=job.error,
                    )
                )
                break
            await asyncio.sleep(POLL_INTERVAL)
            elapsed += POLL_INTERVAL

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # 关掉 nginx 缓冲，否则事件会被攒着一起发
        },
    )


def _sse(event: JobEvent) -> str:
    """格式化为 SSE 帧。"""
    data = json.dumps(event.to_dict(), ensure_ascii=False)
    return f"event: progress\ndata: {data}\n\n"
