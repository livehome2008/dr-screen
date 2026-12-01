"""随访提醒的发送与留痕。

## 为什么要把"发送"单独拆出来

`app.followup.reminder` 负责**判断谁该被提醒**，
本模块负责**真的把提醒发出去并留下痕迹**。

拆开的原因：发送渠道（短信 / 企业微信 / 站内信 / 打印任务单）
是**部署环境相关**的 —— 医院里可能用短信，测试环境里什么渠道都没有。
判定逻辑必须与渠道无关，否则换个渠道就得重写一遍判定。

## 现在的渠道

**站内通知 + 审计留痕**。短信网关是**部署配置**，不是代码 ——
`DR_SMS_WEBHOOK` 没配的时候，提醒仍然会写入审计日志与随访提醒记录，
只是不外发。这样"提醒有没有产生过"永远可以回答。

## 为什么留痕比发送更重要

在医疗场景里，"该联系这个患者了"这件事本身就是一个**医疗行为**。
如果只发短信不留痕，三个月后审计问"为什么这个患者没有按时复查"，
没人能回答。所以**留痕是硬要求**，外发是加分项。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


def _sms_webhook() -> str | None:
    """短信网关地址（未配置则不外发）。"""
    return getattr(settings, "sms_webhook", None)


def build_message(item: Any, order_no: str | None = None) -> str:
    """构造提醒文本。

    刻意**不含患者姓名** —— 提醒会经短信网关发到手机，
    锁屏预览会直接露出内容。用检查单号让医生回系统里查。
    """
    plan = item.plan
    when = plan.due_date.date().isoformat() if plan.due_date else "待定"
    ref = order_no or plan.order_id
    if item.overdue:
        return (
            f"[DR-Screen] 随访已逾期 {abs(item.days_until_due)} 天，检查单 {ref}，请尽快联系患者。"
        )
    return f"[DR-Screen] 随访将于 {when} 到期（还剩 {item.days_until_due} 天），检查单 {ref}。"


def send_sms(phone: str, text: str) -> bool:
    """外发短信。

    **没配网关时返回 False**（而不是抛异常）——
    「没配短信网关」是正常的部署状态，不是错误。
    """
    url = _sms_webhook()
    if not url:
        logger.info("follow_up_sms_skipped_no_webhook")
        return False
    try:
        import httpx

        httpx.post(url, json={"phone": phone, "text": text}, timeout=10)
        return True
    except Exception as exc:
        # 外发失败**不能**让整次扫描失败 —— 留痕已经做了。
        logger.warning("follow_up_sms_failed", error=str(exc))
        return False


def notify_overdue(db: Session, item: Any) -> bool:
    """发送一条随访提醒，并把动作写入审计。

    返回是否**外发**成功（走短信且发送成功）。
    注意留痕**无论外发成功与否**都会做。
    """
    from app.audit.service import record_audit

    plan = item.plan
    order_no = _order_no(db, plan.order_id)
    text = build_message(item, order_no)

    # 患者手机号 —— 患者表里存的是加密字段，需要解密。
    phone = _patient_phone(db, plan.patient_id)

    sent = False
    if phone:
        sent = send_sms(phone, text)

    record_audit(
        db,
        action="followup.reminder",
        resource_type="follow_up_plan",
        resource_id=plan.id,
        detail={
            "order_id": plan.order_id,
            "order_no": order_no,
            "patient_id": plan.patient_id,
            "action": plan.action,
            "days_until_due": item.days_until_due,
            "overdue": item.overdue,
            "sms_sent": sent,
            "message": text,
        },
    )
    db.flush()
    logger.info(
        "follow_up_reminder",
        plan_id=plan.id,
        overdue=item.overdue,
        sms_sent=sent,
    )
    return sent


def _order_no(db: Session, order_id: str) -> str | None:
    """取检查单号（提醒里要给医生一个能查的号）。"""
    from app.models.entities import ExamOrder

    order = db.get(ExamOrder, order_id)
    return order.order_no if order else None


def _patient_phone(db: Session, patient_id: str) -> str | None:
    """取患者手机号（患者表存的是加密字段）。"""
    from app.core.security import decrypt_field
    from app.models.entities import Patient

    patient = db.get(Patient, patient_id)
    if patient is None:
        return None
    raw = getattr(patient, "phone_enc", None)
    if not raw:
        return None
    return decrypt_field(raw)


def notify_payload(item: Any, order_no: str | None = None) -> dict[str, Any]:
    """结构化的提醒载荷（供端点与外部系统消费）。

    ## 为什么放在这里而不是端点里

    预警清单（`GET /followups/overdue`）与扫描结果（`POST /followups/scan`）
    需要**同一套字段结构**。曾经各写一份 ——
    端点内联一份、这里一份 —— 结果是两边字段会慢慢漂移：
    端点多了 `grade`/`status`，这里没有。

    现在统一由这里产出，端点只负责组装外层信封。

    ## 刻意不含患者姓名

    与 `build_message` 同一个理由：这份载荷会外发，
    锁屏预览会直接露出内容。
    """
    plan = item.plan
    return {
        "plan_id": plan.id,
        "order_id": plan.order_id,
        "order_no": order_no,
        "patient_id": plan.patient_id,
        "grade": plan.grade,
        "action": plan.action,
        "due_date": plan.due_date.isoformat() if plan.due_date else None,
        "days_until_due": item.days_until_due,
        "overdue": item.overdue,
        "status": plan.status,
        "message": build_message(item, order_no),
    }
