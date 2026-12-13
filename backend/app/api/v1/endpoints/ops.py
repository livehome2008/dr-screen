"""质控、审计、系统集成与健康检查端点。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas import ConsistencyOut, DriftAlertOut, HealthOut
from app.audit.service import record_audit, verify_chain
from app.core.config import settings
from app.core.db import get_db
from app.core.logging import get_logger
from app.core.security import get_current_user, require_roles
from app.models.entities import (
    AuditLog,
    DeviationSample,
    ExamOrder,
    FollowUpPlan,
    InferenceResult,
    ModelRegistry,
    User,
    UserRole,
)
from app.quality.service import (
    compute_drift_alerts,
    consistency_metrics,
    high_value_samples,
    operational_metrics,
)

logger = get_logger(__name__)
router = APIRouter(tags=["ops"])


@router.get("/health", response_model=HealthOut)
def health(db: Session = Depends(get_db)) -> HealthOut:
    db_status = "ok"
    try:
        db.execute(select(ExamOrder.id).limit(1))
    except Exception as exc:
        db_status = f"error: {exc}"

    redis_status = "disabled"
    try:
        import redis  # type: ignore

        r = redis.from_url(settings.redis_url, socket_connect_timeout=1)
        r.ping()
        redis_status = "ok"
    except Exception:
        redis_status = "unavailable"

    from app.ai.service import ai_service
    from app.core.storage import storage_backend_name

    return HealthOut(
        status="ok" if db_status == "ok" else "degraded",
        version="0.1.0",
        db=db_status,
        redis=redis_status,
        engines=ai_service.engines(),
        kb_version=settings.kb_version,
        time=datetime.now(UTC),
        storage=storage_backend_name(),
    )


@router.get("/health/langfuse", response_model=dict[str, Any])
def langfuse_health() -> dict[str, Any]:
    """Langfuse RAG/LLM 追踪状态（诊断用，不塞进存活探针）。"""
    from app.core import langfuse_tracing as lf

    return lf.status()


@router.get("/health/pacs", response_model=dict[str, Any])
def pacs_health() -> dict[str, Any]:
    """PACS 集成服务状态。

    ## 为什么单独一个端点而不是塞进 `/health`

    `/health` 是**存活探针** —— 被 k8s 高频轮询，加重查询会拖垮它。
    而 PACS 状态是**诊断信息**，轮询频率低得多（几十秒一次）。

    混在一起会让高危的存活探针承担低频诊断查询的开销。

    ## 为什么不用 `from app.main import _dicom_scp`

    `from X import name` 会把**当时的值**复制过来。
    而 `_dicom_scp` 是**在 lifespan 里被重新赋值的模块级变量** ——
    启动时 `from app.main import _dicom_scp` 拿到的还是初始的 `None`，
    之后无论怎么赋值，这个局部名字都不会变。

    结果：健康检查**永远**报 `running: false`，
    而 SCP 其实好好地在跑 —— 这是最坏的一类 bug：
    监控说一切正常，运维据此判断「影像接入没问题」。

    正确做法是 `import app.main as main` 后按属性访问。
    """
    import app.main as main

    dicom: dict[str, Any] = {
        "enabled": settings.enable_pacs_servers,
        "running": False,
        "aet": settings.dicom_store_aet,
        # C-FIND 工作列表的 AE Title。
        # 与 C-STORE 是**不同的 AET** —— 对接方要按这个配 PACS 的 MWL 节点。
        "mwl_aet": settings.dicom_mwl_aet,
        "host": settings.pacs_host,
        "port": settings.pacs_port,
    }
    scp = main._dicom_scp
    if scp is not None:
        dicom.update(scp.status)

    mllp: dict[str, Any] = {
        "enabled": settings.enable_pacs_servers,
        "running": False,
        "port": settings.hl7_mllp_port,
    }
    listener = main._mllp_listener
    if listener is not None:
        mllp.update(
            {
                "running": listener._running,
                "received": listener.received_count,
                "acked": listener.ack_count,
                "errors": listener.error_count,
            }
        )

    return {
        "dicom_scp": dicom,
        "hl7_mllp": mllp,
        "timestamp": datetime.now(UTC).isoformat(),
    }


# ---------------- 质控 ----------------
@router.get("/qc/consistency", response_model=ConsistencyOut)
def consistency(
    org_id: str | None = None,
    model_version: str | None = None,
    since_days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.QC_MANAGER, UserRole.ADMIN, UserRole.AUDITOR)),
) -> dict[str, Any]:
    return consistency_metrics(
        db, org_id=org_id, model_version=model_version, since_days=since_days
    )


@router.get("/qc/drift", response_model=list[DriftAlertOut])
def drift(
    db: Session = Depends(get_db),
    user: User = Depends(
        require_roles(UserRole.QC_MANAGER, UserRole.ADMIN, UserRole.ALGO_ENGINEER)
    ),
) -> list[dict[str, Any]]:
    return compute_drift_alerts(db)


@router.get("/qc/deviations")
def deviations(
    only_high_value: bool = True,
    limit: int = Query(100, ge=1, le=1000),
    db: Session = Depends(get_db),
    user: User = Depends(
        require_roles(UserRole.QC_MANAGER, UserRole.ADMIN, UserRole.ALGO_ENGINEER)
    ),
) -> list[dict[str, Any]]:
    """漏诊复盘样本池（FR-9-03）。"""
    samples = (
        high_value_samples(db, limit)
        if only_high_value
        else list(db.execute(select(DeviationSample).limit(limit)).scalars())
    )
    return [
        {
            "id": s.id,
            "order_id": s.order_id,
            "ai_grade": s.ai_grade,
            "final_grade": s.final_grade,
            "delta": s.delta,
            "direction": s.direction,
            "reason_text": s.reason_text,
            "high_value": s.high_value,
            "created_at": s.created_at,
        }
        for s in samples
    ]


@router.get("/qc/operational")
def operational(
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.QC_MANAGER, UserRole.ADMIN)),
) -> dict[str, Any]:
    return operational_metrics(db)


# ---------------- 随访 ----------------
@router.get("/followups")
def followups(
    status: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[dict[str, Any]]:
    stmt = select(FollowUpPlan)
    if status:
        stmt = stmt.where(FollowUpPlan.status == status)
    rows = list(db.execute(stmt).scalars())
    return [
        {
            "id": r.id,
            "order_id": r.order_id,
            "patient_id": r.patient_id,
            "grade": r.grade,
            "action": r.action,
            "interval_months_min": r.interval_months_min,
            "interval_months_max": r.interval_months_max,
            "due_date": r.due_date,
            "status": r.status,
            "knowledge_entry_id": r.knowledge_entry_id,
            "reminders_sent": r.reminders_sent,
        }
        for r in rows
    ]


@router.get("/followups/overdue")
def followups_overdue(
    days_before: int = Query(default=14, ge=0, le=365),
    db: Session = Depends(get_db),
    user: User = Depends(
        require_roles(UserRole.QC_MANAGER, UserRole.ADMIN, UserRole.OPHTHALMOLOGIST)
    ),
) -> dict[str, Any]:
    """失访预警清单（FR-8-06）。

    ## 这个端点为什么存在

    `overdue_plans()` 这个函数早就写好了，但**没有任何地方调用它** ——
    所以 FR-8-06 在线上是永远不触发的。

    现在把它接到一条**真实可达**的路径上：
    医师/质控在系统里能直接看到"哪些患者该联系了"。

    ## 只读

    这个端点**不标记**已提醒、不发消息 ——
    标记与外发由 `POST /followups/scan`（或后台调度器）负责。
    把两件事分开，是为了让"看清单"不会意外产生副作用。

    ## 字段结构与扫描结果共用

    每条 item 的字段由 `app.followup.notify.notify_payload` 产出 ——
    清单与扫描结果用**同一套结构**，不会两边慢慢漂移。
    """
    from app.followup.notify import notify_payload
    from app.followup.reminder import collect_overdue

    items = collect_overdue(db, days_before=days_before)

    # 补上检查单号 —— `notify_payload` 的 order_no 是可选参数，
    # 不传的话清单里「检查单」列是空的，质控根本不知道该联系哪一单。
    order_nos = {
        o.id: o.order_no
        for o in db.execute(
            select(ExamOrder).where(ExamOrder.id.in_([i.plan.order_id for i in items]))
        ).scalars()
    }

    return {
        "days_before": days_before,
        "count": len(items),
        "overdue_count": sum(1 for i in items if i.overdue),
        "items": [notify_payload(i, order_no=order_nos.get(i.plan.order_id)) for i in items],
    }


@router.post("/followups/scan")
def followups_scan(
    days_before: int = Query(default=14, ge=0, le=365),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.QC_MANAGER, UserRole.ADMIN)),
) -> dict[str, Any]:
    """手动触发一次失访预警扫描（FR-8-06）。

    做的正是后台调度器做的事：扫出到期计划 -> 留痕（+ 外发短信）-> 标记已提醒。

    手动触发是**运维兜底**：即使没开调度器（`DR_ENABLE_FOLLOWUP_SCHEDULER=false`），
    质控也能手动跑一次。
    """
    from app.followup.reminder import run_overdue_scan

    results = run_overdue_scan(db, days_before=days_before)
    db.commit()
    return {
        "scanned": len(results),
        "notified": sum(1 for r in results if r["notified"]),
        "results": results,
    }


@router.get("/followups/scheduler")
def followups_scheduler(
    user: User = Depends(require_roles(UserRole.QC_MANAGER, UserRole.ADMIN)),
) -> dict[str, Any]:
    """失访预警调度器的运行状态。

    **如实上报**（包括"没开"）—— 与队列后端、向量库后端一样的口径：
    不能让运维以为预警在跑，实际根本没跑。
    """
    import app.main as main

    scheduler = getattr(main, "_followup_scheduler", None)
    if scheduler is None:
        from app.workers.scheduler import FollowUpScheduler

        return FollowUpScheduler().status()
    return scheduler.status()


# ---------------- 审计 ----------------
@router.get("/audit/logs")
def audit_logs(
    resource_id: str | None = None,
    action: str | None = None,
    limit: int = Query(100, ge=1, le=1000),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.AUDITOR, UserRole.ADMIN, UserRole.QC_MANAGER)),
) -> list[dict[str, Any]]:
    stmt = select(AuditLog)
    if resource_id:
        stmt = stmt.where(AuditLog.resource_id == resource_id)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    rows = list(db.execute(stmt.order_by(AuditLog.id.desc()).limit(limit)).scalars())
    return [
        {
            "id": r.id,
            "actor_id": r.actor_id,
            "actor_role": r.actor_role,
            "action": r.action,
            "resource_type": r.resource_type,
            "resource_id": r.resource_id,
            "detail": r.detail,
            "entry_hash": r.entry_hash,
            "created_at": r.created_at,
        }
        for r in rows
    ]


@router.get("/audit/verify")
def audit_verify(
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.AUDITOR, UserRole.ADMIN)),
) -> dict[str, Any]:
    """校验审计哈希链完整性。"""
    return verify_chain(db)


@router.get("/audit/export")
def audit_export(
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.AUDITOR, UserRole.ADMIN)),
) -> dict[str, Any]:
    """监管报送导出（FR-9-06）。导出行为进入审计报表（FR-10-05）。"""
    record_audit(
        db,
        action="audit.export",
        resource_type="audit_logs",
        actor_id=user.id,
        actor_role=user.role.value,
        detail={"scope": "full"},
    )
    db.commit()
    return {"exported": True, "note": "生产环境应生成带水印的 CSV/PDF 文件"}


# ---------------- 模型版本管理 ----------------
@router.get("/models")
def list_models(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[dict[str, Any]]:
    rows = list(db.execute(select(ModelRegistry)).scalars())
    return [
        {
            "model_name": m.model_name,
            "version": m.version,
            "task": m.task,
            "framework": m.framework,
            "metrics": m.metrics,
            "status": m.status,
            "registered_at": m.registered_at,
        }
        for m in rows
    ]


@router.get("/models/registry")
def model_registry(
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.ALGO_ENGINEER, UserRole.ADMIN, UserRole.AUDITOR)),
) -> dict[str, Any]:
    """模型版本登记（FR-10-04）：可完整复现任意历史推理结果。"""
    rows = list(db.execute(select(ModelRegistry)).scalars())
    findings = list(db.execute(select(InferenceResult)).scalars())
    by_version: dict[str, int] = {}
    for f in findings:
        by_version[f.model_version] = by_version.get(f.model_version, 0) + 1
    return {
        "registered": [
            {
                "model_name": m.model_name,
                "version": m.version,
                "task": m.task,
                "metrics": m.metrics,
                "status": m.status,
            }
            for m in rows
        ],
        "inference_by_version": by_version,
        "kb_versions": sorted({f.kb_version for f in findings}),
    }


# ---------------- 数据库 schema 状态 ----------------
@router.get("/ops/schema")
def schema_status(
    user: User = Depends(require_roles(UserRole.ADMIN, UserRole.ALGO_ENGINEER, UserRole.AUDITOR)),
) -> dict[str, Any]:
    """当前数据库 schema 状态（迁移版本 + 漂移检测）。

    运维/审计用：确认"线上跑的 schema 是哪个版本"以及"代码与库是否已脱节"。
    漂移（`has_drift=True`）意味着模型定义改了但没写迁移 —— 必须补迁移。
    """
    from app.core.migrations import current_revision, head_revision, schema_drift

    try:
        drift = schema_drift()
    except Exception as exc:  # noqa: BLE001
        drift = {"has_drift": None, "drift_count": 0, "diffs": [], "error": str(exc)}

    current = current_revision()
    head = head_revision()
    return {
        "current_revision": current,
        "head_revision": head,
        "up_to_date": current == head,
        "auto_migrate": settings.auto_migrate,
        "has_drift": drift.get("has_drift"),
        "drift_count": drift.get("drift_count", 0),
        "diffs": drift.get("diffs", []),
    }
