"""Prometheus 指标端点（可观测性）。

未安装 prometheus_client 时退化为纯 JSON 指标，避免强制依赖。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import get_current_user
from app.models.entities import InferenceResult

router = APIRouter(tags=["metrics"])

try:  # pragma: no cover
    from fastapi.responses import Response
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        Counter,
        Histogram,
        generate_latest,
    )

    INFER_LATENCY = Histogram(
        "dr_inference_latency_seconds",
        "单例推理耗时",
        buckets=(0.3, 0.5, 1, 2, 3, 5, 10),
    )
    INFER_COUNT = Counter("dr_inference_total", "推理次数", ["engine"])
    AVAILABLE = True
except Exception:  # pragma: no cover
    AVAILABLE = False


@router.get("/metrics")
def metrics(
    db: Session = Depends(get_db),
    user: Any = Depends(get_current_user),
):
    """Prometheus 抓取端点。生产环境建议放开鉴权并限制在内网。"""
    findings = list(db.execute(select(InferenceResult)).scalars())
    grades = [0] * 5
    for f in findings:
        grades[max(0, min(4, f.dr_grade))] += 1
        if AVAILABLE:
            INFER_COUNT.labels(engine=f.engine).inc()

    if AVAILABLE:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return {
        "dr_inference_total": len(findings),
        "dr_grade_total": {str(i): g for i, g in enumerate(grades)},
        "dr_avg_latency_ms": round(sum(f.latency_ms for f in findings) / len(findings), 1)
        if findings
        else 0,
        "note": "未安装 prometheus_client，返回 JSON 格式指标",
    }
