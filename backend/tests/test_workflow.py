"""工作流、审计、随访、3D 映射测试。"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.audit.service import record_audit, verify_chain
from app.followup.service import find_follow_up_rule, parse_interval
from app.models.entities import ExamStatus
from app.rag.store import knowledge_index
from app.three.mapping import (
    demo_scene,
    generate_demo_lesions,
    map_lesions_to_sphere,
    project_to_sphere,
)
from app.workflow.service import (
    ALLOWED_TRANSITIONS,
    REASON_CODES,
    check_report_completeness,
    transition,
)


def test_state_machine_allowed_transitions():
    assert ExamStatus.CREATED in ALLOWED_TRANSITIONS
    assert ExamStatus.SIGNED not in ALLOWED_TRANSITIONS.get(ExamStatus.DRAFT, set())
    assert ExamStatus.ESCALATED in ALLOWED_TRANSITIONS[ExamStatus.IN_REVIEW]


def test_illegal_transition_raises():
    class FakeOrder:
        status = ExamStatus.CREATED
        updated_at = None

    with pytest.raises(HTTPException) as exc:
        transition(None, FakeOrder(), ExamStatus.SIGNED)  # type: ignore[arg-type]
    assert exc.value.status_code == 409


def test_reason_codes_cover_common_deviation_types():
    assert "ai_undercall" in REASON_CODES
    assert "ai_overcall" in REASON_CODES
    assert "lesion_missed" in REASON_CODES


def test_report_completeness_detects_missing():
    class FakeReport:
        summary_line = ""
        findings_text = "x"
        advice_text = "x"
        citations: list = []
        evidence_text = "x"

    missing = check_report_completeness(FakeReport())  # type: ignore[arg-type]
    assert "summary_line" in missing
    assert "citations" in missing


# ---------- 随访间隔来自知识库 ----------
def test_parse_interval_variants():
    assert parse_interval("建议 3 至 6 个月复查") == (3, 6)
    assert parse_interval("建议 12 个月复查") == (12, 12)
    assert parse_interval("应立即转诊") == (0, 0)
    assert parse_interval("无时间信息") is None


def test_follow_up_rule_from_knowledge_base():
    knowledge_index.build(
        [
            {
                "id": "K6-FU-2",
                "domain": "K6",
                "title": "中度随访",
                "content": "建议 3 至 6 个月复查眼底照相",
                "source_doc": "方案",
                "version": "2023",
                "effective_date": "2023-06-01",
                "access_level": "doctor",
                "status": "active",
                "tags": ["grade_2", "followup_3_6m"],
            }
        ]
    )
    rule = find_follow_up_rule(2, "no_suspicion")
    assert rule["source"] == "knowledge_base"
    assert rule["interval"] == (3, 6)
    assert rule["entry_id"] == "K6-FU-2"


# ---------- 审计哈希链 ----------
def test_audit_chain_detects_tampering():
    from app.core.db import SessionLocal

    with SessionLocal() as db:
        db.query(__import__("app.models.entities", fromlist=["AuditLog"]).AuditLog).delete()
        db.commit()
        record_audit(db, action="test.a", resource_type="t", resource_id="1", detail={"x": 1})
        db.commit()
        record_audit(db, action="test.b", resource_type="t", resource_id="2", detail={"x": 2})
        db.commit()
        assert verify_chain(db)["ok"] is True

        from app.models.entities import AuditLog

        row = db.query(AuditLog).order_by(AuditLog.id).first()
        row.detail = {"x": 999}
        db.commit()
        assert verify_chain(db)["ok"] is False


# ---------- 3D 映射 ----------
def test_sphere_projection_is_on_sphere():
    p = project_to_sphere(0.5, 0.5)
    r = (p.x**2 + p.y**2 + p.z**2) ** 0.5
    assert abs(r - 1.0) < 1e-6


def test_sphere_projection_center_is_front():
    p = project_to_sphere(0.5, 0.5)
    assert abs(p.z + 1.0) < 1e-6


def test_lesion_mapping_preserves_count():
    lesions = generate_demo_lesions(3)
    result = map_lesions_to_sphere(
        lesions, image_size=(1000, 1000), disk_center=(250, 500), macula_center=(500, 500)
    )
    assert len(result.points) == len(lesions)
    assert result.compliance_note
    assert "不用于诊断" in result.compliance_note


def test_demo_scene_has_watermark():
    scene = demo_scene(4)
    assert scene["is_demo"] is True
    assert "示意" in scene["watermark"]
    assert scene["lesions"]
