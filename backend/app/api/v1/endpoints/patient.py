"""患者端接口（PRD §8 第 6 项）。

## 鉴权模型

患者端**不走 JWT / RBAC**。原因是患者不是系统用户：
- 患者没有账号、没有角色、没有密码
- 患者只应该看到「自己那份报告」，且只在**有限时间内**看到

所以这里用**限时令牌**：医师签发报告时生成令牌，
打印成二维码贴在报告/短信发给患者。患者扫码即得。

## 越权防线

一个令牌只能访问**一个订单**（令牌里就只含订单 ID）。
患者拿到 A 的令牌，无法访问 B 的报告 —— 这是结构性保证，
不是靠代码里 if 判断。

患者端接口**只返回患者版字段**，不返回专业判读细节。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import require_roles
from app.models.entities import ExamOrder, UserRole
from app.patient.service import (
    PatientTokenError,
    issue_token,
    patient_access,
    qr_payload,
    verification_detail,
    verify_token,
)

router = APIRouter(prefix="/patient", tags=["patient"])


@router.get("/reports/{token}")
def get_patient_report(token: str, db: Session = Depends(get_db)) -> dict:
    """患者查看自己的报告（通俗版）。

    令牌错误或过期统一返回 404 —— 不告诉调用方是「令牌不存在」
    还是「令牌过期」，避免令牌探测。
    """
    try:
        order_id = verify_token(token)
    except PatientTokenError as exc:
        raise HTTPException(status_code=404, detail="链接无效或已过期，请联系医院重新获取") from exc

    access = patient_access(db, order_id)
    if access is None:
        # 订单不存在 / 未签发 —— 同样统一 404
        raise HTTPException(status_code=404, detail="链接无效或已过期，请联系医院重新获取")

    return access.to_dict()


@router.get("/reports/{token}/verify")
def verify_patient_report(token: str, db: Session = Depends(get_db)) -> dict:
    """患者验证报告真伪。

    返回逐项校验结果，而不是一个布尔值 ——
    医院/监管方需要知道「哪一项没过」。
    """
    try:
        order_id = verify_token(token)
    except PatientTokenError as exc:
        raise HTTPException(status_code=404, detail="链接无效或已过期，请联系医院重新获取") from exc

    order = db.get(ExamOrder, order_id)
    if order is None or order.report is None:
        raise HTTPException(status_code=404, detail="链接无效或已过期，请联系医院重新获取")

    return verification_detail(order.report)


@router.post("/reports/{order_id}/token")
def create_patient_token(
    order_id: str,
    base_url: str = Query(default="", description="H5 前端地址，用于拼二维码"),
    db: Session = Depends(get_db),
    user=Depends(require_roles(UserRole.OPHTHALMOLOGIST, UserRole.PRIMARY_DOCTOR)),
) -> dict:
    """医师为已签发的报告签发患者令牌（生成二维码）。

    只能给**已签发**的报告签发 —— 未签发的报告内容还可能变。
    """
    order = db.get(ExamOrder, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="检查单不存在")
    if order.report is None or order.report.signed_at is None:
        raise HTTPException(status_code=409, detail="报告尚未签发，无法生成患者链接")

    token = issue_token(order_id)
    return qr_payload(token, base_url)


@router.get("/orders/{order_id}/qr")
def get_patient_qr(
    order_id: str,
    base_url: str = Query(default="", description="H5 前端地址，用于拼二维码"),
    db: Session = Depends(get_db),
    user=Depends(require_roles(UserRole.OPHTHALMOLOGIST, UserRole.PRIMARY_DOCTOR)),
) -> dict:
    """医师端取患者二维码内容（FR-5-05）。

    与 POST 版本共存：GET 便于在报告页直接 <img> 预览。
    """
    order = db.get(ExamOrder, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="检查单不存在")
    if order.report is None or order.report.signed_at is None:
        raise HTTPException(status_code=409, detail="报告尚未签发，无法生成患者链接")

    token = issue_token(order_id)
    return qr_payload(token, base_url)


@router.post("/reports/{token}/ask")
def patient_ask(token: str, payload: dict, db: Session = Depends(get_db)) -> dict:
    """患者端问答（令牌鉴权，强制 audience=patient）。

    ## 为什么单独开一条，而不是复用 `/ask`

    `/ask` 要 JWT。患者没有账号 —— 只有扫码拿到的限时令牌。
    所以这条用令牌换订单 ID，再强制走患者侧红线路径
    （患教域 K7、拒答专业诊断问题）。

    患者**不能**自己指定 audience / order_id ——
    否则就能绕开令牌的「一令牌一订单」结构，去问别人的单。
    """
    from app.audit.service import record_audit
    from app.core.config import settings
    from app.rag.service import rag_service

    try:
        order_id = verify_token(token)
    except PatientTokenError as exc:
        raise HTTPException(status_code=404, detail="链接无效或已过期，请联系医院重新获取") from exc

    access = patient_access(db, order_id)
    if access is None:
        raise HTTPException(status_code=404, detail="链接无效或已过期，请联系医院重新获取")

    question = str(payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=422, detail="请输入问题")
    if len(question) > 1000:
        raise HTTPException(status_code=422, detail="问题过长")

    population = None
    order = db.get(ExamOrder, order_id)
    if order and order.patient and order.patient.comorbidities:
        population = order.patient.comorbidities[0]

    result = rag_service.ask(
        question=question,
        audience="patient",
        population=population,
        order_id=order_id,
    )
    record_audit(
        db,
        action="rag.ask.patient",
        resource_type="rag_query",
        resource_id=order_id,
        actor_id=None,
        actor_role="patient",
        org_id=order.org_id if order else None,
        detail={
            "audience": "patient",
            "refused": result["refused"],
            "generator": result["generator"],
            "citations": len(result["citations"]),
        },
    )
    db.commit()
    return {
        "answer": result["answer"],
        "refused": result["refused"],
        "refusal_reason": result["refusal_reason"],
        "confidence": result["confidence"],
        "generator": result["generator"],
        "kb_version": settings.kb_version,
        # 患者端**不返回** citations —— 那是专业出处，会诱导自行解读。
    }
