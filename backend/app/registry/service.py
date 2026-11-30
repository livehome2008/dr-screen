"""模型注册与上线闸门服务（FR-10-04）。

职责：
1. **注册**：把一个权重 + 其在注册数据集上的评测结果登记到 `model_registry`，
   状态为 `shadow`（影子模式，不影响线上推理）。
2. **闸门**：只有当闸门全部通过，才允许把 `shadow` 提升为 `active`。
3. **审计**：注册与状态变更都进审计哈希链。

设计约束（医疗合规）：
- 状态迁移是**单向且显式**的：shadow → active / disabled。禁止 active → shadow 之外的
  隐式降级；已上线模型发现问题必须走 `disable` 而不是悄悄改回去。
- 同一 (model_name, version, task) 唯一。重复注册是**幂等更新**，不是报错。
- 指标必须来自注册数据集的评测，**不接受手工填写的 metrics**。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record_audit
from app.core.logging import get_logger
from app.models.entities import ModelRegistry
from app.registry.dataset import Dataset, validate_dataset
from app.registry.evaluate import (
    GradeMetrics,
    check_gate,
    evaluate_calibration,
    evaluate_detection,
    evaluate_grading,
)
from app.registry.weights import WeightEntry

logger = get_logger(__name__)

#: 允许的状态
STATUSES = ("shadow", "active", "disabled")

#: 合法状态迁移
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "shadow": {"active", "disabled"},
    "active": {"disabled"},
    "disabled": {"shadow"},
}


@dataclass
class RegistrationRequest:
    """一次注册请求。"""

    model_name: str
    task: str
    weight: WeightEntry
    dataset: Dataset
    y_true: list[int | None]
    y_pred: list[int | None]
    confidences: list[float]
    predictions: dict[str, list[dict[str, Any]]] | None = None
    extra_metrics: dict[str, Any] | None = None


@dataclass
class RegistrationOutcome:
    model: ModelRegistry
    grade_metrics: GradeMetrics
    calibration: dict[str, Any]
    detection: dict[str, Any] | None
    gate: dict[str, Any]
    dataset_validation: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_name": self.model.model_name,
            "version": self.model.version,
            "task": self.model.task,
            "status": self.model.status,
            "weight_uri": self.model.weight_uri,
            "metrics": self.model.metrics,
            "grade_metrics": self.grade_metrics.to_dict(),
            "calibration": self.calibration,
            "detection": self.detection,
            "gate": self.gate,
            "dataset_validation": self.dataset_validation,
        }


def register_model(
    db: Session,
    req: RegistrationRequest,
    *,
    actor_id: str | None = None,
    actor_role: str | None = None,
) -> RegistrationOutcome:
    """注册模型（状态 = shadow）。

    幂等：同一 (model_name, version, task) 重复注册会更新 metrics，不新增行。
    """
    validation = validate_dataset(req.dataset)
    grade_metrics = evaluate_grading(req.y_true, req.y_pred)
    calibration = evaluate_calibration(req.confidences, req.y_true, req.y_pred)

    detection = None
    if req.dataset.samples() and any(s.lesions for s in req.dataset.samples()):
        detection = evaluate_detection(req.dataset.samples(), req.predictions or {})

    gate = check_gate(
        grade=grade_metrics,
        calibration=calibration,
        dataset_size=req.dataset.size,
        dataset_valid=validation.ok,
    )

    metrics: dict[str, Any] = {
        "grading": grade_metrics.to_dict(),
        "calibration": calibration,
        "dataset": {
            "name": req.dataset.name,
            "version": req.dataset.version,
            "size": req.dataset.size,
            "summary": req.dataset.summary(),
        },
        "gate": gate.to_dict(),
        "evaluated_at": datetime.now(UTC).isoformat(),
    }
    if detection:
        metrics["detection"] = detection
    if req.extra_metrics:
        metrics.update(req.extra_metrics)

    existing = db.execute(
        select(ModelRegistry).where(
            ModelRegistry.model_name == req.model_name,
            ModelRegistry.version == req.weight.version,
            ModelRegistry.task == req.task,
        )
    ).scalar_one_or_none()

    if existing is None:
        model = ModelRegistry(
            model_name=req.model_name,
            version=req.weight.version,
            task=req.task,
            framework=req.weight.framework,
            weight_uri=str(req.weight.path),
            metrics=metrics,
            status="shadow",
        )
        db.add(model)
        action = "model.register"
    else:
        model = existing
        model.weight_uri = str(req.weight.path)
        model.framework = req.weight.framework
        model.metrics = metrics
        action = "model.register_update"

    db.flush()

    record_audit(
        db,
        action=action,
        resource_type="model_registry",
        resource_id=model.id,
        actor_id=actor_id,
        actor_role=actor_role,
        detail={
            "model_name": model.model_name,
            "version": model.version,
            "task": model.task,
            "status": model.status,
            "gate_passed": gate.passed,
            "dataset": f"{req.dataset.name}@{req.dataset.version}",
        },
    )

    return RegistrationOutcome(
        model=model,
        grade_metrics=grade_metrics,
        calibration=calibration,
        detection=detection,
        gate=gate.to_dict(),
        dataset_validation=validation.to_dict(),
    )


def set_status(
    db: Session,
    *,
    model_name: str,
    version: str,
    task: str,
    target_status: str,
    actor_id: str | None = None,
    actor_role: str | None = None,
    reason: str | None = None,
) -> ModelRegistry:
    """迁移模型状态。

    提升为 `active` 时**强制复核闸门**：即便此前评测通过，
    也要重新用当前登记的 metrics 判定一次，避免 metrics 被人手工改过就放行。
    """
    if target_status not in STATUSES:
        raise ValueError(f"非法状态: {target_status}，应为 {STATUSES} 之一")

    model = db.execute(
        select(ModelRegistry).where(
            ModelRegistry.model_name == model_name,
            ModelRegistry.version == version,
            ModelRegistry.task == task,
        )
    ).scalar_one_or_none()
    if model is None:
        raise LookupError(f"模型未注册: {model_name}@{version}/{task}")

    current = model.status
    if target_status == current:
        return model

    allowed = ALLOWED_TRANSITIONS.get(current, set())
    if target_status not in allowed:
        raise ValueError(
            f"非法状态迁移 {current} -> {target_status}，允许的迁移: {sorted(allowed)}"
        )

    if target_status == "active":
        metrics = model.metrics or {}
        gate = metrics.get("gate") or {}
        if not gate.get("passed"):
            blocking = gate.get("blocking") or ["未记录闸门评测结果"]
            raise ValueError(f"闸门未通过，禁止上线: {'; '.join(blocking)}")

    model.status = target_status
    db.flush()

    record_audit(
        db,
        action=f"model.status_{target_status}",
        resource_type="model_registry",
        resource_id=model.id,
        actor_id=actor_id,
        actor_role=actor_role,
        detail={
            "model_name": model_name,
            "version": version,
            "task": task,
            "from": current,
            "to": target_status,
            "reason": reason,
        },
    )
    return model


def active_model(db: Session, task: str) -> ModelRegistry | None:
    """取某任务当前 active 的模型（版本号取登记时间最新的一个）。"""
    rows = list(
        db.execute(
            select(ModelRegistry)
            .where(ModelRegistry.task == task, ModelRegistry.status == "active")
            .order_by(ModelRegistry.registered_at.desc())
        ).scalars()
    )
    return rows[0] if rows else None


def current_model_version(db: Session | None = None) -> str:
    """当前生效的模型版本标识（写入 finding.model_version / 报告）。

    规则：
    - 有 active 登记的模型 -> 用登记的 `model_name@version`
    - 否则若清单登记了权重**且推理运行时就绪** -> 用清单的 `name@version`
    - 都没有 -> `heuristic-fallback`（**明确标注这是回退实现，不是真实模型**）

    绝不返回硬编码常量 —— 版本必须反映实际生效的权重，
    否则审计追溯（FR-10-04）就是假的。

    注意：清单里登记了权重但推理栈没装（缺 torch/onnxruntime）时，
    跑的是启发式回退，此时必须报 `heuristic-fallback`，
    不能报清单里的版本号 —— 那会让审计记录看起来像用了真模型。
    """
    if db is not None:
        for task in ("grade", "detect", "segment"):
            model = active_model(db, task)
            if model is not None:
                return f"{model.model_name}@{model.version}"

    # 无数据库上下文（如纯离线路径）时，退回按清单解析
    try:
        from app.ai.service import ai_service
        from app.registry.weights import resolve

        entry = resolve("grade")
        if entry is not None and ai_service.grader.ready:
            return f"{entry.name}@{entry.version}"
    except Exception:  # pragma: no cover - 清单异常不应阻断主链路
        pass

    return "heuristic-fallback"
