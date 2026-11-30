"""M8 随访服务（PRD §7.9）。

FR-8-01：间隔规则来自知识库条目，可追溯来源，不硬编码。
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.entities import DMELevel, DRGrade, FollowUpPlan
from app.rag.store import knowledge_index

logger = get_logger(__name__)

_MONTH_RANGE = re.compile(r"(\d+)\s*[-~至到]\s*(\d+)\s*个?月")
_SINGLE_MONTH = re.compile(r"(\d+)\s*个?月")
_IMMEDIATE = re.compile(r"立即|即刻|尽快")

FALLBACK_INTERVALS: dict[int, tuple[int, int]] = {
    int(DRGrade.NO_DR): (12, 12),
    int(DRGrade.MILD_NPDR): (6, 12),
    int(DRGrade.MODERATE_NPDR): (3, 6),
    int(DRGrade.SEVERE_NPDR): (1, 3),
    int(DRGrade.PDR): (0, 0),
}


def parse_interval(entry_content: str) -> tuple[int, int] | None:
    """从随访知识条目解析间隔（月）。"""
    if _IMMEDIATE.search(entry_content):
        return (0, 0)
    m = _MONTH_RANGE.search(entry_content)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    m = _SINGLE_MONTH.search(entry_content)
    if m:
        n = int(m.group(1))
        return (n, n)
    return None


def find_follow_up_rule(grade: int, dme_level: str) -> dict[str, Any]:
    """按分级（+ DME）检索随访规则条目。"""
    candidates = [
        e
        for e in knowledge_index.entries.values()
        if e.domain == "K6" and e.status == "active" and f"grade_{grade}" in e.tags
    ]
    if dme_level != DMELevel.NONE.value:
        dme_candidates = [e for e in candidates if "dme" in e.tags]
        if dme_candidates:
            candidates = dme_candidates
    for entry in candidates:
        interval = parse_interval(entry.content)
        if interval:
            return {
                "entry_id": entry.id,
                "title": entry.display_title,
                "content": entry.content,
                "interval": interval,
                "source": "knowledge_base",
            }
    fb = FALLBACK_INTERVALS.get(grade, (12, 12))
    return {
        "entry_id": None,
        "title": "系统兜底规则（知识库未命中，需人工配置）",
        "content": "",
        "interval": fb,
        "source": "fallback",
    }


def create_follow_up_plan(
    db: Session,
    *,
    order_id: str,
    patient_id: str,
    grade: int,
    dme_level: str,
    referral_required: bool,
) -> FollowUpPlan:
    """生成随访计划（FR-8-01）。"""
    rule = find_follow_up_rule(grade, dme_level)
    lo, hi = rule["interval"]
    now = datetime.now(UTC)
    if referral_required or lo == 0:
        action = "referral"
        due = now + timedelta(days=7)
        lo, hi = 0, 0
    else:
        action = "recheck"
        due = now + timedelta(days=int(hi * 30.4))
    plan = FollowUpPlan(
        order_id=order_id,
        patient_id=patient_id,
        grade=grade,
        action=action,
        interval_months_min=lo,
        interval_months_max=hi,
        due_date=due,
        status="planned",
        knowledge_entry_id=rule["entry_id"],
    )
    db.add(plan)
    db.flush()
    logger.info(
        "follow_up_plan_created",
        order_id=order_id,
        action=action,
        interval=f"{lo}-{hi}m",
        source=rule["source"],
    )
    return plan


def overdue_plans(db: Session, days_before: int = 14) -> list[FollowUpPlan]:
    """失访预警（FR-8-06）：提前 N 天进入待办清单。"""
    cutoff = datetime.now(UTC) + timedelta(days=days_before)
    return list(
        db.execute(
            select(FollowUpPlan).where(
                FollowUpPlan.status == "planned", FollowUpPlan.due_date <= cutoff
            )
        ).scalars()
    )
