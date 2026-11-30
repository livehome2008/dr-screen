"""患者端报告查询与溯源（PRD §8 第 6 项）。

## 场景

医师签发报告后，给患者一张二维码。患者用手机扫码，
在 H5 页面上看到**通俗版**报告，并能验证报告**未被篡改**。

## 三条设计约束

### 1. 患者看到的不是医生看到的

患者端只返回 `patient_text`（通俗表述），
**不返回** `findings_text`（专业所见）、`evidence`（证据链）、
`rule_conflict`（规则冲突标记）、病灶坐标等。

理由：患者端信息一旦泄露专业判读细节，
可能导致患者自行解读分级、错误自我诊断。

### 2. 令牌是**限时**的，不是永久的

患者令牌由服务端签发，带过期时间。令牌里只放
「订单 ID + 签发时刻 + 过期时刻」的签名，**不含患者隐私**。

### 3. 溯源必须能独立验证

患者看到的是 `content_hash` 与 `signature_hash`。
验证接口重新计算内容哈希，与报告落库的值比对 ——
如果报告被改过（无论是数据库被改还是接口被篡改），
哈希对不上，验证失败。

**注意签名哈希的局限**：`signature_hash = SHA256(report_no|signer|timestamp|signature)`，
它证明「签名时的那份报告」与「现在这份」一致，
但**不证明报告内容的完整性** —— 内容完整性由 `content_hash` 负责。
两者必须**一起**验证，不能只看一个。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import get_logger
from app.models.entities import ExamOrder, ExamStatus, Report

logger = get_logger(__name__)

#: 患者令牌默认有效期（小时）
TOKEN_TTL_HOURS = 72


@dataclass
class PatientAccess:
    """患者端查询结果。"""

    order_id: str
    report_no: str
    patient_name_masked: str
    patient_text: str
    summary_line: str
    advice_text: str
    signed_at: str | None
    verified: bool
    content_hash: str | None
    signature_hash: str | None
    model_version: str | None
    follow_up_action: str | None = None
    follow_up_due: str | None = None

    def to_dict(self) -> dict:
        return {
            "order_id": self.order_id,
            "report_no": self.report_no,
            "patient_name": self.patient_name_masked,
            "patient_text": self.patient_text,
            "summary_line": self.summary_line,
            "advice_text": self.advice_text,
            "signed_at": self.signed_at,
            "verified": self.verified,
            "content_hash": self.content_hash,
            "signature_hash": self.signature_hash,
            "model_version": self.model_version,
            "follow_up_action": self.follow_up_action,
            "follow_up_due": self.follow_up_due,
        }


class PatientTokenError(Exception):
    """患者令牌无效或过期。"""


def _signing_key() -> bytes:
    return hashlib.sha256(settings.secret_key.encode()).digest()


def issue_token(order_id: str, *, ttl_hours: int = TOKEN_TTL_HOURS) -> str:
    """签发患者访问令牌。

    令牌结构（base64url 编码的 JSON + HMAC 签名）：

        payload = {"oid": order_id, "iat": ..., "exp": ..., "n": nonce}
        token   = b64url(payload) + "." + b64url(HMAC-SHA256(key, payload))

    ## 为什么用 HMAC 而不是 JWT

    两者安全性相当（JWT 只是把签名算法固定住了）。
    这里不用 JWT 的理由：
    - 依赖更少（不引第三方库）
    - 令牌**不含任何患者隐私**（只有订单 ID 和时间），
      所以即使令牌泄露，攻击者也拿不到个人信息，
      只能尝试猜测订单 ID —— 而订单 ID 是 UUID。
    - 需要撤销时可以查服务端状态，不依赖黑名单机制
      （本实现靠「报告必须已签发」来限定可访问范围）。
    """
    now = datetime.now(UTC)
    payload = {
        "oid": order_id,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=ttl_hours)).timestamp()),
        "n": secrets.token_hex(8),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    sig = hmac.new(_signing_key(), raw, hashlib.sha256).digest()
    return f"{_b64(raw)}.{_b64(sig)}"


def verify_token(token: str) -> str:
    """校验令牌，返回订单 ID。

    校验失败统一抛 `PatientTokenError` ——
    **不区分**「签名不对」和「已过期」，避免给攻击者反馈信息。
    """
    try:
        body, sig = token.split(".", 1)
        raw = _unb64(body)
        expected = hmac.new(_signing_key(), raw, hashlib.sha256).digest()
        if not hmac.compare_digest(_unb64(sig), expected):
            raise PatientTokenError("令牌签名无效")
        payload = json.loads(raw)
    except PatientTokenError:
        raise
    except Exception as exc:
        raise PatientTokenError("令牌格式无效") from exc

    if payload.get("exp", 0) < datetime.now(UTC).timestamp():
        raise PatientTokenError("令牌已过期")
    oid = payload.get("oid")
    if not oid:
        raise PatientTokenError("令牌缺少订单标识")
    return str(oid)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def patient_access(
    db: Session,
    order_id: str,
) -> PatientAccess | None:
    """取患者端视图。

    只有**已签发**（`SIGNED` / `FOLLOW_UP`）的报告才对患者可见 ——
    草稿阶段的报告可能还在复核中，给患者看到会引发误解。
    """
    order = db.get(ExamOrder, order_id)
    if order is None:
        return None
    if order.status not in (ExamStatus.SIGNED, ExamStatus.FOLLOW_UP):
        return None
    report = order.report
    if report is None or report.signed_at is None:
        return None

    follow_up = _follow_up(db, order_id)

    return PatientAccess(
        order_id=order.id,
        report_no=report.report_no,
        patient_name_masked=_mask_name(order),
        patient_text=report.patient_text or "",
        summary_line=report.summary_line or "",
        advice_text=report.advice_text or "",
        signed_at=report.signed_at.isoformat(),
        verified=verify_report_integrity(report),
        content_hash=report.content_hash,
        signature_hash=report.signature_hash,
        model_version=report.model_version,
        follow_up_action=follow_up[0],
        follow_up_due=follow_up[1],
    )


def _mask_name(order: ExamOrder) -> str:
    """患者姓名脱敏（只显示姓 + 掩码）。

    复用 `app.core.security.mask_name`（张*三 / 张**），
    与医师端展示口径保持一致 —— 患者端和医师端看到不同的
    脱敏形式会让患者怀疑报告不是自己的。
    """
    from app.core.security import decrypt_field, mask_name

    name = decrypt_field(order.patient.name_enc) or ""
    return mask_name(name) or "***"


def _follow_up(db: Session, order_id: str) -> tuple[str | None, str | None]:
    """取随访计划（动作 + 到期日）。

    随访建议是患者端最关心的信息之一 ——
    「多久复查」比「分级是几级」更重要。
    """
    try:
        from app.models.entities import FollowUpPlan

        plan = db.execute(
            select(FollowUpPlan).where(FollowUpPlan.order_id == order_id)
        ).scalar_one_or_none()
    except Exception:
        return None, None
    if plan is None:
        return None, None
    due = plan.due_date.isoformat() if plan.due_date else None
    return plan.action, due


def verify_report_integrity(report: Report) -> bool:
    """验证报告内容完整性。

    重新计算内容哈希，与落库值比对。

    ## 为什么签名哈希不能单独用

    `signature_hash = SHA256(report_no|signer|timestamp|signature)`
    —— 它只覆盖签名时的元信息，**不覆盖报告正文**。
    一份正文被改过的报告，`signature_hash` 依然原样。

    所以完整性验证必须靠 `content_hash`：
    它覆盖 summary + sections + citations。
    """
    if not report.content_hash:
        return False
    from app.report.service import content_hash

    expected = content_hash(
        {
            "summary": report.summary_line,
            "sections": report.sections,
            "citations": report.citations,
        }
    )
    return hmac.compare_digest(expected, report.content_hash)


def verification_detail(report: Report) -> dict:
    """详细的溯源信息（给医院/监管方用，比患者端更全）。"""
    from app.report.service import content_hash, report_snapshot

    recomputed = content_hash(
        {
            "summary": report.summary_line,
            "sections": report.sections,
            "citations": report.citations,
        }
    )
    content_ok = hmac.compare_digest(recomputed, report.content_hash or "")
    signed = report.signed_at is not None and bool(report.signature_hash)

    checks = [
        {
            "name": "内容哈希一致",
            "passed": content_ok,
            "detail": "报告正文与签发时一致" if content_ok else "报告正文已被修改",
        },
        {
            "name": "已电子签名",
            "passed": signed,
            "detail": f"签名时间 {report.signed_at.isoformat()}" if signed else "报告未签名",
        },
    ]
    return {
        "verified": content_ok and signed,
        "content_hash_ok": content_ok,
        "signed": signed,
        "checks": checks,
        "snapshot": report_snapshot(report),
        "notes": [
            "内容哈希覆盖报告正文（summary + sections + citations）",
            "签名哈希覆盖签名元信息（报告号|签名人|时间|签名值）",
            "两者需同时验证，缺一不可",
        ],
    }


def qr_payload(token: str, base_url: str = "") -> dict:
    """二维码内容（FR-5-05）。

    扫码后进入 H5 页面，token 走 URL query。
    """
    url = f"{base_url.rstrip('/')}/patient/report?token={token}"
    return {
        "url": url,
        "token": token,
        "note": "令牌含订单标识与有效期，不含患者隐私",
    }
