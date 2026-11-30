"""RAG 问答与知识库管理端点。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas import (
    AskIn,
    AskOut,
    CitationOut,
    KnowledgeEntryIn,
    KnowledgeEntryOut,
    KnowledgeReviewIn,
)
from app.audit.service import record_audit
from app.core.config import settings
from app.core.db import get_db
from app.core.logging import get_logger
from app.core.security import get_current_user, require_roles
from app.kb.manifest import KBManifestError, load_manifest
from app.kb.service import (
    KBError,
    collect_review_state,
    create_snapshot,
    governance_report,
    record_review,
    renew_review,
    resolve_snapshot_entry,
    review_due_items,
    send_back_to_draft,
    submit_for_review,
)
from app.kb.service import (
    deprecate_entry as deprecate_entry_service,
)
from app.kb.service import (
    entry_content_hash as kb_entry_content_hash,
)
from app.kb.service import (
    publish_entry as publish_entry_service,
)
from app.models.entities import KnowledgeEntry, User, UserRole
from app.rag.corpus import validate_entry_metadata
from app.rag.service import rag_service
from app.rag.store import knowledge_index

logger = get_logger(__name__)
router = APIRouter(tags=["rag"])


# ---------------- 问答 ----------------
@router.post("/ask", response_model=AskOut)
def ask(
    payload: AskIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> AskOut:
    """医生侧 / 患者侧问答（FR-6-04 / FR-6-05）。"""
    population = None
    if payload.order_id:
        from app.models.entities import ExamOrder

        order = db.get(ExamOrder, payload.order_id)
        if order and order.patient and order.patient.comorbidities:
            population = order.patient.comorbidities[0]

    result = rag_service.ask(
        question=payload.question,
        audience=payload.audience,
        population=population,
        order_id=payload.order_id,
    )
    record_audit(
        db,
        action="rag.ask",
        resource_type="rag_query",
        resource_id=payload.order_id,
        actor_id=user.id,
        actor_role=user.role.value,
        org_id=user.org_id,
        detail={
            "audience": payload.audience,
            "refused": result["refused"],
            "generator": result["generator"],
            "citations": len(result["citations"]),
        },
    )
    db.commit()
    return AskOut(
        answer=result["answer"],
        citations=[CitationOut(**c) for c in result["citations"]],
        confidence=result["confidence"],
        refused=result["refused"],
        refusal_reason=result["refusal_reason"],
        generator=result["generator"],
        kb_version=settings.kb_version,
        degraded=result["degraded"],
        trace_id=result["trace_id"],
    )


# ---------------- 知识库管理 ----------------
@router.get("/kb/entries", response_model=list[KnowledgeEntryOut])
def list_entries(
    domain: str | None = None,
    status: str | None = None,
    limit: int = 100,
    db: Session = Depends(get_db),
    user: User = Depends(
        require_roles(UserRole.MEDICAL_KEEPER, UserRole.ADMIN, UserRole.QC_MANAGER)
    ),
) -> list[KnowledgeEntry]:
    stmt = select(KnowledgeEntry)
    if domain:
        stmt = stmt.where(KnowledgeEntry.domain == domain)
    if status:
        stmt = stmt.where(KnowledgeEntry.status == status)
    return list(db.execute(stmt.limit(limit)).scalars())


@router.post("/kb/entries", response_model=KnowledgeEntryOut)
def create_entry(
    payload: KnowledgeEntryIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.MEDICAL_KEEPER, UserRole.ADMIN)),
) -> KnowledgeEntry:
    """新增知识条目（草稿态，需双人复核后发布）。

    录入人记入 `author_id` —— 用于职责分离：录入人不得审批自己录入的条目。
    """
    data = payload.model_dump()
    errors = validate_entry_metadata({**data, "effective_date": data.get("effective_date")})
    entry = KnowledgeEntry(
        id=data.get("id") or f"KE-{payload.domain}-{abs(hash(payload.title)) % 10**8}",
        domain=data["domain"],
        title=data["title"],
        content=data["content"],
        clause_no=data.get("clause_no"),
        section_path=data.get("section_path"),
        source_doc=data["source_doc"],
        publisher=data.get("publisher"),
        version=data["version"],
        effective_date=data.get("effective_date"),
        expiry_date=data.get("expiry_date"),
        evidence_level=data.get("evidence_level"),
        population=data.get("population") or [],
        access_level=data.get("access_level") or "staff",
        status="draft",
        tags=data.get("tags") or [],
        extra=data.get("extra") or {},
        author_id=user.id,
        author_name=user.full_name,
    )
    entry.content_hash = kb_entry_content_hash(entry)
    db.add(entry)
    record_audit(
        db,
        action="kb.create",
        resource_type="knowledge_entry",
        resource_id=entry.id,
        actor_id=user.id,
        actor_role=user.role.value,
        detail={"domain": entry.domain, "validation_errors": errors},
    )
    db.commit()
    db.refresh(entry)
    return entry


@router.post("/kb/entries/{entry_id}/submit")
def submit_entry(
    entry_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.MEDICAL_KEEPER, UserRole.ADMIN)),
) -> dict[str, Any]:
    """提交复核（draft -> review）。

    元数据校验不通过时拒绝提交（FR-6-02）。
    """
    entry = _get_entry(db, entry_id)
    try:
        submit_for_review(
            db,
            entry=entry,
            actor_id=user.id,
            actor_name=user.role.value,
        )
    except KBError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    return {"ok": True, "entry_id": entry.id, "status": entry.status}


@router.post("/kb/entries/{entry_id}/review")
def review_entry(
    entry_id: str,
    payload: KnowledgeReviewIn,
    db: Session = Depends(get_db),
    user: User = Depends(
        require_roles(
            UserRole.MEDICAL_KEEPER,
            UserRole.ADMIN,
            UserRole.OPHTHALMOLOGIST,
            UserRole.READING_CENTER_DOCTOR,
            UserRole.PRIMARY_DOCTOR,
        )
    ),
) -> dict[str, Any]:
    """提交复核意见（通过 / 驳回）。

    录入人不得复核自己录入的条目；同一人不得对同一条目重复审批。
    """
    entry = _get_entry(db, entry_id)
    try:
        record_review(
            db,
            entry=entry,
            reviewer_id=user.id,
            reviewer_name=user.full_name,
            reviewer_role=user.role.value,
            decision=payload.decision,
            comment=payload.comment,
        )
    except KBError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    state = collect_review_state(db, entry)
    db.commit()
    return {"ok": True, "entry_id": entry.id, **state.to_dict()}


@router.get("/kb/entries/{entry_id}/reviews")
def entry_reviews(
    entry_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(
        require_roles(
            UserRole.MEDICAL_KEEPER,
            UserRole.ADMIN,
            UserRole.OPHTHALMOLOGIST,
            UserRole.READING_CENTER_DOCTOR,
            UserRole.PRIMARY_DOCTOR,
            UserRole.AUDITOR,
        )
    ),
) -> dict[str, Any]:
    """条目的复核状态（谁批了、还差几个人）。"""
    entry = _get_entry(db, entry_id)
    state = collect_review_state(db, entry)
    return {
        "entry_id": entry.id,
        "status": entry.status,
        "author_id": entry.author_id,
        "author_name": entry.author_name,
        "content_hash": entry.content_hash,
        "last_reviewed_at": (
            entry.last_reviewed_at.isoformat() if entry.last_reviewed_at else None
        ),
        "next_review_date": entry.next_review_date,
        **state.to_dict(),
    }


@router.post("/kb/entries/{entry_id}/publish")
def publish_entry(
    entry_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.MEDICAL_KEEPER, UserRole.ADMIN)),
) -> dict[str, Any]:
    """发布条目（review -> active）。

    **强制双人复核**：有效通过记录不足两人、或缺少医师复核时一律拒绝，
    并返回差什么（FR-6-02）。
    """
    entry = _get_entry(db, entry_id)
    try:
        outcome = publish_entry_service(
            db,
            entry=entry,
            actor_id=user.id,
            actor_name=user.role.value,
        )
    except KBError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    rebuild_index(db)
    return {"ok": True, "kb_version": settings.kb_version, **outcome}


@router.post("/kb/entries/{entry_id}/send-back")
def send_back_entry(
    entry_id: str,
    payload: KnowledgeReviewIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.MEDICAL_KEEPER, UserRole.ADMIN)),
) -> dict[str, Any]:
    """退回修改（review/active -> draft）。"""
    entry = _get_entry(db, entry_id)
    try:
        send_back_to_draft(
            db,
            entry=entry,
            actor_id=user.id,
            actor_name=user.role.value,
            reason=payload.comment,
        )
    except KBError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    rebuild_index(db)
    return {"ok": True, "entry_id": entry.id, "status": entry.status}


@router.post("/kb/entries/{entry_id}/deprecate")
def deprecate_entry(
    entry_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.MEDICAL_KEEPER, UserRole.ADMIN)),
) -> dict[str, Any]:
    """废弃条目（不物理删除，保证历史报告依据可复现）。"""
    entry = _get_entry(db, entry_id)
    try:
        deprecate_entry_service(
            db,
            entry=entry,
            actor_id=user.id,
            actor_name=user.role.value,
            reason=None,
        )
    except KBError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    rebuild_index(db)
    return {"ok": True, "entry_id": entry.id, "status": entry.status}


@router.get("/kb/review-due")
def kb_review_due(
    db: Session = Depends(get_db),
    user: User = Depends(
        require_roles(
            UserRole.MEDICAL_KEEPER,
            UserRole.ADMIN,
            UserRole.OPHTHALMOLOGIST,
            UserRole.READING_CENTER_DOCTOR,
            UserRole.AUDITOR,
        )
    ),
) -> dict[str, Any]:
    """到期需复审的条目（复审逾期者已从检索中排除）。"""
    items = [d.to_dict() for d in review_due_items(db)]
    return {"count": len(items), "items": items}


@router.post("/kb/entries/{entry_id}/renew-review")
def renew_entry_review(
    entry_id: str,
    payload: KnowledgeReviewIn,
    db: Session = Depends(get_db),
    user: User = Depends(
        require_roles(
            UserRole.MEDICAL_KEEPER,
            UserRole.ADMIN,
            UserRole.OPHTHALMOLOGIST,
            UserRole.READING_CENTER_DOCTOR,
            UserRole.PRIMARY_DOCTOR,
        )
    ),
) -> dict[str, Any]:
    """复审通过并续期（同样要求双人复核）。"""
    entry = _get_entry(db, entry_id)
    try:
        record_review(
            db,
            entry=entry,
            reviewer_id=user.id,
            reviewer_name=user.full_name,
            reviewer_role=user.role.value,
            decision=payload.decision or "approve",
            comment=payload.comment,
        )
        renew_review(
            db,
            entry=entry,
            actor_id=user.id,
            actor_name=user.role.value,
            reviewer_id=user.id,
            reviewer_name=user.full_name,
            reviewer_role=user.role.value,
            next_review_date=payload.next_review_date,
            comment=payload.comment,
        )
    except KBError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    rebuild_index(db)
    return {
        "ok": True,
        "entry_id": entry.id,
        "next_review_date": entry.next_review_date,
        "last_reviewed_at": (
            entry.last_reviewed_at.isoformat() if entry.last_reviewed_at else None
        ),
    }


@router.get("/kb/governance")
def kb_governance(
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.MEDICAL_KEEPER, UserRole.ADMIN, UserRole.AUDITOR)),
) -> dict[str, Any]:
    """知识库治理现状汇总（供医学部与运维自查）。"""
    report = governance_report(db)
    try:
        manifest_info = load_manifest().to_dict()
    except KBManifestError as exc:
        manifest_info = {"error": str(exc)}
    return {"governance": report, "manifest": manifest_info}


@router.post("/kb/snapshots")
def kb_create_snapshot(
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.MEDICAL_KEEPER, UserRole.ADMIN)),
) -> dict[str, Any]:
    """创建知识库版本快照（FR-6-07），保存生效条目的内容副本。"""
    snap = create_snapshot(
        db, kb_version=settings.kb_version, index_hash=knowledge_index.index_hash
    )
    db.commit()
    return {
        "ok": True,
        "id": snap.id,
        "kb_version": snap.kb_version,
        "entry_count": snap.entry_count,
        "index_hash": snap.index_hash,
    }


@router.get("/kb/snapshots/{snapshot_id}/entries/{entry_id}")
def kb_snapshot_entry(
    snapshot_id: str,
    entry_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.MEDICAL_KEEPER, UserRole.ADMIN, UserRole.AUDITOR)),
) -> dict[str, Any]:
    """从快照取回条目当时的内容（复现历史报告依据）。"""
    entry = resolve_snapshot_entry(db, snapshot_id=snapshot_id, entry_id=entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="快照或条目不存在")
    return entry


def _get_entry(db: Session, entry_id: str) -> KnowledgeEntry:
    entry = db.get(KnowledgeEntry, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="条目不存在")
    return entry


def rebuild_index(db: Session) -> None:
    """重建内存索引（生产可替换为 Milvus/pgvector 同步任务）。

    **合并而非替换**：语料文件（`knowledge/entries.jsonl`）里的条目始终是索引基线，
    数据库里的条目按 id 覆盖同 id 的语料条目。直接用数据库条目整体替换索引
    会把语料条目全部挤掉 —— 只要有人发布一条条目，全库检索能力就会塌掉。
    """
    rows = list(db.execute(select(KnowledgeEntry)).scalars())
    payload = [
        {
            "id": e.id,
            "domain": e.domain,
            "title": e.title,
            "content": e.content,
            "clause_no": e.clause_no,
            "section_path": e.section_path,
            "source_doc": e.source_doc,
            "publisher": e.publisher,
            "version": e.version,
            "effective_date": e.effective_date,
            "expiry_date": e.expiry_date,
            "evidence_level": e.evidence_level,
            "population": e.population,
            "access_level": e.access_level,
            "status": e.status,
            "tags": e.tags,
            "extra": e.extra,
            "next_review_date": e.next_review_date,
        }
        for e in rows
    ]

    # 语料基线：仅保留数据库中不存在的 id
    merged: dict[str, dict[str, Any]] = {}
    for entry in knowledge_index.entries.values():
        merged[entry.id] = {
            "id": entry.id,
            "domain": entry.domain,
            "title": entry.title,
            "content": entry.content,
            "clause_no": entry.clause_no,
            "section_path": entry.section_path,
            "source_doc": entry.source_doc,
            "publisher": entry.publisher,
            "version": entry.version,
            "effective_date": entry.effective_date,
            "expiry_date": entry.expiry_date,
            "evidence_level": entry.evidence_level,
            "population": entry.population,
            "access_level": entry.access_level,
            "status": entry.status,
            "tags": entry.tags,
            "extra": entry.extra,
            "next_review_date": entry.next_review_date,
        }
    for row in payload:
        merged[row["id"]] = row

    knowledge_index.build(list(merged.values()))


@router.get("/kb/stats")
def kb_stats(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    return {
        "index": knowledge_index.stats(),
        "kb_version": settings.kb_version,
        "entry_count_db": db.execute(select(KnowledgeEntry)).scalars().all().__len__(),
    }


@router.get("/kb/vector-store")
def kb_vector_store_status(
    user: User = Depends(
        require_roles(UserRole.ADMIN, UserRole.ALGO_ENGINEER, UserRole.AUDITOR, UserRole.QC_MANAGER)
    ),
) -> dict[str, Any]:
    """向量存储状态（FR-6-10 评测台的基础设施视图）。

    **如实上报实际生效的后端**：配置写 pgvector 但连不上库时，
    `effective_backend` 是 memory 且 `degraded=true` ——
    不能让运维以为向量库在正常工作。
    """
    from app.rag.vectorstore import store_health

    health = store_health()
    return {
        "vector_store": health,
        "index": {
            "total": len(knowledge_index.entries),
            "index_hash": knowledge_index.index_hash,
        },
        "configured_backend": settings.vector_store,
        "effective_backend": health.get("effective_backend"),
        "degraded": health.get("degraded", False),
    }


@router.post("/kb/vector-store/sync")
def kb_vector_store_sync(
    prune: bool = Query(False, description="是否删除向量库中已不存在的条目"),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(UserRole.ADMIN, UserRole.ALGO_ENGINEER)),
) -> dict[str, Any]:
    """把当前知识索引同步到向量存储。

    同步是**幂等**的：内容未变的条目会跳过（按内容哈希判断）。
    """
    rebuild_index(db)
    result = knowledge_index.sync_to_vector_store(prune=prune)
    record_audit(
        db,
        action="kb.vector_store_sync",
        resource_type="knowledge_index",
        actor_id=user.id,
        actor_role=user.role.value,
        detail={"backend": result.get("backend"), "written": result.get("written")},
    )
    db.commit()
    return {"ok": True, **result}


@router.get("/kb/search")
def kb_search(
    q: str = Query(..., min_length=1),
    top_k: int = Query(8, ge=1, le=50),
    domain: str | None = None,
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """检索效果调试（FR-6-10 评测台的手动入口）。"""
    hits = knowledge_index.search(
        q, domains=[domain] if domain else None, access_level="doctor", top_k=top_k
    )
    return {
        "query": q,
        "hits": [
            {**e.to_citation(score), "snippet": knowledge_index.compress(e, q)} for e, score in hits
        ],
    }
