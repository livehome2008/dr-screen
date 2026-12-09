"""推理执行（同步与异步共用的核心逻辑）。

`app/api/v1/endpoints/orders.py` 的同步推理端点与
`app/workers/queue.py` 的异步 worker 都调用这里的 `run_inference`。

**为什么要抽出来**：早期只有同步端点，后来加异步 worker 时
如果各写一份，就会出现「同步算出来的分级」和「异步算出来的分级」
不一致 —— 这是医疗系统里最不能接受的一类差异。
抽成单一实现后，两条路径必然一致。

差异只在**事务边界**：
- 同步端点：调用方持有 `db` 会话，函数内不提交
- 异步 worker：自己开会话，自己提交
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import get_logger
from app.models.entities import DMELevel, ExamOrder, ExamStatus, InferenceResult
from app.pipeline import pipeline
from app.pipeline import referral_required as decision_referral_required
from app.registry.service import current_model_version

logger = get_logger(__name__)

ProgressFn = Callable[[int, str], None]


def _noop(pct: int, msg: str) -> None:
    """默认进度回调（什么都不做）。"""
    return None


class NoUsableImageError(Exception):
    """无可用影像（对应 HTTP 422）。"""


def run_inference(
    db: Session,
    order: ExamOrder,
    *,
    progress: ProgressFn | None = None,
) -> dict[str, Any]:
    """执行推理，产出 finding + 报告草稿 + 随访计划。

    **不提交事务** —— 由调用方决定何时提交（同步端点与 worker 的差别就在这）。
    返回结构化结果，供端点组装响应或 worker 存入任务结果。

    抛 `NoUsableImageError` 表示无可用影像（对应 HTTP 422）。
    """
    report = progress or _noop
    report(5, "准备推理")

    model_version = current_model_version(db)

    # 进入推理态（用状态机而不是直接赋值，保证约束不被绕过）
    from app.workflow.service import transition

    transition(db, order, ExamStatus.INFERRING)

    findings: list[InferenceResult] = []
    images = list(order.images)
    total = max(1, len(images))
    for idx, asset in enumerate(images, start=1):
        if (asset.quality or {}).get("grade") == "unusable":
            report(int(idx / total * 60), f"跳过不可用影像 {idx}/{len(images)}")
            continue
        from app.core.storage import materialize

        # storage_uri 可能是 local:// / s3:// / 历史绝对路径。
        # pipeline 要本地文件，统一走 materialize。
        suffix = Path(asset.storage_uri).suffix or f".{asset.source_format or 'jpg'}"
        with materialize(asset.storage_uri, suffix=suffix) as local_path:
            res = pipeline.run(str(local_path))
        if res.blocked or res.decision is None:
            report(int(idx / total * 60), f"影像 {idx} 被质控阻断")
            continue
        d = res.decision
        finding = InferenceResult(
            order_id=order.id,
            image_id=asset.id,
            eye=asset.eye,
            model_version=model_version,
            kb_version=settings.kb_version,
            engine=str(d.get("calibration", {}).get("source", "heuristic")),
            dr_grade=d["dr_grade"],
            grade_probabilities=d["grade_probabilities"],
            confidence=d["confidence"],
            calibration=d["calibration"],
            dme_level=DMELevel(d["dme_level"]),
            dme_evidence=d["dme_evidence"],
            rule_evidence=d["rule_evidence"],
            rule_conflict=d["rule_conflict"],
            evidence=d["evidence"],
            lesions=d.get("lesions", []),
            quadrant_counts={
                "quadrant_he": d["rule_evidence"].get("quadrant_he", {}),
                "quadrant_total": d["rule_evidence"].get("quadrant_total", {}),
                "quadrant_lesions": d["rule_evidence"].get("quadrant_lesions", {}),
            },
            other_findings=[],
            latency_ms=d.get("latency_ms", 0),
        )
        db.add(finding)
        findings.append(finding)
        report(int(idx / total * 60), f"完成影像 {idx}/{len(images)}")

    db.flush()

    if not findings:
        order.status = ExamStatus.FAILED
        raise NoUsableImageError("无可用影像，无法推理")

    report(70, "生成报告草稿")

    # 双眼以较重眼为准（FR-4-06）
    worst = max(findings, key=lambda f: (f.dr_grade, f.confidence))

    from app.followup.service import create_follow_up_plan
    from app.report.service import generate_report_for_order
    from app.workflow.service import risk_score_for

    order.risk_score = risk_score_for(worst)
    order.low_confidence = worst.confidence < settings.confidence_threshold_low

    generate_report_for_order(
        db,
        order,
        worst,
        model_version=model_version,
        kb_version=settings.kb_version,
    )

    # 转诊判定（FR-4-02）：中度 NPDR 及以上 或 疑似 DME。
    #
    # 早先这里写的是 `order.risk_score >= 0` —— 风险分恒为非负，
    # 所以这个表达式**永远是 True**，连 0 级无 DME 的病例都会被标成
    # 「转诊必需」。必须用分级 + DME 判定。
    referral = decision_referral_required(
        {"dr_grade": worst.dr_grade, "dme_level": worst.dme_level.value}
    )

    create_follow_up_plan(
        db,
        order_id=order.id,
        patient_id=order.patient_id,
        grade=worst.dr_grade,
        dme_level=worst.dme_level.value,
        referral_required=referral,
    )

    report(90, "写入随访计划")

    transition(db, order, ExamStatus.DRAFT)

    return {
        "order_id": order.id,
        "image_id": worst.image_id,
        "eye": worst.eye,
        "model_version": worst.model_version,
        "kb_version": worst.kb_version,
        "engine": worst.engine,
        "dr_grade": worst.dr_grade,
        "grade_label": worst.evidence[0] if worst.evidence else "",
        "grade_probabilities": worst.grade_probabilities,
        "confidence": worst.confidence,
        "dme_level": worst.dme_level,
        "dme_evidence": worst.dme_evidence,
        "rule_evidence": worst.rule_evidence,
        "rule_conflict": worst.rule_conflict,
        "evidence": worst.evidence,
        "lesions": worst.lesions,
        "quadrant_counts": worst.quadrant_counts,
        "other_findings": worst.other_findings,
        "referral_required": referral,
        "latency_ms": worst.latency_ms,
        "risk_score": order.risk_score,
        "low_confidence": order.low_confidence,
    }


def run_inference_for_job(
    job: Any,
    *,
    publish: ProgressFn | None = None,
) -> dict[str, Any]:
    """worker 侧入口：自己开会话、自己提交事务。

    与同步路径共用 `run_inference`，差别只在事务边界 ——
    同步端点由 FastAPI 的 `get_db` 管理会话并提交，
    worker 必须自己开一个会话，否则会在别的请求线程的会话里写数据。
    """
    from app.core.db import SessionLocal
    from app.models.entities import ExamOrder

    order_id = (job.payload or {}).get("order_id")
    if not order_id:
        raise ValueError("任务缺少 order_id")

    with SessionLocal() as db:
        order = db.get(ExamOrder, order_id)
        if order is None:
            raise ValueError("检查单不存在")
        result = run_inference(db, order, progress=publish)
        db.commit()
        return result
