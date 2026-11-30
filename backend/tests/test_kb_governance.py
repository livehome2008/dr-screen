"""知识库治理测试：双人复核、职责分离、到期复审、版本快照（FR-6-02 / FR-6-07）。

对应 `docs/ARCHITECTURE.md` §8 第 2 项"知识库正式化"的机制层。
测的是**流程约束**能不能被绕过 —— 这比测"能正常发布"更重要。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from app.kb.manifest import KBManifestError, load_manifest, validate_corpus
from app.kb.service import (
    KBError,
    collect_review_state,
    create_snapshot,
    deprecate_entry,
    entry_content_hash,
    governance_report,
    publish_entry,
    record_review,
    renew_review,
    resolve_snapshot_entry,
    review_due_items,
    send_back_to_draft,
    submit_for_review,
)
from app.models.entities import KnowledgeEntry


def _entry(db: Session, **overrides) -> KnowledgeEntry:
    """建一条草稿态条目。"""
    data = {
        "id": "KE-TEST-1",
        "domain": "K6",
        "title": "中度 NPDR 随访间隔（测试）",
        "content": "中度非增殖期 DR，建议 3 至 6 个月复查眼底照相。",
        "clause_no": "11.3",
        "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
        "publisher": "国家卫生健康委相关专家共识",
        "version": "2023",
        "effective_date": "2023-06-01",
        "access_level": "doctor",
        "status": "draft",
        "tags": ["grade_2", "followup_3_6m"],
        "author_id": "author-1",
        "author_name": "录入人甲",
    }
    data.update(overrides)
    entry = KnowledgeEntry(**data)
    entry.content_hash = entry_content_hash(entry)
    db.add(entry)
    db.flush()
    return entry


# ---------------------------------------------------------------- 双人复核
def test_publish_requires_two_approvers(db_session: Session):
    entry = _entry(db_session)
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")

    with pytest.raises(KBError) as exc:
        publish_entry(db_session, entry=entry, actor_id="keeper-1", actor_name="keeper")
    assert "双人复核" in str(exc.value)
    assert entry.status == "review"


def test_publish_succeeds_with_two_approvers(db_session: Session):
    entry = _entry(db_session)
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")

    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-1",
        reviewer_name="眼科医师甲",
        reviewer_role="ophthalmologist",
        decision="approve",
    )
    # 只有一人通过 -> 仍不能发布
    with pytest.raises(KBError):
        publish_entry(db_session, entry=entry, actor_id="keeper-1", actor_name="keeper")

    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-2",
        reviewer_name="眼科医师乙",
        reviewer_role="ophthalmologist",
        decision="approve",
    )
    outcome = publish_entry(db_session, entry=entry, actor_id="keeper-1", actor_name="keeper")
    assert entry.status == "active"
    assert outcome["approvers"]
    assert entry.next_review_date


def test_same_reviewer_cannot_approve_twice(db_session: Session):
    entry = _entry(db_session)
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")
    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-1",
        reviewer_name="眼科医师甲",
        reviewer_role="ophthalmologist",
        decision="approve",
    )
    with pytest.raises(KBError) as exc:
        record_review(
            db_session,
            entry=entry,
            reviewer_id="ophth-1",
            reviewer_name="眼科医师甲",
            reviewer_role="ophthalmologist",
            decision="approve",
        )
    assert "重复" in str(exc.value)


def test_medical_domain_requires_physician_approval(db_session: Session):
    """医学域至少要 1 名医师复核 —— 两个非医师凑够人数也不行。"""
    entry = _entry(db_session, id="KE-TEST-2")
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")
    record_review(
        db_session,
        entry=entry,
        reviewer_id="keeper-2",
        reviewer_name="知识管理员乙",
        reviewer_role="medical_keeper",
        decision="approve",
    )
    record_review(
        db_session,
        entry=entry,
        reviewer_id="keeper-3",
        reviewer_name="知识管理员丙",
        reviewer_role="medical_keeper",
        decision="approve",
    )
    state = collect_review_state(db_session, entry)
    assert state.valid_approvals == 2
    assert state.physician_approvals == 0
    assert state.ready_to_publish is False
    with pytest.raises(KBError) as exc:
        publish_entry(db_session, entry=entry, actor_id="keeper-1", actor_name="keeper")
    assert "医师复核" in str(exc.value)


# ---------------------------------------------------------------- 职责分离
def test_author_cannot_review_own_entry(db_session: Session):
    entry = _entry(db_session)
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")
    with pytest.raises(KBError) as exc:
        record_review(
            db_session,
            entry=entry,
            reviewer_id="author-1",
            reviewer_name="录入人甲",
            reviewer_role="medical_keeper",
            decision="approve",
        )
    assert "职责分离" in str(exc.value)


def test_author_approval_does_not_count(db_session: Session):
    """历史数据里若存在自审记录，也不应计入有效通过人数。"""
    entry = _entry(db_session, id="KE-TEST-3")
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")
    # 绕过服务层直接插一条自审记录（模拟历史脏数据）
    from app.models.entities import KnowledgeReview

    db_session.add(
        KnowledgeReview(
            entry_id=entry.id,
            reviewer_id="author-1",
            reviewer_name="录入人甲",
            reviewer_role="medical_keeper",
            decision="approve",
            content_hash=entry.content_hash,
        )
    )
    db_session.flush()
    state = collect_review_state(db_session, entry)
    assert state.valid_approvals == 0
    assert state.ready_to_publish is False


# ---------------------------------------------------------------- 内容绑定
def test_content_change_invalidates_approvals(db_session: Session):
    """审过 A、改成 B —— 旧的通过记录必须失效。"""
    entry = _entry(db_session, id="KE-TEST-4")
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")
    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-1",
        reviewer_name="眼科医师甲",
        reviewer_role="ophthalmologist",
        decision="approve",
    )
    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-2",
        reviewer_name="眼科医师乙",
        reviewer_role="ophthalmologist",
        decision="approve",
    )
    assert collect_review_state(db_session, entry).ready_to_publish is True

    # 内容被改动
    entry.content = "中度非增殖期 DR，建议 1 至 2 个月复查。"  # 间隔被悄悄改掉
    entry.content_hash = entry_content_hash(entry)
    db_session.flush()

    state = collect_review_state(db_session, entry)
    assert state.valid_approvals == 0
    assert state.ready_to_publish is False
    with pytest.raises(KBError):
        publish_entry(db_session, entry=entry, actor_id="keeper-1", actor_name="keeper")


# ---------------------------------------------------------------- 驳回
def test_rejection_blocks_publish(db_session: Session):
    entry = _entry(db_session, id="KE-TEST-5")
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")
    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-1",
        reviewer_name="眼科医师甲",
        reviewer_role="ophthalmologist",
        decision="approve",
    )
    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-2",
        reviewer_name="眼科医师乙",
        reviewer_role="ophthalmologist",
        decision="reject",
        comment="与现行指南表述不一致",
    )
    with pytest.raises(KBError) as exc:
        publish_entry(db_session, entry=entry, actor_id="keeper-1", actor_name="keeper")
    assert "驳回" in str(exc.value)


def test_send_back_resets_to_draft(db_session: Session):
    entry = _entry(db_session, id="KE-TEST-6")
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")
    send_back_to_draft(
        db_session, entry=entry, actor_id="keeper-1", actor_name="keeper", reason="需补充原文"
    )
    assert entry.status == "draft"


def test_submit_rejects_incomplete_metadata(db_session: Session):
    """元数据缺失不得进入复核 —— FR-6-02。"""
    entry = _entry(db_session, id="KE-TEST-7", effective_date=None)
    with pytest.raises(KBError) as exc:
        submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")
    assert "元数据" in str(exc.value)


# ---------------------------------------------------------------- 到期复审
def test_review_due_lists_overdue_entries(db_session: Session):
    past = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%d")
    _entry(db_session, id="KE-DUE-1", status="active", next_review_date=past)
    db_session.flush()
    items = review_due_items(db_session)
    assert any(i.entry_id == "KE-DUE-1" for i in items)


def test_expired_entry_is_review_due(db_session: Session):
    past = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%d")
    _entry(db_session, id="KE-DUE-2", status="active", expiry_date=past)
    db_session.flush()
    items = review_due_items(db_session)
    hit = [i for i in items if i.entry_id == "KE-DUE-2"]
    assert hit and hit[0].expired is True


def test_renew_review_extends_due_date(db_session: Session):
    entry = _entry(db_session, id="KE-DUE-3")
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")
    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-1",
        reviewer_name="眼科医师甲",
        reviewer_role="ophthalmologist",
        decision="approve",
    )
    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-2",
        reviewer_name="眼科医师乙",
        reviewer_role="ophthalmologist",
        decision="approve",
    )
    publish_entry(db_session, entry=entry, actor_id="keeper-1", actor_name="keeper")

    renew_review(
        db_session,
        entry=entry,
        actor_id="ophth-1",
        actor_name="keeper",
        reviewer_id="ophth-1",
        reviewer_name="眼科医师甲",
        reviewer_role="ophthalmologist",
    )
    assert entry.next_review_date
    assert entry.last_reviewed_at is not None


# ---------------------------------------------------------------- 检索层排除
def test_overdue_review_entry_excluded_from_search():
    """复审逾期的条目不得出现在检索结果里。"""
    from app.rag.store import KnowledgeIndex

    past = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    future = (datetime.now(UTC) + timedelta(days=365)).strftime("%Y-%m-%d")
    idx = KnowledgeIndex()
    idx.build(
        [
            {
                "id": "K6-OVERDUE",
                "domain": "K6",
                "title": "复审逾期条目",
                "content": "中度非增殖期 DR，建议 3 至 6 个月复查眼底照相。",
                "source_doc": "技术方案",
                "version": "2023",
                "effective_date": "2023-06-01",
                "access_level": "doctor",
                "status": "active",
                "tags": ["grade_2"],
                "next_review_date": past,
            },
            {
                "id": "K6-OK",
                "domain": "K6",
                "title": "复审正常条目",
                "content": "中度非增殖期 DR，建议 3 至 6 个月复查眼底照相。",
                "source_doc": "技术方案",
                "version": "2023",
                "effective_date": "2023-06-01",
                "access_level": "doctor",
                "status": "active",
                "tags": ["grade_2"],
                "next_review_date": future,
            },
        ]
    )
    hits = idx.search("中度非增殖期 复查 间隔", access_level="doctor", top_k=10)
    ids = {e.id for e, _ in hits}
    assert "K6-OVERDUE" not in ids
    assert "K6-OK" in ids

    # 报告依据的规则通道同样要排除
    rule_hits = idx.query_by_rule(domain="K6", tag="grade_2")
    assert "K6-OVERDUE" not in {e.id for e in rule_hits}


# ---------------------------------------------------------------- 快照
def test_snapshot_reproduces_historical_entry(db_session: Session):
    """条目后来被废弃后，历史快照仍能取回当时的内容（FR-6-07）。"""
    entry = _entry(db_session, id="KE-SNAP-1")
    submit_for_review(db_session, entry=entry, actor_id="author-1", actor_name="keeper")
    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-1",
        reviewer_name="眼科医师甲",
        reviewer_role="ophthalmologist",
        decision="approve",
    )
    record_review(
        db_session,
        entry=entry,
        reviewer_id="ophth-2",
        reviewer_name="眼科医师乙",
        reviewer_role="ophthalmologist",
        decision="approve",
    )
    publish_entry(db_session, entry=entry, actor_id="keeper-1", actor_name="keeper")

    snap = create_snapshot(db_session, kb_version="KB-TEST-1", index_hash="hash-abc")
    assert snap.entry_count == 1

    # 条目被废弃并改写
    deprecate_entry(
        db_session, entry=entry, actor_id="keeper-1", actor_name="keeper", reason="指南更新"
    )
    entry.content = "改写后的内容"
    db_session.flush()

    restored = resolve_snapshot_entry(db_session, snapshot_id=snap.id, entry_id="KE-SNAP-1")
    assert restored is not None
    assert "3 至 6 个月" in restored["content"]
    assert "改写后的内容" not in restored["content"]


# ---------------------------------------------------------------- 治理清单
def test_governance_report_flags_missing_source(db_session: Session):
    _entry(db_session, id="KE-GOV-1", source_doc="")
    db_session.flush()
    report = governance_report(db_session)
    assert "KE-GOV-1" in report["entries_missing_source"]


def test_manifest_validates_current_corpus():
    """仓库内语料必须与治理清单一致（来源已登记授权）。"""
    result = validate_corpus()
    assert result["corpus_present"] is True
    assert result["unregistered_source"] == []
    assert result["unauthorized_but_active"] == []
    assert result["missing_metadata"] == []
    assert result["ok"] is True


def test_manifest_rejects_invalid_json(tmp_path):

    p = tmp_path / "manifest.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(KBManifestError):
        load_manifest(p)


def test_manifest_absent_is_not_hard_failure(tmp_path):
    """清单缺失不阻断运行，但要明确标记未加载。"""

    mf = load_manifest(tmp_path / "nope.json")
    assert mf.loaded is False
    # 未登记的来源默认视为未授权
    assert mf.is_authorized("任意来源") is False
