"""审计日志：哈希链（WORM）写入与查询。

FR-10-02：日志不可篡改（WORM 或哈希链），留存 >= 3 年。
实现：entry_hash = sha256(prev_hash + 规范化载荷)，任何历史条目被改动都会破坏链。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.models.entities import AuditLog

GENESIS = "0" * 64


def _canonical(detail: dict[str, Any]) -> str:
    return json.dumps(detail, sort_keys=True, ensure_ascii=False, default=str)


def _ts(value: datetime) -> str:
    """统一时间戳格式。

    SQLite 的 DateTime(timezone=True) 会丢失时区信息，读回来是 naive datetime；
    PostgreSQL 则保留 tz。两种后端必须产生**同一字符串**，否则哈希链校验必然失败。
    这里统一按 UTC 规范化。
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def record_audit(
    db: Session,
    *,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    actor_id: str | None = None,
    actor_role: str | None = None,
    org_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> AuditLog:
    detail = detail or {}
    last = db.execute(select(AuditLog).order_by(desc(AuditLog.id)).limit(1)).scalar_one_or_none()
    prev_hash = last.entry_hash if last else GENESIS
    created_at = datetime.now(UTC)
    ts = _ts(created_at)
    payload = (
        f"{prev_hash}|{action}|{resource_type}|{resource_id}|{actor_id}|{ts}|{_canonical(detail)}"
    )
    entry_hash = hashlib.sha256(payload.encode()).hexdigest()

    row = AuditLog(
        actor_id=actor_id,
        actor_role=actor_role,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        org_id=org_id,
        detail=detail,
        prev_hash=prev_hash,
        entry_hash=entry_hash,
        created_at=created_at,
    )
    db.add(row)
    return row


def verify_chain(db: Session, limit: int = 1000) -> dict[str, Any]:
    """校验哈希链完整性，返回首个断点位置。"""
    rows = db.execute(select(AuditLog).order_by(AuditLog.id).limit(limit)).scalars().all()
    prev = GENESIS
    for i, row in enumerate(rows):
        if row.prev_hash != prev:
            return {"ok": False, "broken_at": row.id, "checked": i}
        payload = (
            f"{row.prev_hash}|{row.action}|{row.resource_type}|{row.resource_id}|"
            f"{row.actor_id}|{_ts(row.created_at)}|{_canonical(row.detail or {})}"
        )
        expected = hashlib.sha256(payload.encode()).hexdigest()
        if expected != row.entry_hash:
            return {"ok": False, "broken_at": row.id, "checked": i, "reason": "entry_hash_mismatch"}
        prev = row.entry_hash
    return {"ok": True, "checked": len(rows), "head": prev}
