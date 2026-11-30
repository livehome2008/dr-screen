"""M9 质控与运营看板（PRD §7.10）。

- 人机一致性监控（FR-9-01）
- 模型漂移告警（FR-9-02）：PSI > 0.25 或修改率突增 30%
- 漏诊复盘（FR-9-03）
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.entities import (
    DeviationSample,
    ExamOrder,
    InferenceResult,
    QualityMetric,
    ReviewAction,
    ReviewRecord,
)

logger = get_logger(__name__)

PSI_THRESHOLD = 0.25
MODIFY_RATE_SPIKE = 0.30


def consistency_metrics(
    db: Session,
    *,
    org_id: str | None = None,
    model_version: str | None = None,
    since_days: int = 30,
) -> dict[str, Any]:
    """人机一致性统计（FR-9-01）。"""
    since = datetime.now(UTC) - timedelta(days=since_days)
    rows = list(db.execute(select(ReviewRecord).where(ReviewRecord.created_at >= since)).scalars())

    order_ids = {r.order_id for r in rows}
    order_map: dict[str, ExamOrder] = {}
    if order_ids:
        for o in db.execute(select(ExamOrder).where(ExamOrder.id.in_(order_ids))).scalars():
            order_map[o.id] = o

    if org_id:
        rows = [
            r for r in rows if r.order_id in order_map and order_map[r.order_id].org_id == org_id
        ]
    if model_version:
        keep: set[str] = set()
        for oid in order_ids:
            for f in order_map.get(oid).findings if order_map.get(oid) else []:
                if f.model_version == model_version:
                    keep.add(oid)
        rows = [r for r in rows if r.order_id in keep]

    total = len(rows)
    modify = sum(1 for r in rows if r.action == ReviewAction.MODIFY)
    reject = sum(1 for r in rows if r.action == ReviewAction.REJECT)
    escalate = sum(1 for r in rows if r.action == ReviewAction.ESCALATE)
    adopt = sum(1 for r in rows if r.action == ReviewAction.ADOPT)

    delta_hist: dict[str, int] = {}
    up = down = 0
    for r in rows:
        if r.ai_grade is None or r.final_grade is None:
            continue
        d = r.final_grade - r.ai_grade
        delta_hist[str(d)] = delta_hist.get(str(d), 0) + 1
        if d > 0:
            up += 1
        elif d < 0:
            down += 1

    return {
        "org_id": org_id,
        "model_version": model_version,
        "total_reviews": total,
        "modify_rate": round(modify / total, 4) if total else 0.0,
        "escalation_rate": round((escalate + reject) / total, 4) if total else 0.0,
        "adoption_rate": round(adopt / total, 4) if total else 0.0,
        "grade_delta_histogram": delta_hist,
        "up_grade_count": up,
        "down_grade_count": down,
        "kappa": weighted_kappa(rows),
    }


def weighted_kappa(rows: list[ReviewRecord]) -> float | None:
    """加权 Kappa（分级一致性近似）。"""
    grades = [0, 1, 2, 3, 4]
    n = len(rows)
    if n == 0:
        return None
    ai_dist = dict.fromkeys(grades, 0)
    for r in rows:
        if r.ai_grade is not None:
            ai_dist[r.ai_grade] = ai_dist.get(r.ai_grade, 0) + 1
    agree = sum(1 for r in rows if r.ai_grade == r.final_grade)
    p_o = agree / n
    p_e = sum((ai_dist[g] / n) ** 2 for g in grades)
    if p_e >= 1:
        return None
    return round((p_o - p_e) / (1 - p_e), 4)


def population_stability_index(expected: list[float], actual: list[float]) -> float:
    """PSI（模型漂移监控，FR-9-02）。"""
    eps = 1e-6

    def _dist(vals: list[float]) -> list[float]:
        total = sum(vals) or 1.0
        return [max(v / total, eps) for v in vals]

    e = _dist(expected)
    a = _dist(actual)
    return round(sum((ae - ee) * math.log(ae / ee) for ee, ae in zip(e, a, strict=False)), 6)


def compute_drift_alerts(db: Session, since_days: int = 14) -> list[dict[str, Any]]:
    """漂移告警计算（FR-9-02）。"""
    alerts: list[dict[str, Any]] = []
    since = datetime.now(UTC) - timedelta(days=since_days)
    recent = list(
        db.execute(select(ReviewRecord).where(ReviewRecord.created_at >= since)).scalars()
    )
    if recent:
        # 基线窗口 = **紧邻之前**的一段，不能包含近期数据。
        #
        # 早先写成 `base_since = since - since_days` 且查询条件是
        # `created_at >= base_since` —— 那个区间 [since-14d, 今天] 把
        # 近期窗口整个包进去了。于是基线里混进了近期数据，修改率被稀释，
        # `spike = recent_rate - base_rate` 永远偏小 —— **漂移告警几乎
        # 不会触发**。
        #
        # 正确做法：基线取 [since - since_days, since) 这一段。
        base_since = since - timedelta(days=since_days)
        baseline = list(
            db.execute(
                select(ReviewRecord).where(
                    ReviewRecord.created_at >= base_since,
                    ReviewRecord.created_at < since,
                )
            ).scalars()
        )
        recent_rate = sum(1 for r in recent if r.action == ReviewAction.MODIFY) / len(recent)
        base_rate = (
            sum(1 for r in baseline if r.action == ReviewAction.MODIFY) / len(baseline)
            if baseline
            else 0.0
        )
        spike = recent_rate - base_rate
        alerts.append(
            {
                "metric": "modify_rate",
                "scope": "global",
                "value": round(recent_rate, 4),
                "threshold": round(base_rate + MODIFY_RATE_SPIKE, 4),
                "triggered": spike > MODIFY_RATE_SPIKE,
                "detail": {"baseline_rate": round(base_rate, 4), "delta": round(spike, 4)},
                "measured_at": datetime.now(UTC),
            }
        )

    findings = list(db.execute(select(InferenceResult)).scalars())
    if findings:
        dist = [0.0] * 5
        for f in findings:
            dist[max(0, min(4, f.dr_grade))] += 1
        expected = [0.30, 0.20, 0.25, 0.15, 0.10]
        psi = population_stability_index(expected, dist)
        alerts.append(
            {
                "metric": "grade_distribution_psi",
                "scope": "global",
                "value": psi,
                "threshold": PSI_THRESHOLD,
                "triggered": psi > PSI_THRESHOLD,
                "detail": {"observed": dist},
                "measured_at": datetime.now(UTC),
            }
        )
    return alerts


def high_value_samples(db: Session, limit: int = 100) -> list[DeviationSample]:
    """漏诊复盘样本（FR-9-03）。"""
    return list(
        db.execute(
            select(DeviationSample)
            .where(DeviationSample.high_value.is_(True))
            .order_by(DeviationSample.created_at.desc())
            .limit(limit)
        ).scalars()
    )


def record_metric(
    db: Session,
    *,
    metric: str,
    value: float,
    scope: str = "global",
    scope_value: str = "",
    detail: dict[str, Any] | None = None,
) -> QualityMetric:
    row = QualityMetric(
        metric=metric,
        scope=scope,
        scope_value=scope_value,
        value=value,
        detail=detail or {},
    )
    db.add(row)
    db.flush()
    return row


def operational_metrics(db: Session) -> dict[str, Any]:
    """效能指标（FR-9-05）。"""
    total_orders = db.execute(select(func.count(ExamOrder.id))).scalar_one()
    rejected = db.execute(
        select(func.count(ExamOrder.id)).where(ExamOrder.status == "Rejected")
    ).scalar_one()
    findings = list(db.execute(select(InferenceResult)).scalars())
    latencies = [f.latency_ms for f in findings if f.latency_ms]
    p95 = sorted(latencies)[int(len(latencies) * 0.95)] if latencies else 0
    return {
        "total_orders": total_orders,
        "reject_rate": round(rejected / total_orders, 4) if total_orders else 0.0,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else 0.0,
        "p95_latency_ms": p95,
    }
