"""模型注册 / 权重与数据集治理端点（FR-10-04）。

面向算法工程师与管理员。**注册与上线是两个动作**：
- `POST /registry/models` 用注册数据集上的评测结果注册模型 -> 状态 `shadow`
- `POST /registry/models/{...}/status` 提升为 `active` —— 强制复核闸门

这样保证了：线上生效的模型，一定是在注册数据集上跑出过指标、
且通过漏诊/校准闸门的版本。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.logging import get_logger
from app.core.security import get_current_user, require_roles
from app.models.entities import ModelRegistry, User, UserRole
from app.registry.dataset import (
    DatasetError,
    validate_dataset,
)
from app.registry.dataset import (
    load_all as load_datasets,
)
from app.registry.dataset import (
    manifest_health as dataset_health,
)
from app.registry.service import current_model_version, set_status
from app.registry.weights import ManifestError
from app.registry.weights import manifest_health as weights_health

logger = get_logger(__name__)
router = APIRouter(prefix="/registry", tags=["registry"])

#: 只有这些角色可以操作模型注册
REGISTRY_ROLES = (UserRole.ALGO_ENGINEER, UserRole.ADMIN)


@router.get("/weights")
def weights_status(
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """权重清单健康度：哪些权重已登记、文件是否存在、校验是否通过。"""
    try:
        return weights_health()
    except ManifestError as exc:
        raise HTTPException(status_code=500, detail=f"权重清单配置错误: {exc}") from exc


@router.get("/datasets")
def datasets_status(
    name: str | None = None,
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """注册数据集清单与校验结果（含划分泄漏检测）。"""
    try:
        health = dataset_health()
    except DatasetError as exc:
        raise HTTPException(status_code=500, detail=f"数据集清单配置错误: {exc}") from exc

    if name:
        datasets = [d for d in health["datasets"] if d["name"] == name]
        if not datasets:
            raise HTTPException(status_code=404, detail=f"数据集未登记: {name}")
        return {"datasets": datasets}
    return health


@router.post("/datasets/{name}/validate")
def validate_named_dataset(
    name: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*REGISTRY_ROLES)),
) -> dict[str, Any]:
    """重新校验一个数据集（登记/上线前必做）。"""
    try:
        datasets = load_datasets()
    except DatasetError as exc:
        raise HTTPException(status_code=500, detail=f"数据集清单配置错误: {exc}") from exc

    ds = datasets.get(name)
    if ds is None:
        raise HTTPException(status_code=404, detail=f"数据集未登记: {name}")

    result = validate_dataset(ds)
    return {
        "name": name,
        "version": ds.version,
        "summary": ds.summary(),
        "validation": result.to_dict(),
    }


@router.get("/models")
def list_registered_models(
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*REGISTRY_ROLES, UserRole.AUDITOR)),
) -> list[dict[str, Any]]:
    """已注册模型列表（含闸门结果）。

    限定角色：该响应含 `weight_uri`（权重文件的服务端路径），属运维信息，
    不应下发给采集技师等临床角色。
    """
    rows = list(db.execute(select(ModelRegistry)).scalars())
    return [
        {
            "model_name": m.model_name,
            "version": m.version,
            "task": m.task,
            "framework": m.framework,
            "weight_uri": m.weight_uri,
            "status": m.status,
            "gate_passed": (m.metrics or {}).get("gate", {}).get("passed"),
            "metrics": m.metrics,
            "registered_at": m.registered_at,
        }
        for m in rows
    ]


@router.get("/current")
def current_version(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """当前生效的模型版本（与写入 finding/报告的版本一致）。"""
    return {"model_version": current_model_version(db)}


@router.get("/calibration")
def calibration_report(
    since_days: int = Query(365, ge=1, le=3650),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*REGISTRY_ROLES)),
) -> dict[str, Any]:
    """用真实复核数据做置信度标定分析（PRD §8 第 8 项）。

    数据来源：医师复核记录 —— 模型当时给出的分级概率 vs 医师最终判定的分级。

    返回标定前后的对比（ECE / MCE / Brier / 可靠性曲线）与建议温度。

    ## 诚实边界

    只有**被复核过**的病例有标签，复核本身不是随机抽样
    （低置信度、冲突病例更可能被复核），所以结果是
    **「被复核人群上的校准」，不是全人群校准**。
    响应里的 `notes` 会明确标注这一点。
    """
    from app.registry.calibration import build_calibration_dataset
    from app.registry.calibration import calibration_report as build_report

    probs, labels = build_calibration_dataset(db, since_days=since_days)
    if not probs:
        return {
            "n": 0,
            "notes": [
                f"最近 {since_days} 天内没有可用于标定的复核样本",
                "标定需要医师复核记录（ReviewRecord）作为标签来源",
            ],
        }
    return build_report(probs, labels)


@router.post("/calibration/fit")
def fit_calibration(
    since_days: int = Query(365, ge=1, le=3650),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*REGISTRY_ROLES)),
) -> dict[str, Any]:
    """拟合温度标定参数（只读计算，不改变线上行为）。

    返回建议的 `temperature`。**不会自动生效** ——
    生效需要走模型注册与上线流程（FR-10-04），由人工确认后登记。
    """
    from app.registry.calibration import build_calibration_dataset, fit_temperature

    probs, labels = build_calibration_dataset(db, since_days=since_days)
    if not probs:
        raise HTTPException(status_code=404, detail="没有可用于标定的复核样本")
    params = fit_temperature(probs, labels)
    return {
        "params": params.to_dict(),
        "applied": False,
        "notes": [
            "本接口只计算建议值，不会改变线上行为",
            "生效需走模型注册与上线流程（FR-10-04）",
            "模型版本变更后必须重新标定",
        ],
    }


@router.post("/models/{model_name}/{version}/{task}/status")
def change_model_status(
    model_name: str,
    version: str,
    task: str,
    target_status: str = Query(..., pattern="^(shadow|active|disabled)$"),
    reason: str | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*REGISTRY_ROLES)),
) -> dict[str, Any]:
    """迁移模型状态（shadow <-> active <-> disabled）。

    提升为 `active` 时强制复核闸门：通过才放行，否则 409 并给出缺什么。
    """
    try:
        model = set_status(
            db,
            model_name=model_name,
            version=version,
            task=task,
            target_status=target_status,
            actor_id=user.id,
            actor_role=user.role.value,
            reason=reason,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    db.commit()
    return {
        "model_name": model.model_name,
        "version": model.version,
        "task": model.task,
        "status": model.status,
        "gate_passed": (model.metrics or {}).get("gate", {}).get("passed"),
    }


@router.post("/weights/reload")
def reload_weights(
    user: User = Depends(require_roles(*REGISTRY_ROLES)),
) -> dict[str, Any]:
    """按当前清单重新解析并加载权重（无需重启进程）。"""
    from app.ai.service import ai_service

    try:
        engines = ai_service.reload_weights()
    except ManifestError as exc:
        raise HTTPException(status_code=500, detail=f"权重清单配置错误: {exc}") from exc
    return {"engines": engines}
