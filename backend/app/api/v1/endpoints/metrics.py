"""Prometheus 指标端点（可观测性）。

未安装 prometheus_client 时退化为纯 JSON 指标，避免强制依赖。

## 鉴权

`/metrics` **故意不鉴权**：Prometheus 抓取不能带 Bearer。
生产应把该端口限制在内网 / 仅 compose 网络可达。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.models.entities import InferenceResult

router = APIRouter(tags=["metrics"])

AVAILABLE = False
INFER_LATENCY = None
INFER_COUNT = None
GRADE_GAUGE = None

try:  # pragma: no cover
    from prometheus_client import Counter, Gauge, Histogram

    INFER_LATENCY = Histogram(
        "dr_inference_latency_seconds",
        "单例推理耗时",
        buckets=(0.3, 0.5, 1, 2, 3, 5, 10),
    )
    INFER_COUNT = Counter("dr_inference_total", "推理次数", ["engine"])
    GRADE_GAUGE = Gauge(
        "dr_grade_total",
        "库内各 ICDR 分级条数（抓取时刷新）",
        ["grade"],
    )
    AVAILABLE = True
except Exception:  # pragma: no cover
    AVAILABLE = False


def observe_inference(*, engine: str, latency_ms: float | int) -> None:
    """推理完成后打点（无 prometheus_client 时 no-op）。"""
    if not AVAILABLE or INFER_COUNT is None or INFER_LATENCY is None:
        return
    try:
        INFER_COUNT.labels(engine=engine or "unknown").inc()
        INFER_LATENCY.observe(max(0.0, float(latency_ms) / 1000.0))
    except Exception:
        return


@router.get("/metrics")
def metrics(db: Session = Depends(get_db)):
    """Prometheus 抓取端点（内网开放，勿对公网暴露）。"""
    findings = list(db.execute(select(InferenceResult)).scalars())
    grades = [0] * 5
    for f in findings:
        grades[max(0, min(4, int(f.dr_grade)))] += 1

    if AVAILABLE and GRADE_GAUGE is not None:
        for i, n in enumerate(grades):
            GRADE_GAUGE.labels(grade=str(i)).set(n)
        from fastapi.responses import Response
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return {
        "dr_inference_total": len(findings),
        "dr_grade_total": {str(i): g for i, g in enumerate(grades)},
        "dr_avg_latency_ms": round(sum(f.latency_ms for f in findings) / len(findings), 1)
        if findings
        else 0,
        "note": "未安装 prometheus_client，返回 JSON 格式指标",
    }
