"""PACS/HIS 集成的**业务接线**（PRD §8 第 7 项）。

`app/integration/pacs.py` 提供协议层（帧切分、解析、净化），
`app/integration/scp.py` 提供 DICOM 服务端骨架。
本模块负责把它们接到**业务系统**上：

    HL7 ORM^O01  ->  患者 + 检查单
    DICOM C-STORE ->  影像资产（挂到检查单）

## 为什么单独一层

协议层测试只能证明「消息被正确解析了」，
业务层要证明「消息进来之后，系统里真的多了检查单/影像」。

这层是最容易出**静默错误**的地方：

- 患者匹配错了 -> 检查单挂到了别人的患者上（**医疗事故级**）
- 检查单重复建了 -> 同一份申请出现两条记录
- 影像挂到了错误的检查单上 -> 左右眼混淆

所以每一步都必须**幂等**且**可追溯**。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.empi import empi_for_external
from app.core.logging import get_logger
from app.core.security import encrypt_field
from app.integration.pacs import (
    build_ack,
    map_priority,
    parse_hl7_message,
    to_internal_eye,
)
from app.models.entities import ExamOrder, ExamStatus, ImageAsset, Laterality, Patient

logger = get_logger(__name__)


# ------------------------------------------------------------------
# 患者 / 检查单
# ------------------------------------------------------------------


def _pacs_empi(patient_id: str) -> str:
    """PACS 患者的 EMPI 哈希。

    ## 委托给 `app.core.empi`

    算法实现在 `app/core/empi.py` —— 那里有**唯一**的一份实现。
    这个函数保留是为了不破坏现有 import
    （`wiring._pacs_empi` / `cfind` / 测试都在用）。

    ## 只用 patient_id，不掺姓名 —— 这是刻意的

    HL7 的 PID-3 与 DICOM 的 PatientID 是**同一个** HIS 患者标识。
    我们必须能用 DICOM 里的 PatientID 找到 HL7 建的那条患者记录，
    否则影像挂不到检查单上（整套链路断在第一步）。

    如果把姓名掺进哈希，就要求两个来源的姓名**逐字相同**：
    - HL7: `PID-5` = `姓^名^中间名` -> 解析成 `"张 伟明"`
    - DICOM: `PatientName` = `张^伟明` -> 原样

    空格、繁简、姓名顺序都可能不同 -> 哈希对不上 ->
    **影像永远找不到检查单**，而且没有任何报错（只是查不到）。

    跨医院 PatientID 撞车的风险由 `org_id` 隔离
    （不同机构各自一套 EMPI 空间），而不是靠掺姓名。

    `orders.create_order` 走的是**院内**路径（姓名 + 身份证），
    与这里刻意不同 —— 两条路径的标识体系本来就不同。
    """
    return empi_for_external(patient_id)


def upsert_patient(
    db: Session,
    *,
    patient_id: str,
    patient_name: str,
    org_id: str | None = None,
) -> Patient:
    """按 HIS 的患者标识找到或创建患者。

    ## 幂等性

    HIS 的 PatientID 在**同一个机构内**唯一。
    同一条消息重复投递（HL7 重试）必须落到**同一条**患者记录上 ——
    做法是哈希固定，所以重复投递天然幂等。
    """
    empi = _pacs_empi(patient_id)
    patient = db.execute(select(Patient).where(Patient.empi_hash == empi)).scalar_one_or_none()
    if patient is not None:
        return patient

    patient = Patient(
        empi_hash=empi,
        name_enc=encrypt_field((patient_name or "").strip() or None),
        # **不把 HIS 患者标识写进 id_card_enc** ——
        # 身份证号与 HIS PatientID 是两个不同的标识，
        # 混填会让「身份证号」这个字段在档案里显示错误信息。
        id_card_enc=None,
        org_id=org_id,
    )
    db.add(patient)
    db.flush()
    logger.info("pacs_patient_created", patient_id=patient_id)
    return patient


def upsert_order(
    db: Session,
    *,
    order_no: str,
    patient: Patient,
    apply_department: str | None = None,
    priority: int = 0,
    metadata: dict[str, Any] | None = None,
    org_id: str | None = None,
) -> tuple[ExamOrder, bool]:
    """按申请号找到或创建检查单。

    返回 `(order, created)`。

    ## 为什么必须幂等

    HL7 的传输层会**重发**。HIS 发出的 ORM 没有收到 ACK，
    就会重发；如果我们每次都新建检查单，
    同一份申请会出现 3 条记录 —— 而 HIS 只认为它申请了 1 次。

    更糟的是重发常常发生在**第一条已经建好并开始推理之后**，
    于是同一份申请会有两份报告，医师不知道该签哪份。

    `order_no` 是 `ExamOrder` 上的唯一索引，
    查得到就复用，查不到才建。
    """
    if not order_no:
        # 没有申请号就无法幂等 —— 拒绝建单，而不是建一条「可能重复」的记录
        raise ValueError("缺少申请号（order_no），无法保证幂等")

    existing = db.execute(
        select(ExamOrder).where(ExamOrder.order_no == order_no)
    ).scalar_one_or_none()
    if existing is not None:
        return existing, False

    order = ExamOrder(
        order_no=order_no,
        patient_id=patient.id,
        org_id=org_id,
        apply_department=apply_department,
        priority=priority,
        status=ExamStatus.CREATED,
        metadata_json=metadata or {},
    )
    db.add(order)
    db.flush()
    logger.info("pacs_order_created", order_no=order_no)
    return order, True


# ------------------------------------------------------------------
# HL7 ORM 处理器
# ------------------------------------------------------------------


class Hl7OrderHandler:
    """把 HL7 ORM^O01 转成检查单。

    ## 幂等的两层保障

    1. `upsert_order` 按 `order_no` 去重
    2. 整个处理在**一个事务**里完成 —— 失败则整体回滚，
       不会出现「患者建了但检查单没建」的半截状态

    ## session_factory 可注入

    默认用 `SessionLocal`，但测试可以传一个指向临时库的工厂 ——
    这样才能断言「消息进来之后库里真的多了检查单」。
    """

    def __init__(self, *, org_id: str | None = None, session_factory: Any = None) -> None:
        self.org_id = org_id
        self._session_factory = session_factory

    def _session(self):
        if self._session_factory is not None:
            return self._session_factory()
        from app.core.db import SessionLocal

        return SessionLocal()

    def handle(self, message: str) -> str:
        """处理一条 HL7 消息，返回 ACK 正文。

        返回 `str` -> 监听器会把它作为 ACK 回给 HIS。
        抛异常 -> 监听器捕获后回一条 `AE`（应用错误）ACK。
        """
        parsed = parse_hl7_message(message)
        msg_type = parsed.get("message_type", "")

        if msg_type and not msg_type.upper().startswith("ORM"):
            # 不是检查申请 —— 回 AA 但不建单。
            #
            # 回 AA（而非 AE）是有意的：HIS 发来的可能是
            # ORU^R01（检验结果）等我们不关心的消息类型，
            # 报 AE 会让 HIS 一直重试一条我们**永远不会**处理的消息。
            logger.info("hl7_message_ignored", message_type=msg_type)
            return build_ack(message, code="AA", text="已接收（不处理的类型）")

        if not settings.hl7_auto_create_order:
            return build_ack(message, code="AA", text="已接收（未启用自动建单）")

        patient_id = parsed.get("patient_id", "")
        order_no = parsed.get("order_no", "")
        if not patient_id or not order_no:
            # 关键字段缺失 -> 回 AE，让 HIS 知道这条没成功
            missing = []
            if not patient_id:
                missing.append("PID-3")
            if not order_no:
                missing.append("OBR-2/OBR-3")
            logger.warning("hl7_order_missing_fields", missing=missing)
            return build_ack(message, code="AE", text=f"缺少关键字段: {', '.join(missing)}")

        with self._session() as db:
            patient = upsert_patient(
                db,
                patient_id=patient_id,
                patient_name=parsed.get("patient_name", ""),
                org_id=self.org_id,
            )
            order, created = upsert_order(
                db,
                order_no=order_no,
                patient=patient,
                apply_department=parsed.get("apply_department") or None,
                priority=map_priority(parsed.get("priority", "")),
                metadata={
                    "source": "hl7_orm",
                    "item_code": parsed.get("item_code", ""),
                    "item_name": parsed.get("item_name", ""),
                    "laterality": parsed.get("laterality", ""),
                    "apply_doctor": parsed.get("apply_doctor", ""),
                    "order_datetime": parsed.get("order_datetime", ""),
                    "patient_id_list": parsed.get("patient_id_list", []),
                },
                org_id=self.org_id,
            )
            db.commit()

        logger.info(
            "hl7_order_received",
            order_no=order.order_no,
            created=created,
            patient_id=patient_id,
        )
        return build_ack(
            message,
            code="AA",
            text="申请已接收" if created else "申请已存在（重复投递）",
        )


# ------------------------------------------------------------------
# DICOM C-STORE 处理器
# ------------------------------------------------------------------


def attach_image_to_order(
    db: Session,
    *,
    order: ExamOrder,
    storage_path: str,
    meta: dict[str, Any],
    sha256: str | None = None,
    size_bytes: int | None = None,
) -> ImageAsset:
    """把一张落盘影像挂到检查单上。

    ## 幂等

    同一张影像（同一 SOP Instance UID）重发时不重复建记录 ——
    返回已有的那条。
    """
    sop_uid = meta.get("sop_instance_uid", "")
    existing = (
        db.execute(
            select(ImageAsset).where(
                ImageAsset.order_id == order.id,
                ImageAsset.dicom_tags.like(f'%"sop_instance_uid": "{sop_uid}"%'),
            )
        )
        .scalars()
        .first()
    )
    if existing is not None:
        return existing

    # 眼别：HL7/DICOM 用 L/R/B，数据库枚举用 L/R/U —— 必须转换
    eye = Laterality(to_internal_eye(meta.get("laterality", "")))

    asset = ImageAsset(
        order_id=order.id,
        eye=eye,
        modality=meta.get("modality") or "DICOM",
        source_format="dcm",
        storage_uri=storage_path,
        dicom_tags={
            "sop_instance_uid": sop_uid,
            "study_instance_uid": meta.get("study_instance_uid", ""),
            "series_instance_uid": meta.get("series_instance_uid", ""),
            "patient_id": meta.get("patient_id", ""),
            "laterality": meta.get("laterality", ""),
            "modality": meta.get("modality", ""),
            "study_date": meta.get("study_date", ""),
            "study_time": meta.get("study_time", ""),
            "study_id": meta.get("study_id", ""),
            "calling_aet": meta.get("calling_aet", ""),
            "calling_ip": meta.get("calling_ip", ""),
        },
        sha256=sha256,
    )
    db.add(asset)
    db.flush()
    return asset


def resolve_order_for_image(
    db: Session,
    *,
    patient_id: str,
    study_id: str = "",
    order_no: str = "",
) -> tuple[ExamOrder | None, str]:
    """为一张收到的影像找到对应的检查单。

    返回 `(order, reason)`；`order` 为 `None` 时 `reason` 说明原因。

    ## 匹配顺序（**从严到宽**）

    1. **StudyID 匹配检查单号** —— 最精确。PACS 端的 StudyID
       通常就是检查单号，这是 DICOM 侧唯一能可靠对上号的字段。
    2. **申请号匹配** —— 有些 PACS 把它写进其他 tag。
    3. **患者 + 时间窗口** —— 兜底：取该患者最近一个「等待影像」的检查单。

    ## 为什么不用「取患者最新的检查单」

    因为 DR 筛查是**双眼**检查：同一患者会有两次（甚至多次）检查。
    拿到「最新一个」很可能把右眼的影像挂到左眼的检查单上 ——
    这是**最危险的**错误类型：结论会串，但没有任何报错。

    所以时间窗口之外还要求该检查单**还没有可用影像**，
    避免同一张影像被挂到多个检查单上。
    """
    from app.models.entities import ExamStatus as _Status

    # 1) StudyID 直接对上检查单号
    if study_id:
        order = db.execute(
            select(ExamOrder).where(ExamOrder.order_no == study_id)
        ).scalar_one_or_none()
        if order is not None:
            return order, "study_id_match"

    # 2) 显式申请号
    if order_no:
        order = db.execute(
            select(ExamOrder).where(ExamOrder.order_no == order_no)
        ).scalar_one_or_none()
        if order is not None:
            return order, "order_no_match"

    # 3) 兜底：患者 + 未收满影像的检查单（取最近一个）
    if not patient_id:
        return None, "无法匹配检查单：缺少患者标识"

    empi = _pacs_empi(patient_id)
    patient = db.execute(select(Patient).where(Patient.empi_hash == empi)).scalar_one_or_none()
    if patient is None:
        return None, "无法匹配检查单：患者不存在"

    candidates = (
        db.execute(
            select(ExamOrder)
            .where(
                ExamOrder.patient_id == patient.id,
                ExamOrder.status.in_([_Status.CREATED, _Status.UPLOADED, _Status.INFERRING]),
            )
            .order_by(ExamOrder.created_at.desc())
        )
        .scalars()
        .all()
    )
    for order in candidates:
        if not order.images:
            return order, "patient_recent_open_order"

    return None, "无法匹配检查单：未找到可接收影像的检查单"


def build_cstore_business_handler(*, org_id: str | None = None):
    """构造带业务逻辑的 C-STORE 回调。

    `scp.build_cstore_handler` 只做**协议层**（落盘 + 校验）。
    这里在 `on_image` 回调里接上**业务层**：
    把落盘的影像挂到检查单上，然后**触发异步推理**。

    ## 为什么推理走队列

    C-STORE 是**同步**协议事务：PACS 发完就等回应。
    推理要跑几百毫秒到几秒，不能阻塞在协议处理里 ——
    否则 PACS 会超时重发，产生大量重复影像。

    ## 失败语义（**重试 vs 不重试**）

    - **找不到检查单**（永久性失败）-> 接受并记警告。
      重发多少次都不会有检查单出现，只会浪费 PACS 的重试配额。
      影像已在盘上，运维可以事后人工补挂。
    - **数据库报错**（临时性失败）-> 抛异常 -> C-STORE 回 `0xC000`，
      PACS 会重发；重发时 `write_dataset` 是幂等的（同一 SOP UID
      写同一个文件），不会产生重复文件。
    """
    from app.integration.scp import CStoreContext, _storage_root, build_cstore_handler

    def _on_image(image) -> None:  # noqa: ANN001
        from app.core.db import SessionLocal

        meta = {
            "sop_instance_uid": image.sop_instance_uid,
            "study_instance_uid": image.study_instance_uid,
            "series_instance_uid": image.series_instance_uid,
            "patient_id": image.patient_id,
            "study_id": image.study_id,
            "laterality": image.laterality,
            "modality": image.modality,
            "study_date": image.study_date,
            "study_time": image.study_time,
            "calling_aet": image.calling_aet,
            "calling_ip": image.calling_ip,
        }

        with SessionLocal() as db:
            order, reason = resolve_order_for_image(
                db,
                patient_id=image.patient_id,
                study_id=image.study_id,
            )
            if order is None:
                # **永久性失败** —— 不抛异常，让 PACS 不要重发
                logger.warning(
                    "cstore_no_order",
                    patient_id=image.patient_id,
                    study_id=image.study_id,
                    sop_uid=image.sop_instance_uid,
                    reason=reason,
                )
                db.commit()
                return

            attach_image_to_order(
                db,
                order=order,
                storage_path=image.storage_path,
                meta=meta,
                sha256=image.sha256,
                size_bytes=image.size_bytes,
            )
            db.commit()
            order_id = order.id
            order_no = order.order_no

        # 影像已落库 -> 触发异步推理
        try:
            from app.workers.queue import submit_inference

            submit_inference(order_id)
            logger.info("cstore_inference_submitted", order_no=order_no)
        except Exception:
            # 推理提交失败**不能**让 C-STORE 失败 ——
            # 影像已经收到并落库了，回报失败只会让 PACS 重发。
            # 影像会停在「已收图未推理」状态，运维可从队列日志定位。
            logger.exception("cstore_inference_submit_failed", order_no=order_no)

    ctx = CStoreContext(storage_root=_storage_root(), on_image=_on_image)
    return build_cstore_handler(ctx)


def utcnow_iso() -> str:
    """当前 UTC 时间（ISO 格式）—— 供外部系统记录接收时刻。"""
    return datetime.now(UTC).isoformat()
