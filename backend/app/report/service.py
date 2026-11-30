"""M5 结构化报告服务（PRD §7.6）。

三档文本（FR-5-03）：一句话结论 + 详细所见 + 患者版说明，必须由同一结构化数据派生。
引用角标强制（FR-5-02）：无引用不可生成该段文字。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.entities import (
    GRADE_LABELS,
    LESION_LABELS,
    ExamOrder,
    InferenceResult,
    Report,
)
from app.rag.service import rag_service

logger = get_logger(__name__)

TEMPLATE_VERSION = "TPL-v1"


def build_lesion_text(lesions: list[dict[str, Any]], quadrant_counts: dict[str, Any]) -> str:
    """详细所见文本（FR-5-03 详细所见档）。"""
    if not lesions:
        return "本次检查未检出明确异常病灶。"
    by_type: dict[str, int] = {}
    for les in lesions:
        t = les.get("type", "?")
        by_type[t] = by_type.get(t, 0) + 1
    parts = [f"共检出 {len(lesions)} 处异常病灶，分布如下："]
    for t, n in sorted(by_type.items(), key=lambda x: -x[1]):
        parts.append(f"{LESION_LABELS.get(t, t)} {n} 处")
    qtot = quadrant_counts.get("quadrant_total") or {}
    if qtot:
        parts.append("各象限病灶数：" + "、".join(f"{q} {qtot[q]} 处" for q in sorted(qtot)))
    return "。".join(parts) + "。"


def build_evidence_text(evidence: list[str]) -> str:
    if not evidence:
        return "未产生可解释依据，需人工判读。"
    return "；".join(evidence) + "。"


def content_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def generate_report_for_order(
    db: Session,
    order: ExamOrder,
    finding: InferenceResult,
    *,
    model_version: str,
    kb_version: str,
    use_llm: bool = True,
) -> Report:
    """生成或刷新报告草稿。"""
    quality = {}
    if order.images:
        quality = order.images[0].quality or {}
    quality_label = {
        "good": "优",
        "usable_with_warning": "可用（带警示）",
        "unusable": "不可用",
    }.get(quality.get("grade", "good"), "优")

    lesion_text = build_lesion_text(finding.lesions or [], finding.quadrant_counts or {})
    evidence_text = build_evidence_text(finding.evidence or [])
    has_nv = any(x.get("type") == "NV" for x in (finding.lesions or []))
    has_irma = any(x.get("type") == "IRMA" for x in (finding.lesions or []))
    population = None
    if order.patient and order.patient.comorbidities:
        population = order.patient.comorbidities[0]

    dme_value = (
        finding.dme_level.value if hasattr(finding.dme_level, "value") else str(finding.dme_level)
    )

    built = rag_service.build_report(
        dr_grade=finding.dr_grade,
        grade_label=GRADE_LABELS.get(finding.dr_grade, ""),
        confidence=finding.confidence,
        dme_level=dme_value,
        quality_label=quality_label,
        lesion_text=lesion_text,
        evidence_text=evidence_text,
        model_version=model_version,
        kb_version=kb_version,
        population=population,
        has_nv=has_nv,
        has_irma=has_irma,
        use_llm=use_llm,
    )

    report = db.execute(select(Report).where(Report.order_id == order.id)).scalar_one_or_none()
    if report is None:
        report = Report(
            order_id=order.id,
            report_no=f"RP{order.order_no}",
            kb_version=kb_version,
            model_version=model_version,
            created_at=datetime.now(UTC),
        )
        db.add(report)

    report.summary_line = built["summary_line"]
    report.sections = built["sections"]
    report.citations = built["citations"]
    report.advice_text = built["advice_text"]
    report.patient_text = built["patient_text"]
    report.evidence_text = built["sections"].get("raw", "")[:4000]
    report.findings_text = lesion_text
    report.generator = built["generator"]
    report.degraded = built["degraded"]
    report.template_version = TEMPLATE_VERSION
    report.content_hash = content_hash(
        {
            "summary": report.summary_line,
            "sections": report.sections,
            "citations": report.citations,
        }
    )
    db.flush()
    logger.info(
        "report_generated",
        order_id=order.id,
        generator=built["generator"],
        citations=len(built["citations"]),
        degraded=built["degraded"],
    )
    return report


def report_snapshot(report: Report) -> dict[str, Any]:
    """二维码溯源用的不可篡改快照（FR-5-05）。"""
    return {
        "report_no": report.report_no,
        "content_hash": report.content_hash,
        "signature_hash": report.signature_hash,
        "signed_at": report.signed_at.isoformat() if report.signed_at else None,
        "model_version": report.model_version,
        "kb_version": report.kb_version,
    }
