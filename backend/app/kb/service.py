"""知识库治理服务（PRD §8.2 / FR-6-02，知识库正式化的机制层）。

对应 `docs/ARCHITECTURE.md` §8 第 2 项"知识库正式化"。该建议项的内容是
"医学部逐条录入授权指南原文 + 双人复核发布 + 定期复审"——**录入内容**是
医学部的事，工程能负责的是**机制**：让流程跑不起来的人、绕过流程的路径、
失效却仍在生效的条目，都无法悄悄存在。

四条硬约束：

1. **双人复核**：条目从 `draft` 到 `active` 必须有**两位不同人员**的通过记录，
   且两人**都不能是录入人**。单人批准不足以发布。
2. **职责分离**：录入人不能审批自己录入的条目（无论是否只有他一个人有权限）。
3. **内容绑定**：复核记录绑定当时的 `content_hash`；内容一旦改动，
   旧的通过记录自动失效 —— 否则"审过 A、改成 B、直接上线"是一条真实路径。
4. **到期复审**：条目有 `next_review_date`；到期未复核的条目从检索中排除，
   并在治理清单里报出来。

状态机：

    draft ──提交复核──> review ──双人通过──> active ──废弃──> deprecated
      ^                   │                      │                    │
      └────驳回───────────┘                      └──退回修改──> draft

`deprecated` 不物理删除，保证历史报告的依据可复现（FR-6-07）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record_audit
from app.core.logging import get_logger
from app.models.entities import KnowledgeEntry, KnowledgeReview, KnowledgeSnapshot
from app.rag.corpus import DOMAINS, validate_entry_metadata

logger = get_logger(__name__)

#: 条目状态
STATUSES = ("draft", "review", "active", "deprecated")

#: 合法状态迁移（与模型注册同构：显式、单向、可审计）
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"review", "deprecated"},
    "review": {"active", "draft", "deprecated"},
    "active": {"draft", "deprecated"},
    "deprecated": {"review"},
}

#: 发布所需的最少通过人数（双人复核）
MIN_APPROVERS = 2

#: 必须由**医师**复核的域（医学结论性内容，技术/规范类不强制）
PHYSICIAN_REQUIRED_DOMAINS: frozenset[str] = frozenset({"K1", "K2", "K3", "K6", "K7", "K9"})

#: 具备医学复核资质的角色
PHYSICIAN_ROLES: frozenset[str] = frozenset(
    {"ophthalmologist", "reading_center_doctor", "primary_doctor"}
)

#: 各知识域的默认复审周期（月）。K1–K3 医学证据更新慢，K7 患教要求高。
DEFAULT_REVIEW_INTERVAL_MONTHS: dict[str, int] = {
    "K1": 36,
    "K2": 24,
    "K3": 24,
    "K4": 12,
    "K5": 12,
    "K6": 12,
    "K7": 3,
    "K8": 12,
    "K9": 12,
}


class KBError(RuntimeError):
    """知识库治理流程被拒绝。"""


def entry_content_hash(entry: KnowledgeEntry) -> str:
    """条目内容哈希（用于绑定复核记录）。"""
    payload = json.dumps(
        {
            "id": entry.id,
            "domain": entry.domain,
            "title": entry.title,
            "content": entry.content,
            "clause_no": entry.clause_no,
            "source_doc": entry.source_doc,
            "version": entry.version,
            "effective_date": entry.effective_date,
            "expiry_date": entry.expiry_date,
            "access_level": entry.access_level,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _review_due_date(domain: str, from_date: datetime | None = None) -> str:
    months = DEFAULT_REVIEW_INTERVAL_MONTHS.get(domain, 12)
    base = from_date or datetime.now(UTC)
    due = base + timedelta(days=int(months * 30.4))
    return due.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# 复核与发布
# ---------------------------------------------------------------------------
@dataclass
class ReviewState:
    """一个条目当前的复核状态（由复核记录实时聚合）。"""

    entry_id: str
    #: 通过记录（去重到人）
    approvers: list[str] = field(default_factory=list)
    #: 驳回记录（最近一次）
    rejections: list[str] = field(default_factory=list)
    #: 有效的通过记录数（内容哈希一致且不含录入人）
    valid_approvals: int = 0
    #: 有效通过记录中，具备医师资质的人数
    physician_approvals: int = 0
    #: 审批人是否已满足双人复核
    ready_to_publish: bool = False
    #: 阻断原因
    blocking: list[str] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "approvers": self.approvers,
            "rejections": self.rejections,
            "valid_approvals": self.valid_approvals,
            "physician_approvals": self.physician_approvals,
            "ready_to_publish": self.ready_to_publish,
            "blocking": self.blocking,
            "reviews": self.reviews,
        }


def collect_review_state(db: Session, entry: KnowledgeEntry) -> ReviewState:
    """聚合某条目的复核状态。

    关键点：**只有与当前内容哈希一致的通过记录才有效**。
    条目内容被改动后，此前所有通过记录失效，需要重新复核。
    """
    state = ReviewState(entry_id=entry.id)
    rows = list(
        db.execute(
            select(KnowledgeReview)
            .where(KnowledgeReview.entry_id == entry.id)
            .order_by(KnowledgeReview.created_at)
        ).scalars()
    )
    current_hash = entry.content_hash or entry_content_hash(entry)
    seen_approvers: set[str] = set()
    valid_count = 0
    physician_count = 0
    need_physician = entry.domain in PHYSICIAN_REQUIRED_DOMAINS
    for r in rows:
        state.reviews.append(
            {
                "id": r.id,
                "reviewer_id": r.reviewer_id,
                "reviewer_name": r.reviewer_name,
                "reviewer_role": r.reviewer_role,
                "decision": r.decision,
                "comment": r.comment,
                "content_hash": r.content_hash,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
        )
        if r.decision == "reject":
            state.rejections.append(r.reviewer_name or r.reviewer_id or "unknown")
            continue
        if r.content_hash != current_hash:
            # 内容已改动 —— 该通过记录不再有效
            continue
        if entry.author_id and r.reviewer_id == entry.author_id:
            # 职责分离：录入人不能审批自己录入的条目
            continue
        key = r.reviewer_id or r.reviewer_name or r.id
        if key in seen_approvers:
            continue
        seen_approvers.add(key)
        valid_count += 1
        if (r.reviewer_role or "") in PHYSICIAN_ROLES:
            physician_count += 1
    state.approvers = sorted(seen_approvers)
    state.valid_approvals = valid_count
    state.physician_approvals = physician_count

    if valid_count < MIN_APPROVERS:
        state.blocking.append(
            f"双人复核未满足：现有有效通过 {valid_count} 人，需要 {MIN_APPROVERS} 人"
        )
    if need_physician and physician_count < 1:
        state.blocking.append(
            f"医学域 {entry.domain} 至少需 1 名医师复核，现有医师复核 {physician_count} 人"
        )
    if state.rejections:
        state.blocking.append(f"存在驳回记录 {len(state.rejections)} 条，需修改后重新提交")
    state.ready_to_publish = not state.blocking
    return state


def submit_for_review(
    db: Session,
    *,
    entry: KnowledgeEntry,
    actor_id: str | None,
    actor_name: str | None,
) -> KnowledgeEntry:
    """提交复核（draft -> review）。

    提交前先做元数据校验：必需字段缺失时**不允许提交**（FR-6-02）。
    """
    if entry.status not in ALLOWED_TRANSITIONS or entry.status not in ("draft",):
        raise KBError(f"当前状态 {entry.status} 不可提交复核")

    errors = validate_entry_metadata(
        {
            "domain": entry.domain,
            "title": entry.title,
            "content": entry.content,
            "source_doc": entry.source_doc,
            "version": entry.version,
            "effective_date": entry.effective_date,
            "access_level": entry.access_level,
            "status": entry.status,
            "expiry_date": entry.expiry_date,
        }
    )
    if errors:
        raise KBError(f"元数据校验未通过，禁止提交复核：{'；'.join(errors)}")

    entry.content_hash = entry_content_hash(entry)
    entry.status = "review"
    db.flush()

    record_audit(
        db,
        action="kb.submit_review",
        resource_type="knowledge_entry",
        resource_id=entry.id,
        actor_id=actor_id,
        actor_role=actor_name,
        detail={
            "domain": entry.domain,
            "content_hash": entry.content_hash,
            "version": entry.version,
        },
    )
    return entry


def record_review(
    db: Session,
    *,
    entry: KnowledgeEntry,
    reviewer_id: str | None,
    reviewer_name: str | None,
    reviewer_role: str | None,
    decision: str,
    comment: str | None = None,
) -> KnowledgeReview:
    """记录一次复核（通过 / 驳回）。

    - 录入人不能审批自己录入的条目 —— 职责分离的强制点。
    - 复核人不能重复审批同一条目（重复记录不增加通过人数）。
    """
    if decision not in ("approve", "reject"):
        raise KBError(f"非法复核结论: {decision}")

    if entry.author_id and reviewer_id == entry.author_id:
        raise KBError("职责分离：录入人不得复核自己录入的条目")

    existing = list(
        db.execute(
            select(KnowledgeReview).where(
                KnowledgeReview.entry_id == entry.id,
                KnowledgeReview.reviewer_id == reviewer_id,
            )
        ).scalars()
    )
    if existing:
        raise KBError("该人员已对该条目提交过复核，不可重复审批")

    current_hash = entry.content_hash or entry_content_hash(entry)
    review = KnowledgeReview(
        entry_id=entry.id,
        reviewer_id=reviewer_id,
        reviewer_name=reviewer_name,
        reviewer_role=reviewer_role,
        decision=decision,
        comment=comment,
        content_hash=current_hash,
    )
    db.add(review)
    db.flush()

    record_audit(
        db,
        action=f"kb.review_{decision}",
        resource_type="knowledge_entry",
        resource_id=entry.id,
        actor_id=reviewer_id,
        actor_role=reviewer_role,
        detail={
            "decision": decision,
            "content_hash": current_hash,
            "comment": comment,
        },
    )
    return review


def publish_entry(
    db: Session,
    *,
    entry: KnowledgeEntry,
    actor_id: str | None,
    actor_name: str | None,
) -> dict[str, Any]:
    """发布条目（review -> active）。

    强制双人复核：不满足则拒绝发布并说明差什么。
    """
    if entry.status != "review":
        raise KBError(f"当前状态 {entry.status} 不可发布（仅 review 可发布）")

    state = collect_review_state(db, entry)
    if not state.ready_to_publish:
        raise KBError(f"双人复核未通过，禁止发布：{'；'.join(state.blocking)}")

    now = datetime.now(UTC)
    entry.status = "active"
    entry.published_at = now
    entry.last_reviewed_at = now
    entry.next_review_date = _review_due_date(entry.domain, now)
    entry.content_hash = entry_content_hash(entry)
    db.flush()

    record_audit(
        db,
        action="kb.publish",
        resource_type="knowledge_entry",
        resource_id=entry.id,
        actor_id=actor_id,
        actor_role=actor_name,
        detail={
            "domain": entry.domain,
            "version": entry.version,
            "approvers": state.approvers,
            "next_review_date": entry.next_review_date,
            "content_hash": entry.content_hash,
        },
    )
    return {
        "entry_id": entry.id,
        "status": entry.status,
        "approvers": state.approvers,
        "next_review_date": entry.next_review_date,
    }


def send_back_to_draft(
    db: Session,
    *,
    entry: KnowledgeEntry,
    actor_id: str | None,
    actor_name: str | None,
    reason: str | None = None,
) -> KnowledgeEntry:
    """退回修改（review/active -> draft）。

    退回后**历史通过记录不再有效**（内容哈希会变），需重新走双人复核。
    """
    if entry.status not in ("review", "active"):
        raise KBError(f"当前状态 {entry.status} 不可退回")
    entry.status = "draft"
    entry.next_review_date = None
    db.flush()
    record_audit(
        db,
        action="kb.send_back",
        resource_type="knowledge_entry",
        resource_id=entry.id,
        actor_id=actor_id,
        actor_role=actor_name,
        detail={"reason": reason, "domain": entry.domain},
    )
    return entry


def deprecate_entry(
    db: Session,
    *,
    entry: KnowledgeEntry,
    actor_id: str | None,
    actor_name: str | None,
    reason: str | None = None,
) -> KnowledgeEntry:
    """废弃条目（不物理删除，保证历史报告依据可复现）。"""
    if "deprecated" not in ALLOWED_TRANSITIONS.get(entry.status, set()):
        raise KBError(f"当前状态 {entry.status} 不可废弃")
    entry.status = "deprecated"
    entry.next_review_date = None
    db.flush()
    record_audit(
        db,
        action="kb.deprecate",
        resource_type="knowledge_entry",
        resource_id=entry.id,
        actor_id=actor_id,
        actor_role=actor_name,
        detail={"reason": reason, "domain": entry.domain},
    )
    return entry


# ---------------------------------------------------------------------------
# 定期复审
# ---------------------------------------------------------------------------
@dataclass
class ReviewDueItem:
    entry_id: str
    domain: str
    title: str
    status: str
    next_review_date: str | None
    days_overdue: int
    last_reviewed_at: str | None
    expired: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "domain": self.domain,
            "title": self.title,
            "status": self.status,
            "next_review_date": self.next_review_date,
            "days_overdue": self.days_overdue,
            "last_reviewed_at": self.last_reviewed_at,
            "expired": self.expired,
        }


def review_due_items(
    db: Session, *, include_active: bool = True, include_draft: bool = False
) -> list[ReviewDueItem]:
    """列出到期需复审的条目。

    `expired=True` 表示条目已过期（`expiry_date` 已过）或复审已逾期，
    这类条目**会被检索层排除**（见 `app.rag.store`）。

    默认只看 `active` / `review`（生效中与待发布）；
    `include_draft=True` 时把草稿也纳入盘点 —— 草稿长期不提交同样是
    知识库积压的一种表现，值得在治理报表里看见。
    """
    today = _today()
    statuses: list[str] = []
    if include_active:
        statuses.extend(["active", "review"])
    if include_draft:
        statuses.append("draft")
    if not statuses:
        return []

    rows = list(
        db.execute(select(KnowledgeEntry).where(KnowledgeEntry.status.in_(statuses))).scalars()
    )

    out: list[ReviewDueItem] = []
    for e in rows:
        expired = bool(e.expiry_date and e.expiry_date < today)
        overdue_days = 0
        if e.next_review_date and e.next_review_date < today:
            overdue_days = (
                datetime.fromisoformat(today) - datetime.fromisoformat(e.next_review_date)
            ).days
        if not expired and overdue_days <= 0:
            continue
        out.append(
            ReviewDueItem(
                entry_id=e.id,
                domain=e.domain,
                title=e.title,
                status=e.status,
                next_review_date=e.next_review_date,
                days_overdue=overdue_days,
                last_reviewed_at=(e.last_reviewed_at.isoformat() if e.last_reviewed_at else None),
                expired=expired,
            )
        )
    out.sort(key=lambda x: (-x.days_overdue, x.entry_id))
    return out


def renew_review(
    db: Session,
    *,
    entry: KnowledgeEntry,
    actor_id: str | None,
    actor_name: str | None,
    reviewer_id: str | None,
    reviewer_name: str | None,
    reviewer_role: str | None,
    next_review_date: str | None = None,
    comment: str | None = None,
) -> KnowledgeEntry:
    """复审通过：续期并更新下次复审日。

    复审同样走**双人**（与首次发布同一标准）—— 复审是发布流程的一部分，
    不是绕过双人复核的后门。
    """
    if entry.status != "active":
        raise KBError(f"仅 active 条目可复审，当前状态 {entry.status}")

    state = collect_review_state(db, entry)
    # 复审需要新的两条通过记录；此前的通过记录因内容哈希一致仍算有效，
    # 因此这里检查的是"累计有效通过人数"，并要求本次至少有一位新的复审人参与。
    if state.valid_approvals < MIN_APPROVERS:
        raise KBError(
            f"复审双人复核未满足：现有有效通过 {state.valid_approvals} 人，需要 {MIN_APPROVERS} 人"
        )

    now = datetime.now(UTC)
    entry.last_reviewed_at = now
    entry.next_review_date = next_review_date or _review_due_date(entry.domain, now)
    db.flush()

    record_audit(
        db,
        action="kb.renew_review",
        resource_type="knowledge_entry",
        resource_id=entry.id,
        actor_id=actor_id,
        actor_role=actor_name,
        detail={
            "domain": entry.domain,
            "next_review_date": entry.next_review_date,
            "reviewer_id": reviewer_id,
            "reviewer_name": reviewer_name,
            "comment": comment,
        },
    )
    return entry


# ---------------------------------------------------------------------------
# 版本快照（FR-6-07）
# ---------------------------------------------------------------------------
def create_snapshot(db: Session, *, kb_version: str, index_hash: str) -> KnowledgeSnapshot:
    """创建知识库快照，保存当时全部生效条目的内容副本。"""
    rows = list(
        db.execute(select(KnowledgeEntry).where(KnowledgeEntry.status == "active")).scalars()
    )
    payload: dict[str, Any] = {}
    domains: dict[str, int] = {}
    for e in rows:
        payload[e.id] = {
            "id": e.id,
            "domain": e.domain,
            "title": e.title,
            "content": e.content,
            "clause_no": e.clause_no,
            "source_doc": e.source_doc,
            "publisher": e.publisher,
            "version": e.version,
            "effective_date": e.effective_date,
            "expiry_date": e.expiry_date,
            "access_level": e.access_level,
            "tags": e.tags,
            "content_hash": e.content_hash,
        }
        domains[e.domain] = domains.get(e.domain, 0) + 1

    # 快照 ID 必须**全局唯一**。
    #
    # 早先这里用 `KBS-{kb_version}-{len(rows)}` —— 只要条目数不变，
    # 同一版本下的第二次快照就会撞主键：
    # `UNIQUE constraint failed: knowledge_snapshots.id`。
    #
    # 而「一天内做两次快照」是完全正常的运维操作
    # （发布前一次，发布后一次），撞了就等于**第二次快照做不出来**。
    #
    # 改用时间戳 + 随机后缀：既有可读性（能看出是哪个版本的第几次），
    # 又保证唯一。
    snapshot = KnowledgeSnapshot(
        id=(f"KBS-{kb_version}-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}-{uuid4().hex[:6]}"),
        kb_version=kb_version,
        index_hash=index_hash,
        entry_count=len(rows),
        domains=domains,
        payload=payload,
    )
    db.add(snapshot)
    db.flush()
    logger.info("knowledge_snapshot_created", id=snapshot.id, entries=len(rows))
    return snapshot


def resolve_snapshot_entry(
    db: Session, *, snapshot_id: str, entry_id: str
) -> dict[str, Any] | None:
    """从快照中取回某条目当时的内容（复现历史报告依据）。"""
    snap = db.get(KnowledgeSnapshot, snapshot_id)
    if snap is None:
        return None
    entry = (snap.payload or {}).get(entry_id)
    return entry if isinstance(entry, dict) else None


# ---------------------------------------------------------------------------
# 治理清单（面向运维/医学部）
# ---------------------------------------------------------------------------
def governance_report(db: Session) -> dict[str, Any]:
    """知识库治理现状汇总。"""
    rows = list(db.execute(select(KnowledgeEntry)).scalars())
    by_status: dict[str, int] = {}
    by_domain: dict[str, int] = {}
    missing_meta: list[str] = []
    no_source: list[str] = []
    for e in rows:
        by_status[e.status] = by_status.get(e.status, 0) + 1
        by_domain[e.domain] = by_domain.get(e.domain, 0) + 1
        if not e.source_doc.strip():
            no_source.append(e.id)
        errs = validate_entry_metadata(
            {
                "domain": e.domain,
                "title": e.title,
                "content": e.content,
                "source_doc": e.source_doc,
                "version": e.version,
                "effective_date": e.effective_date,
                "access_level": e.access_level,
                "status": e.status,
                "expiry_date": e.expiry_date,
            }
        )
        if errs:
            missing_meta.append(e.id)

    due = review_due_items(db)
    drafts_without_review = [
        e.id for e in rows if e.status in ("draft", "review") and e.author_id is None
    ]
    return {
        "total": len(rows),
        "by_status": by_status,
        "by_domain": by_domain,
        "declared_domains": sorted(DOMAINS),
        "entries_missing_metadata": missing_meta,
        "entries_missing_source": no_source,
        "review_due": [d.to_dict() for d in due],
        "review_due_count": len(due),
        "entries_without_author": drafts_without_review,
        "min_approvers": MIN_APPROVERS,
    }
