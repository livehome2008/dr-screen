"""检查单 / 影像上传 / 推理 / 复核端点。"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas import (
    ImageOut,
    InferenceOut,
    OrderCreate,
    OrderOut,
    PatientOut,
    ReviewIn,
    ReviewOut,
    TaskAcceptedOut,
    UploadResponse,
)
from app.audit.service import record_audit
from app.core.config import settings
from app.core.db import get_db
from app.core.empi import empi_for_person
from app.core.logging import get_logger
from app.core.security import assert_org_scope, encrypt_field, get_current_user, require_roles
from app.models.entities import (
    ExamOrder,
    ExamStatus,
    ImageAsset,
    Laterality,
    Patient,
    ReviewAction,
    ReviewRecord,
    User,
    UserRole,
)
from app.pipeline import pipeline
from app.registry.service import current_model_version
from app.workers.inference import NoUsableImageError, run_inference
from app.workers.queue import queue, submit_inference
from app.workflow.service import (
    apply_review,
    check_report_completeness,
    lock_order_for_review,
    requires_double_review,
    transition,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/orders", tags=["orders"])


def _model_version(db: Session) -> str:
    """当前生效的模型版本（反映实际生效的权重，见 registry.service.current_model_version）。"""
    return current_model_version(db)


def _empi_hash(name: str, id_card: str | None) -> str:
    """院内患者（姓名 + 身份证）-> EMPI。

    委托给 `app.core.empi.empi_for_person` ——
    那里有**唯一**一份实现（见该模块 docstring：
    历史上本项目有三套 EMPI 算法，会导致同一个人分裂成多条记录）。
    """
    return empi_for_person(name, id_card)


@router.post("", response_model=OrderOut)
def create_order(
    payload: OrderCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.TECHNICIAN, UserRole.PRIMARY_DOCTOR)),
) -> ExamOrder:
    """创建检查单（FR-1-01 检查申请接收）。"""
    empi = _empi_hash(payload.patient.name, payload.patient.id_card)
    patient = db.execute(select(Patient).where(Patient.empi_hash == empi)).scalar_one_or_none()
    if patient is None:
        patient = Patient(
            empi_hash=empi,
            name_enc=encrypt_field(payload.patient.name),
            id_card_enc=encrypt_field(payload.patient.id_card),
            phone_enc=encrypt_field(payload.patient.phone),
            gender=payload.patient.gender,
            age=payload.patient.age,
            org_id=user.org_id,
            comorbidities=payload.patient.comorbidities,
            hba1c=payload.patient.hba1c,
        )
        db.add(patient)
        db.flush()
    else:
        patient.comorbidities = payload.patient.comorbidities or patient.comorbidities
        if payload.patient.hba1c is not None:
            patient.hba1c = payload.patient.hba1c
        # 手机号：补齐但不覆盖。
        #
        # 不覆盖是因为患者可能换了号，但**旧号可能仍然有效** ——
        # 直接覆盖会让之前发出去的提醒指向一个不再接听的号码。
        if payload.patient.phone and not patient.phone_enc:
            patient.phone_enc = encrypt_field(payload.patient.phone)

    order_no = payload.order_no or "EX" + datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")[:20]
    order = ExamOrder(
        order_no=order_no,
        patient_id=patient.id,
        org_id=user.org_id,
        apply_department=payload.apply_department,
        device_model=payload.device_model,
        status=ExamStatus.CREATED,
    )
    db.add(order)
    db.flush()
    record_audit(
        db,
        action="order.create",
        resource_type="exam_order",
        resource_id=order.id,
        actor_id=user.id,
        actor_role=user.role.value,
        org_id=user.org_id,
        detail={"order_no": order_no},
    )
    db.commit()
    db.refresh(order)
    return order


@router.get("", response_model=list[OrderOut])
def list_orders(
    status: str | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[ExamOrder]:
    """待复核队列（FR-7-01 按风险分排序）。"""
    stmt = select(ExamOrder)
    if status:
        stmt = stmt.where(ExamOrder.status == status)
    if user.role not in (UserRole.ADMIN, UserRole.AUDITOR, UserRole.READING_CENTER_DOCTOR):
        stmt = stmt.where(ExamOrder.org_id == user.org_id)
    stmt = stmt.order_by(ExamOrder.risk_score.desc(), ExamOrder.created_at.asc()).limit(limit)
    return list(db.execute(stmt).scalars())


@router.get("/{order_id}", response_model=dict)
def get_order(
    order_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    order = db.get(ExamOrder, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="检查单不存在")
    assert_org_scope(user, order.org_id)
    record_audit(
        db,
        action="order.view",
        resource_type="exam_order",
        resource_id=order.id,
        actor_id=user.id,
        actor_role=user.role.value,
        org_id=order.org_id,
    )
    db.commit()
    return {
        "order": OrderOut.model_validate(order).model_dump(),
        "patient": PatientOut(
            id=order.patient.id,
            name_masked="***",
            gender=order.patient.gender,
            age=order.patient.age,
            comorbidities=order.patient.comorbidities or [],
            hba1c=order.patient.hba1c,
        ).model_dump(),
        "images": [
            ImageOut.model_validate(i)
            .model_copy(update={"content_url": f"/orders/{order.id}/images/{i.id}/content"})
            .model_dump()
            for i in order.images
        ],
        "findings": [
            {
                "dr_grade": f.dr_grade,
                "confidence": f.confidence,
                "dme_level": f.dme_level.value,
                "rule_conflict": f.rule_conflict,
                "evidence": f.evidence,
                "lesions": f.lesions,
                "quadrant_counts": f.quadrant_counts,
                "model_version": f.model_version,
                "kb_version": f.kb_version,
                "engine": f.engine,
            }
            for f in order.findings
        ],
        "report": (
            {
                "report_no": order.report.report_no,
                "summary_line": order.report.summary_line,
                "findings_text": order.report.findings_text,
                "patient_text": order.report.patient_text,
                "advice_text": order.report.advice_text,
                "citations": order.report.citations,
                "signed_at": order.report.signed_at,
                "generator": order.report.generator,
                "degraded": order.report.degraded,
            }
            if order.report
            else None
        ),
        "reviews": [
            {
                "id": r.id,
                "action": r.action.value,
                "reviewer_id": r.reviewer_id,
                "ai_grade": r.ai_grade,
                "final_grade": r.final_grade,
                "reason_code": r.reason_code,
                "created_at": r.created_at,
            }
            for r in order.reviews
        ],
    }


@router.get("/{order_id}/images/{image_id}/content")
def get_image_content(
    order_id: str,
    image_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """按鉴权流式返回影像字节（阅片端 `<img>` 用）。

    ## 为什么不能把 `storage_uri` 直接给前端

    `storage_uri` 可能是：
    - 绝对本地路径（浏览器打不开）
    - `local://…` / `s3://…`（浏览器更打不开）

    所以阅片端必须走这条受 RBAC + 机构隔离保护的取图接口，
    再由前端用带 Bearer 的请求换成 blob URL。
    """
    from fastapi.responses import Response

    from app.core.storage import get_bytes

    order = db.get(ExamOrder, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="检查单不存在")
    assert_org_scope(user, order.org_id)

    asset = db.get(ImageAsset, image_id)
    if asset is None or asset.order_id != order.id:
        raise HTTPException(status_code=404, detail="影像不存在")

    try:
        data = get_bytes(asset.storage_uri)
    except Exception as exc:
        raise HTTPException(status_code=404, detail="影像文件不可用") from exc

    fmt = (asset.source_format or "").lower()
    media = {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "tif": "image/tiff",
        "tiff": "image/tiff",
        "dcm": "application/dicom",
        "dicom": "application/dicom",
    }.get(fmt, "application/octet-stream")
    return Response(content=data, media_type=media)


@router.post("/{order_id}/images", response_model=UploadResponse)
async def upload_image(
    order_id: str,
    file: UploadFile = File(...),
    eye: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.TECHNICIAN, UserRole.PRIMARY_DOCTOR)),
) -> UploadResponse:
    """影像接入 + 质控（FR-1-01、FR-2-01/02/03）。

    质控不可用时：状态置 Rejected，返回可执行的重拍话术，**不进入推理**。
    """
    order = db.get(ExamOrder, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="检查单不存在")
    assert_org_scope(user, order.org_id)

    suffix = Path(file.filename or "upload.jpg").suffix.lower() or ".jpg"
    if suffix not in {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".dcm", ".dicom"}:
        raise HTTPException(status_code=415, detail=f"不支持的文件类型: {suffix}")
    content = await file.read()
    if len(content) > settings.upload_max_mb * 1024 * 1024:
        raise HTTPException(status_code=413, detail="文件超过大小限制")

    from app.core.storage import image_key, materialize, put_bytes

    filename = f"{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}{suffix}"
    key = image_key(order.id, filename)
    content_type = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
        ".dcm": "application/dicom",
        ".dicom": "application/dicom",
    }.get(suffix)
    storage_uri = put_bytes(key, content, content_type=content_type)

    # 预处理 + 质控（OpenCV/Pillow 需要本地路径 → materialize）
    with materialize(storage_uri, suffix=suffix) as local_path:
        result = pipeline.run(str(local_path))
    prep = result.prep
    assert prep is not None
    quality = result.quality
    assert quality is not None

    detected_eye = prep.meta.get("laterality", "U")
    laterality = Laterality(detected_eye) if detected_eye in {"R", "L", "U"} else Laterality.UNKNOWN
    if eye and eye.upper() in {"R", "L"}:
        laterality = Laterality(eye.upper())

    asset = ImageAsset(
        order_id=order.id,
        eye=laterality,
        modality=prep.meta.get("modality", "JPEG"),
        source_format=suffix.lstrip("."),
        storage_uri=storage_uri,
        width=prep.meta.get("processed_size", [None, None])[0],
        height=prep.meta.get("processed_size", [None, None])[1],
        preprocessing=prep.meta,
        quality=quality.to_dict(),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    db.add(asset)
    db.flush()

    record_audit(
        db,
        action="image.upload",
        resource_type="image_asset",
        resource_id=asset.id,
        actor_id=user.id,
        actor_role=user.role.value,
        org_id=order.org_id,
        detail={
            "order_id": order.id,
            "eye": laterality.value,
            "quality": quality.grade,
            "sha256": asset.sha256,
        },
    )

    if quality.grade == "unusable":
        order.status = ExamStatus.REJECTED
        order.reject_reason = quality.guidance or "图像质量不可用"
        db.commit()
        return UploadResponse(
            order_id=order.id,
            image_id=asset.id,
            eye=laterality,
            eye_detected=bool(prep.meta.get("laterality_confident")),
            quality_grade=quality.grade,
            quality_scores=quality.scores,
            defects=quality.defects,
            retake_guidance=quality.guidance,
            accepted=False,
        )

    transition(db, order, ExamStatus.UPLOADED)
    db.commit()
    return UploadResponse(
        order_id=order.id,
        image_id=asset.id,
        eye=laterality,
        eye_detected=bool(prep.meta.get("laterality_confident")),
        quality_grade=quality.grade,
        quality_scores=quality.scores,
        defects=quality.defects,
        retake_guidance=quality.guidance,
        accepted=True,
    )


@router.post("/{order_id}/infer", response_model=InferenceOut)
def infer(
    order_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.TECHNICIAN, UserRole.OPHTHALMOLOGIST)),
) -> InferenceOut:
    """执行推理，产出结构化 finding + 报告草稿（PRD §6.1）。

    同步路径。核心逻辑在 `app.workers.inference.run_inference`，
    与异步 worker 共用同一份实现 —— 保证两条路径算出的分级一致。
    """
    order = db.get(ExamOrder, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="检查单不存在")
    assert_org_scope(user, order.org_id)
    if order.status in (ExamStatus.SIGNED, ExamStatus.FOLLOW_UP):
        raise HTTPException(status_code=409, detail="报告已签发，不可重新推理")

    try:
        result = run_inference(db, order)
    except NoUsableImageError as exc:
        db.commit()
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    record_audit(
        db,
        action="order.infer",
        resource_type="exam_order",
        resource_id=order.id,
        actor_id=user.id,
        actor_role=user.role.value,
        org_id=order.org_id,
        detail={
            "model_version": result["model_version"],
            "kb_version": result["kb_version"],
            "dr_grade": result["dr_grade"],
            "confidence": result["confidence"],
            "rule_conflict": result["rule_conflict"],
        },
    )
    db.commit()

    return InferenceOut(
        order_id=result["order_id"],
        image_id=result["image_id"],
        eye=result["eye"],
        model_version=result["model_version"],
        kb_version=result["kb_version"],
        engine=result["engine"],
        dr_grade=result["dr_grade"],
        grade_label=result["grade_label"],
        grade_probabilities=result["grade_probabilities"],
        confidence=result["confidence"],
        dme_level=result["dme_level"],
        dme_evidence=result["dme_evidence"],
        rule_evidence=result["rule_evidence"],
        rule_conflict=result["rule_conflict"],
        evidence=result["evidence"],
        lesions=result["lesions"],
        quadrant_counts=result["quadrant_counts"],
        other_findings=result["other_findings"],
        # 转诊判定（FR-4-02）：中度 NPDR 及以上 或 疑似 DME。
        #
        # 早先这里写的是 `order.risk_score >= 0` —— 风险分恒为非负，
        # 所以这个表达式**永远是 True**，连 0 级无 DME 的病例都会被标成
        # 「转诊必需」。正确判据是分级 + DME。
        referral_required=result["referral_required"],
        latency_ms=result["latency_ms"],
    )


@router.post("/{order_id}/infer-async", response_model=TaskAcceptedOut, status_code=202)
def infer_async(
    order_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.TECHNICIAN, UserRole.OPHTHALMOLOGIST)),
) -> TaskAcceptedOut:
    """提交异步推理任务，立即返回 202 + 任务 ID（PRD §8 第 5 项）。

    进度通过 `GET /api/v1/tasks/{job_id}` 或 `GET /api/v1/tasks/{job_id}/stream` 查询。
    """
    order = db.get(ExamOrder, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="检查单不存在")
    assert_org_scope(user, order.org_id)
    if order.status in (ExamStatus.SIGNED, ExamStatus.FOLLOW_UP):
        raise HTTPException(status_code=409, detail="报告已签发，不可重新推理")

    job = submit_inference(order_id)
    record_audit(
        db,
        action="order.infer_async",
        resource_type="exam_order",
        resource_id=order.id,
        actor_id=user.id,
        actor_role=user.role.value,
        org_id=order.org_id,
        detail={"job_id": job.id, "backend": queue.name},
    )
    db.commit()

    return TaskAcceptedOut(
        job_id=job.id,
        order_id=order.id,
        status=job.status,
        poll_url=f"{settings.api_prefix}/tasks/{job.id}",
        stream_url=f"{settings.api_prefix}/tasks/{job.id}/stream",
        backend=queue.name,
    )


@router.post("/{order_id}/review", response_model=ReviewOut)
def review(
    order_id: str,
    payload: ReviewIn,
    db: Session = Depends(get_db),
    user: User = Depends(
        require_roles(
            UserRole.OPHTHALMOLOGIST,
            UserRole.READING_CENTER_DOCTOR,
            UserRole.QC_MANAGER,
        )
    ),
) -> ReviewRecord:
    """复核：采纳 / 修改 / 驳回 / 升级（PRD §7.8）。"""
    # 签名是终态操作，必须**先拿行锁**再读状态 ——
    # 否则两个医师并发签名会双双通过「报告已签名」校验，
    # 留下一条 signed=True 的孤儿复核记录，其中一位的签名被静默覆盖。
    # 详见 app/workflow/service.py::lock_order_for_review 的说明。
    order = lock_order_for_review(db, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="检查单不存在")
    assert_org_scope(user, order.org_id)

    if order.status == ExamStatus.DRAFT:
        transition(db, order, ExamStatus.IN_REVIEW)
    elif order.status == ExamStatus.SIGNED:
        raise HTTPException(status_code=409, detail="报告已签发，不可重复复核")

    if payload.action in (ReviewAction.ADOPT, ReviewAction.MODIFY) and payload.signature:
        if not order.report:
            raise HTTPException(status_code=409, detail="报告尚未生成")
        missing = check_report_completeness(order.report)
        if missing:
            raise HTTPException(
                status_code=422, detail=f"报告字段缺失，不可签发: {', '.join(missing)}"
            )

    record = apply_review(
        db,
        order=order,
        reviewer=user,
        action=payload.action,
        reason_code=payload.reason_code,
        reason_text=payload.reason_text,
        final_grade=payload.final_grade,
        doctor_opinion=payload.doctor_opinion,
        signature=payload.signature,
        payload=payload.payload,
    )
    db.commit()
    db.refresh(record)
    return record


@router.get("/{order_id}/reviews", response_model=list[ReviewOut])
def list_reviews(
    order_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[ReviewRecord]:
    order = db.get(ExamOrder, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="检查单不存在")
    assert_org_scope(user, order.org_id)
    return list(db.execute(select(ReviewRecord).where(ReviewRecord.order_id == order_id)).scalars())


@router.get("/{order_id}/double-review")
def double_review_required(
    order_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    order = db.get(ExamOrder, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="检查单不存在")
    return {"required": requires_double_review(order)}
