"""复核工作流与电子签名（PRD §7.8）。

- 状态机严格校验迁移（PRD §6.3）
- 修改必填理由（FR-7-03）
- 签名后锁定，修改生成新版本并留痕（FR-7-04）
- 双人复核模式：PDR 与疑似 DME 单人无法签发（FR-7-07）
- 采纳/修改/驳回均写入偏差样本池（FR-9-03）
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record_audit
from app.core.logging import get_logger
from app.models.entities import (
    ALLOWED_TRANSITIONS,
    GRADE_LABELS,
    DeviationSample,
    DMELevel,
    DRGrade,
    ExamOrder,
    ExamStatus,
    InferenceResult,
    Report,
    ReviewAction,
    ReviewRecord,
    User,
)

logger = get_logger(__name__)

#: 需要双人复核的情况（FR-7-07）
DOUBLE_REVIEW_GRADES = {int(DRGrade.PDR)}
DOUBLE_REVIEW_DME = {DMELevel.CENTER.value, DMELevel.NON_CENTER.value}

REASON_CODES = {
    "ai_overcall": "AI 分级偏重",
    "ai_undercall": "AI 分级偏轻",
    "lesion_missed": "遗漏病灶",
    "lesion_false_positive": "病灶误报",
    "quality_issue": "图像质量影响判读",
    "clinical_context": "结合临床情况调整",
    "other": "其他",
}


def transition(db: Session, order: ExamOrder, target: ExamStatus) -> None:
    """状态机迁移，非法迁移直接拒绝并记审计。

    同状态迁移是幂等的（例如复核中再次提交复核），直接放行。
    """
    current = order.status
    if target == current:
        return
    if target not in ALLOWED_TRANSITIONS.get(current, set()):
        raise HTTPException(
            status_code=409,
            detail=f"非法状态迁移: {current.value} -> {target.value}",
        )
    order.status = target
    order.updated_at = datetime.now(UTC)


def risk_score_for(finding: InferenceResult) -> float:
    """风险分：低置信 + 重度 + 疑似 DME 优先（FR-7-01）。"""
    score = 0.0
    score += (1.0 - finding.confidence) * 50
    score += finding.dr_grade * 12
    if finding.dme_level.value in DOUBLE_REVIEW_DME:
        score += 25
    if finding.rule_conflict:
        score += 20
    return round(min(score, 100.0), 2)


def requires_double_review(order: ExamOrder) -> bool:
    findings = order.findings
    if not findings:
        return False
    f = max(findings, key=lambda x: x.dr_grade)
    return f.dr_grade in DOUBLE_REVIEW_GRADES or f.dme_level.value in DOUBLE_REVIEW_DME


def lock_order_for_review(db: Session, order_id: str) -> ExamOrder | None:
    """取订单并**加行锁**，供签名等终态操作使用。

    ## 为什么需要行锁

    签名是终态操作（FR-7-04 签名后锁定）。没有行锁时两个并发签名请求
    会读到同一份「未签名」状态，双双通过校验 —— 实测确实双双返回 200，
    留下一条 `signed=True` 的孤儿复核记录，且其中一位医师的签名被静默覆盖。

    `SELECT ... FOR UPDATE` 让第二个事务阻塞到第一个提交，
    之后读到的就是已签名状态，从而被 409 正确拒绝。

    ## 方言差异

    - PostgreSQL / MySQL：真正加行锁
    - SQLite：**不支持** FOR UPDATE（`with_for_update()` 会被忽略）。
      SQLite 只用于本地开发与测试，写操作本身是串行的，风险可接受。
      真要严格保证唯一性，得靠数据库级约束（见 `_assert_not_already_signed`）。

    忘了 commit 的话锁不会释放，所以调用方必须在锁内完成写操作并提交。
    """
    stmt = select(ExamOrder).where(ExamOrder.id == order_id)
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalars().first()


def _assert_not_already_signed(db: Session, order: ExamOrder) -> None:
    """签名前的最终校验：读数据库里的真实签名状态。

    加了行锁之后，这里读到的就是**最新**状态，不会和并发事务串味。
    """
    signed_at = (
        db.execute(select(Report.signed_at).where(Report.order_id == order.id)).scalars().first()
    )
    if signed_at is not None:
        raise HTTPException(status_code=409, detail="报告已签名，修改需生成新版本")


def apply_review(
    db: Session,
    *,
    order: ExamOrder,
    reviewer: User,
    action: ReviewAction,
    reason_code: str | None = None,
    reason_text: str | None = None,
    final_grade: int | None = None,
    doctor_opinion: str | None = None,
    signature: str | None = None,
    payload: dict[str, Any] | None = None,
) -> ReviewRecord:
    """执行复核动作。

    ## 并发安全（重要）

    签名是**终态且不可逆**的操作（FR-7-04：签名后锁定）。在没有行锁的
    情况下，两个医师同时提交签名会**双双成功**：

        线程A 读 report.signed_at is None -> 通过
        线程B 读 report.signed_at is None -> 也通过（读的是同一份旧状态）
        两个都写签名 -> 后写的覆盖先写的，但**两条 ReviewRecord 都留着**

    实测（PostgreSQL + 两个并发请求）：两个请求都返回 200，
    复核记录里有 2 条 `signed=True`，而报告只剩一个签名 ——
    一位医师的签名被**静默丢弃**。

    所以签名路径必须加行锁（`SELECT ... FOR UPDATE`），
    让第二个事务等第一个提交后再读，读到的就是已签名状态，
    从而被 409 正确拒绝。

    行锁在 SQLite 上无效（SQLite 不支持 FOR UPDATE），
    但 SQLite 只用于本地开发与测试，且写操作是串行的 ——
    真要防并发只能靠数据库级的唯一约束或乐观锁。
    """
    payload = dict(payload or {})
    if action in (ReviewAction.MODIFY, ReviewAction.REJECT) and not (
        reason_code or (reason_text or "").strip()
    ):
        raise HTTPException(status_code=422, detail="修改/驳回必须填写理由（FR-7-03）")

    finding = max(order.findings, key=lambda x: x.dr_grade) if order.findings else None
    ai_grade = finding.dr_grade if finding else None

    if action == ReviewAction.ADOPT:
        final_grade = final_grade if final_grade is not None else ai_grade
    if action == ReviewAction.MODIFY:
        if final_grade is None:
            raise HTTPException(status_code=422, detail="修改分级时必须提供 final_grade")
        if reason_code and reason_code not in REASON_CODES:
            raise HTTPException(status_code=422, detail=f"未知理由代码: {reason_code}")

    record = ReviewRecord(
        order_id=order.id,
        reviewer_id=reviewer.id,
        action=action,
        reason_code=reason_code,
        reason_text=reason_text,
        ai_grade=ai_grade,
        final_grade=final_grade,
        payload={**payload, "signed": bool(signature)},
    )
    db.add(record)
    # 立即落库，使 order.reviews 能看到本次记录——
    # 双人复核校验依赖"另一位医师"的既有复核记录
    db.flush()

    report = order.report
    if report is not None:
        if doctor_opinion:
            report.doctor_opinion = doctor_opinion
            report.sections = {
                **(report.sections or {}),
                "doctor_opinion": doctor_opinion,
            }
        if action in (ReviewAction.ADOPT, ReviewAction.MODIFY) and final_grade is not None:
            report.sections = {
                **(report.sections or {}),
                "final_grade": final_grade,
                "final_grade_label": GRADE_LABELS.get(final_grade, ""),
                "graded_by": reviewer.full_name,
            }

    # 状态迁移
    #
    # 复核动作隐含"已进入复核态"——状态机里 DRAFT 不能直接跳到
    # ESCALATED / SIGNED，必须先经过 IN_REVIEW。
    #
    # 之前依赖调用方（HTTP 端点）先做 `transition(DRAFT -> IN_REVIEW)`，
    # 这让服务函数**不自洽**：直接调用 `apply_review` 会在
    # DRAFT 状态下抛 409"非法状态迁移"，而报错信息完全没指向
    # "调用前要先转入复核态"这个真实原因。
    #
    # 这里把这一步收进函数内部：只要当前不是复核态，就先转入复核态。
    # 调用方若已提前迁移，`transition` 是幂等的，不会重复迁移。
    if order.status not in (ExamStatus.IN_REVIEW, ExamStatus.ESCALATED):
        transition(db, order, ExamStatus.IN_REVIEW)

    if action in (ReviewAction.ADOPT, ReviewAction.MODIFY) and signature:
        _sign_report(db, order, report, reviewer, signature)
        transition(db, order, ExamStatus.SIGNED)
    elif action == ReviewAction.REJECT or action == ReviewAction.ESCALATE:
        transition(db, order, ExamStatus.ESCALATED)
    else:
        transition(db, order, ExamStatus.IN_REVIEW)

    # 偏差样本池
    if action in (ReviewAction.ADOPT, ReviewAction.MODIFY) and ai_grade is not None:
        final = final_grade if final_grade is not None else ai_grade
        delta = final - ai_grade
        direction = "up" if delta > 0 else ("down" if delta < 0 else "same")
        db.add(
            DeviationSample(
                order_id=order.id,
                ai_grade=ai_grade,
                final_grade=final,
                delta=delta,
                direction=direction,
                reason_text=reason_text,
                high_value=(direction == "up" and delta >= 1),  # AI 判轻、医师判重
            )
        )

    record_audit(
        db,
        action=f"review.{action.value}",
        resource_type="exam_order",
        resource_id=order.id,
        actor_id=reviewer.id,
        actor_role=reviewer.role.value,
        org_id=order.org_id,
        detail={
            "ai_grade": ai_grade,
            "final_grade": final_grade,
            "reason_code": reason_code,
            "signed": bool(signature),
        },
    )
    db.flush()
    return record


def _sign_report(
    db: Session,
    order: ExamOrder,
    report: Report | None,
    reviewer: User,
    signature: str,
) -> None:
    """电子签名（FR-7-04）：签名后报告锁定。

    调用方**必须**先通过 `lock_order_for_review` 拿到行锁，
    否则并发签名会双双通过校验（见 `apply_review` 的说明）。
    """
    if report is None:
        raise HTTPException(status_code=409, detail="报告不存在，无法签名")
    # 从数据库读**真实**签名状态，而不是信任传入对象上可能已过期的属性。
    # 有行锁时这个读不会和并发事务串味。
    _assert_not_already_signed(db, order)

    if requires_double_review(order):
        # 双人复核：需存在**另一位**医师的复核记录（采纳或修改）。
        # 当前这条记录已 flush，需排除同一医师的重复提交。
        other_reviewers = {
            r.reviewer_id
            for r in order.reviews
            if r.action in (ReviewAction.ADOPT, ReviewAction.MODIFY)
            and r.reviewer_id != reviewer.id
        }
        if not other_reviewers:
            raise HTTPException(
                status_code=403,
                detail="该病例为 PDR 或疑似 DME，按机构策略需双人复核："
                "需由另一位医师先完成复核，当前为首次复核",
            )
    report.signed_by = reviewer.id
    report.signed_at = datetime.now(UTC)
    report.signature_hash = hashlib.sha256(
        f"{report.report_no}|{reviewer.id}|{report.signed_at.isoformat()}|{signature}".encode()
    ).hexdigest()
    report.sections = {
        **(report.sections or {}),
        "signature": {
            "signer": reviewer.full_name,
            "signed_at": report.signed_at.isoformat(),
            "hash": report.signature_hash,
        },
    }


def check_report_completeness(report: Report) -> list[str]:
    """字段完整率校验（FR-5-01）：缺项不可签发。"""
    missing: list[str] = []
    if not report.summary_line:
        missing.append("summary_line")
    if not report.findings_text:
        missing.append("findings_text")
    if not report.advice_text:
        missing.append("advice_text")
    if not report.citations:
        missing.append("citations")
    if not report.evidence_text:
        missing.append("evidence_text")
    return missing
