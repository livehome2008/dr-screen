"""3D 可视化后端接口（M12）。

合规护栏（FR-12-08 / PRD §18.7）：
- 3D 模块无诊断输出接口，仅提供可视化数据与患教文案检索
- 全场景返回"示意可视化，不用于诊断与测量"标识
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.audit.service import record_audit
from app.core.db import get_db
from app.core.security import get_current_user
from app.models.entities import ExamOrder, User
from app.rag.service import rag_service
from app.three.mapping import demo_scene, map_lesions_to_sphere

router = APIRouter(prefix="/three", tags=["3d"])


@router.get("/demo/{grade}")
def demo(grade: int) -> dict[str, Any]:
    """分级驱动的示意演示场景（FR-12-03）。"""
    if grade < 0 or grade > 4:
        raise HTTPException(status_code=422, detail="分级取值范围为 0-4")
    return demo_scene(grade)


@router.get("/order/{order_id}")
def order_scene(
    order_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """个人报告 3D 视图（FR-12-02）。"""
    order = db.get(ExamOrder, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="检查单不存在")
    findings = order.findings
    if not findings:
        raise HTTPException(status_code=409, detail="该检查单尚无推理结果")

    worst = max(findings, key=lambda f: f.dr_grade)
    lesions = worst.lesions or []
    image = order.images[0] if order.images else None
    size = (image.width or 1024, image.height or 1024) if image else (1024, 1024)
    pre = (image.preprocessing if image else {}) or {}
    disk = pre.get("disk_center")
    macula = pre.get("macula_center")
    mapping = map_lesions_to_sphere(
        lesions,
        image_size=size,
        disk_center=(disk[0], disk[1]) if disk else None,
        macula_center=(macula[0], macula[1]) if macula else None,
    )
    record_audit(
        db,
        action="three.view",
        resource_type="exam_order",
        resource_id=order.id,
        actor_id=user.id,
        actor_role=user.role.value,
        org_id=order.org_id,
        detail={"lesions": len(lesions)},
    )
    db.commit()
    return {
        "order_id": order.id,
        "dr_grade": worst.dr_grade,
        "is_demo": False,
        "watermark": "示意可视化，不用于诊断与测量",
        "lesions": lesions,
        "sphere": mapping.to_dict(),
    }


@router.get("/lesion/{lesion_type}/explain")
def explain_lesion(
    lesion_type: str,
    audience: str = "patient",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """点击病灶的 RAG 解释（FR-12-04 / §18.6）。"""
    question = f"{lesion_type} 是什么，严重吗，需要怎么处理"
    result = rag_service.ask(question=question, audience=audience)
    return {
        "lesion_type": lesion_type,
        "answer": result["answer"],
        "citations": result["citations"],
        "refused": result["refused"],
        "generator": result["generator"],
    }
