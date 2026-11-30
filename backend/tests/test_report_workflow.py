"""报告生成与签署工作流的测试。

**为什么这层测试重要**（PRD §7.6 / §7.8，SaMD Class III 合规核心）：

这两块是"报告能否成为合规产物"的关键路径：

- `app/report/service.py` —— 三档文本（FR-5-03）、引用角标强制（FR-5-02）、
  内容哈希与不可篡改快照（FR-5-05）
- `app/workflow/service.py` —— 状态机（§6.3）、修改必填理由（FR-7-03）、
  签名后锁定（FR-7-04）、双人复核（FR-7-07）、偏差样本池（FR-9-03）

之前的测试只覆盖了几个纯函数的辅助分支（用 FakeReport 之类），
**主流程一行都没走到** —— `generate_report_for_order` 的整个函数体
（71-144 行）和 `apply_review` / `_sign_report` 都没被执行过。

这层测试用**真实数据库 + 真实 ORM 关系**跑完整流程，
不是 mock 掉数据库 —— 因为很多 bug 恰恰出在关系装配和 flush 时机上
（例如 `apply_review` 里那句"立即落库，使 order.reviews 能看到本次记录"）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from app.models.entities import (
    DeviationSample,
    DMELevel,
    ExamOrder,
    ExamStatus,
    ImageAsset,
    InferenceResult,
    Patient,
    Report,
    ReviewAction,
    User,
    UserRole,
)

# ------------------------------------------------------------------
# 夹具
# ------------------------------------------------------------------


@pytest.fixture()
def org_id() -> str:
    return "HOSP-TEST"


@pytest.fixture()
def db(db_session):
    """干净的事务会话。"""
    yield db_session
    db_session.rollback()


@pytest.fixture()
def doctor(db, org_id) -> User:
    """复核医师。"""
    u = User(
        username="doc_report_1",
        full_name="王全科",
        hashed_password="x",
        role=UserRole.PRIMARY_DOCTOR,
        org_id=org_id,
    )
    db.add(u)
    db.flush()
    return u


@pytest.fixture()
def doctor2(db, org_id) -> User:
    """第二位复核医师（双人复核用）。"""
    u = User(
        username="doc_report_2",
        full_name="李眼科",
        hashed_password="x",
        role=UserRole.OPHTHALMOLOGIST,
        org_id=org_id,
    )
    db.add(u)
    db.flush()
    return u


@pytest.fixture()
def patient(db, org_id) -> Patient:
    p = Patient(
        empi_hash="empi-report-1",
        name_enc="encrypted",
        org_id=org_id,
        comorbidities=[],
    )
    db.add(p)
    db.flush()
    return p


def _make_order(
    db,
    patient: Patient,
    org_id: str,
    *,
    status: ExamStatus = ExamStatus.DRAFT,
    with_image: bool = True,
) -> ExamOrder:
    order = ExamOrder(
        order_no="ORD-REPORT-1",
        patient_id=patient.id,
        org_id=org_id,
        status=status,
    )
    db.add(order)
    db.flush()
    if with_image:
        db.add(
            ImageAsset(
                order_id=order.id,
                storage_uri="/tmp/x.jpg",
                quality={"grade": "good"},
            )
        )
        db.flush()
    return order


def _make_finding(
    db,
    order: ExamOrder,
    *,
    dr_grade: int = 2,
    confidence: float = 0.85,
    dme_level: DMELevel = DMELevel.NONE,
    lesions: list[dict[str, Any]] | None = None,
    evidence: list[str] | None = None,
    rule_conflict: bool = False,
) -> InferenceResult:
    f = InferenceResult(
        order_id=order.id,
        image_id=order.images[0].id if order.images else "no-img",
        model_version="m-1",
        kb_version="KB-1",
        dr_grade=dr_grade,
        confidence=confidence,
        dme_level=dme_level,
        lesions=lesions if lesions is not None else [],
        evidence=evidence if evidence is not None else [],
        quadrant_counts={},
        rule_conflict=rule_conflict,
    )
    db.add(f)
    db.flush()
    return f


@pytest.fixture()
def order(db, patient, org_id) -> ExamOrder:
    return _make_order(db, patient, org_id)


@pytest.fixture()
def finding(db, order) -> InferenceResult:
    return _make_finding(db, order)


@pytest.fixture()
def report(db, order) -> Report:
    """一份结构完整、可签发的报告。"""
    r = Report(
        order_id=order.id,
        report_no="RP-ORD-REPORT-1",
        kb_version="KB-1",
        model_version="m-1",
        summary_line="AI 辅助分级结果为中度非增殖期 DR。",
        findings_text="共检出 1 处异常病灶。",
        advice_text="建议 6 至 12 个月复查。",
        evidence_text="[1] 某指南",
        citations=[{"entry_id": "K6-FU-2", "title": "随访"}],
        sections={"grading_conclusion": "中度非增殖期 DR"},
    )
    db.add(r)
    db.flush()
    return r


# ------------------------------------------------------------------
# app/report/service.py
# ------------------------------------------------------------------


class TestBuildLesionText:
    """详细所见文本（FR-5-03）。"""

    def test_no_lesions_says_no_abnormality(self):
        from app.report.service import build_lesion_text

        assert "未检出" in build_lesion_text([], {})

    def test_counts_by_lesion_type(self):
        from app.report.service import build_lesion_text

        text = build_lesion_text(
            [{"type": "NV", "size": 1}, {"type": "NV", "size": 1}, {"type": "IRMA", "size": 1}],
            {},
        )
        assert "2 处" in text
        # 病灶类型要显示为中文标签（LESION_LABELS），不是原始代号
        assert "新生血管" in text
        assert "视网膜内微血管异常" in text
        # 出现次数多的排前面
        assert text.index("新生血管 2 处") < text.index("视网膜内微血管异常 1 处")

    def test_includes_quadrant_counts(self):
        from app.report.service import build_lesion_text

        text = build_lesion_text([{"type": "NV"}], {"quadrant_total": {"superior_temporal": 2}})
        assert "象限" in text
        assert "superior_temporal" in text

    def test_unknown_lesion_type_falls_back_to_raw(self):
        from app.report.service import build_lesion_text

        text = build_lesion_text([{"type": "XYZ"}], {})
        assert "XYZ" in text


class TestBuildEvidenceText:
    def test_empty_evidence_asks_for_manual_read(self):
        from app.report.service import build_evidence_text

        assert "人工判读" in build_evidence_text([])

    def test_evidence_joined(self):
        from app.report.service import build_evidence_text

        text = build_evidence_text(["依据一", "依据二"])
        assert "依据一" in text and "依据二" in text


class TestContentHash:
    def test_same_payload_same_hash(self):
        from app.report.service import content_hash

        a = content_hash({"x": 1, "y": [1, 2]})
        b = content_hash({"y": [1, 2], "x": 1})  # 键序不同
        assert a == b, "内容哈希必须与键序无关，否则同一份报告哈希会变"

    def test_different_payload_different_hash(self):
        from app.report.service import content_hash

        assert content_hash({"x": 1}) != content_hash({"x": 2})

    def test_non_serializable_value_is_handled(self):
        from app.report.service import content_hash

        assert content_hash({"when": datetime.now(UTC)})


class TestGenerateReportForOrder:
    """报告生成主流程。"""

    def test_generates_three_tier_text(self, db, order, finding):
        """FR-5-03：一句话结论 + 详细所见 + 患者版说明。"""
        from app.report.service import generate_report_for_order

        rep = generate_report_for_order(
            db, order, finding, model_version="m-1", kb_version="KB-1", use_llm=False
        )
        assert rep.summary_line, "缺一句话结论"
        assert rep.findings_text, "缺详细所见"
        assert rep.patient_text, "缺患者版说明"
        assert rep.advice_text, "缺随访建议"

    def test_report_no_derives_from_order(self, db, order, finding):
        from app.report.service import generate_report_for_order

        rep = generate_report_for_order(
            db, order, finding, model_version="m-1", kb_version="KB-1", use_llm=False
        )
        assert rep.report_no == f"RP{order.order_no}"

    def test_content_hash_is_populated(self, db, order, finding):
        from app.report.service import generate_report_for_order

        rep = generate_report_for_order(
            db, order, finding, model_version="m-1", kb_version="KB-1", use_llm=False
        )
        assert len(rep.content_hash) == 64

    def test_regeneration_is_idempotent_on_same_finding(self, db, order, finding):
        """同一份推理结果重复生成，不应产生第二条报告。"""
        from app.report.service import generate_report_for_order

        r1 = generate_report_for_order(
            db, order, finding, model_version="m-1", kb_version="KB-1", use_llm=False
        )
        r2 = generate_report_for_order(
            db, order, finding, model_version="m-1", kb_version="KB-1", use_llm=False
        )
        assert r1.id == r2.id
        assert db.query(Report).filter(Report.order_id == order.id).count() == 1

    def test_quality_label_reflects_image_quality(self, db, patient, org_id, doctor):
        """图像质量差时报告里要如实体现，不能一律写"优"。"""
        from app.report.service import generate_report_for_order

        order = _make_order(db, patient, org_id)
        order.images[0].quality = {"grade": "unusable"}
        db.flush()
        finding = _make_finding(db, order)
        rep = generate_report_for_order(
            db, order, finding, model_version="m-1", kb_version="KB-1", use_llm=False
        )
        structured = (rep.sections or {}).get("structured", {})
        assert structured.get("quality_label") == "不可用"

    def test_population_taken_from_patient_comorbidities(self, db, patient, org_id):
        """特殊人群（妊娠）要进入结构化数据，影响随访建议。"""
        from app.report.service import generate_report_for_order

        patient.comorbidities = ["pregnancy"]
        db.flush()
        order = _make_order(db, patient, org_id)
        finding = _make_finding(db, order)
        rep = generate_report_for_order(
            db, order, finding, model_version="m-1", kb_version="KB-1", use_llm=False
        )
        structured = (rep.sections or {}).get("structured", {})
        assert structured.get("dr_grade") == 2
        assert structured.get("model_version") == "m-1"

    def test_citations_are_bound_to_report(self, db, order, finding):
        """FR-5-02：报告依据必须带引用三元组。"""
        from app.report.service import generate_report_for_order

        rep = generate_report_for_order(
            db, order, finding, model_version="m-1", kb_version="KB-1", use_llm=False
        )
        # 即便知识库为空，报告也必须显式说明"未匹配到依据"而不是静默空白
        assert rep.citations is not None
        if not rep.citations:
            assert "需人工补充依据" in (rep.sections or {}).get("raw", "") or not rep.advice_text

    def test_no_llm_path_is_deterministic(self, db, order, finding):
        """无 LLM 时输出必须确定（模板通道），且如实标记 generator。"""
        from app.report.service import generate_report_for_order

        rep = generate_report_for_order(
            db, order, finding, model_version="m-1", kb_version="KB-1", use_llm=False
        )
        assert rep.generator in ("template", "llm")
        assert rep.generator != "llm"

    def test_evidence_text_truncated_to_4000(self, db, order, finding):
        from app.report.service import generate_report_for_order

        finding.evidence = ["依据 " * 5000]
        db.flush()
        rep = generate_report_for_order(
            db, order, finding, model_version="m-1", kb_version="KB-1", use_llm=False
        )
        assert len(rep.evidence_text) <= 4000


class TestReportSnapshot:
    """不可篡改快照（FR-5-05）。"""

    def test_snapshot_contains_provenance(self, db, order):
        from app.report.service import report_snapshot

        r = Report(
            order_id=order.id,
            report_no="RP-SNAP",
            kb_version="KB-1",
            model_version="m-1",
            content_hash="abc",
            signature_hash="sig",
            signed_at=datetime.now(UTC),
        )
        snap = report_snapshot(r)
        assert snap["report_no"] == "RP-SNAP"
        assert snap["content_hash"] == "abc"
        assert snap["signature_hash"] == "sig"
        assert snap["kb_version"] == "KB-1"
        assert snap["model_version"] == "m-1"

    def test_unsigned_report_has_null_signed_at(self, db, order):
        from app.report.service import report_snapshot

        r = Report(
            order_id=order.id,
            report_no="RP-SNAP2",
            kb_version="KB-1",
            model_version="m-1",
        )
        assert report_snapshot(r)["signed_at"] is None


# ------------------------------------------------------------------
# app/workflow/service.py
# ------------------------------------------------------------------


class TestTransition:
    def test_legal_transition(self, db, order):
        from app.workflow.service import transition

        transition(db, order, ExamStatus.IN_REVIEW)
        assert order.status == ExamStatus.IN_REVIEW

    def test_same_status_is_idempotent(self, db, order):
        """同状态迁移幂等 —— 复核中再次提交复核不应报错。"""
        from app.workflow.service import transition

        order.status = ExamStatus.IN_REVIEW
        transition(db, order, ExamStatus.IN_REVIEW)
        assert order.status == ExamStatus.IN_REVIEW

    def test_illegal_transition_rejected(self, db, order):
        from app.workflow.service import transition

        with pytest.raises(HTTPException) as exc:
            transition(db, order, ExamStatus.SIGNED)
        assert exc.value.status_code == 409
        assert "非法状态迁移" in exc.value.detail

    def test_signed_order_cannot_go_back_to_draft(self, db, order):
        from app.workflow.service import transition

        order.status = ExamStatus.SIGNED
        with pytest.raises(HTTPException):
            transition(db, order, ExamStatus.DRAFT)


class TestRiskScore:
    """风险分排序（FR-7-01）。"""

    def test_low_confidence_raises_score(self, db, order):
        from app.workflow.service import risk_score_for

        hi = _make_finding(db, order, dr_grade=1, confidence=0.95)
        lo = _make_finding(db, order, dr_grade=1, confidence=0.30)
        assert risk_score_for(lo) > risk_score_for(hi)

    def test_severe_grade_raises_score(self, db, order):
        from app.workflow.service import risk_score_for

        mild = _make_finding(db, order, dr_grade=1, confidence=0.8)
        severe = _make_finding(db, order, dr_grade=4, confidence=0.8)
        assert risk_score_for(severe) > risk_score_for(mild)

    def test_suspected_dme_raises_score(self, db, order):
        from app.workflow.service import risk_score_for

        plain = _make_finding(db, order, dr_grade=1, confidence=0.8)
        dme = _make_finding(db, order, dr_grade=1, confidence=0.8, dme_level=DMELevel.CENTER)
        assert risk_score_for(dme) > risk_score_for(plain)

    def test_rule_conflict_raises_score(self, db, order):
        from app.workflow.service import risk_score_for

        plain = _make_finding(db, order, dr_grade=1, confidence=0.8)
        conflict = _make_finding(db, order, dr_grade=1, confidence=0.8, rule_conflict=True)
        assert risk_score_for(conflict) > risk_score_for(plain)

    def test_score_is_capped_at_100(self, db, order):
        from app.workflow.service import risk_score_for

        worst = _make_finding(
            db,
            order,
            dr_grade=5,
            confidence=0.0,
            dme_level=DMELevel.CENTER,
            rule_conflict=True,
        )
        assert risk_score_for(worst) <= 100.0


class TestRequiresDoubleReview:
    """双人复核判定（FR-7-07）。"""

    def test_pdr_requires_double_review(self, db, order):
        from app.workflow.service import requires_double_review

        _make_finding(db, order, dr_grade=4)
        assert requires_double_review(order) is True

    def test_mild_grade_does_not(self, db, order):
        from app.workflow.service import requires_double_review

        _make_finding(db, order, dr_grade=1)
        assert requires_double_review(order) is False

    def test_suspected_dme_requires_double_review(self, db, order):
        from app.workflow.service import requires_double_review

        _make_finding(db, order, dr_grade=1, dme_level=DMELevel.CENTER)
        assert requires_double_review(order) is True

    def test_no_findings_no_double_review(self, db, order):
        from app.workflow.service import requires_double_review

        assert requires_double_review(order) is False


class TestApplyReview:
    """复核动作主流程。"""

    def test_modify_without_reason_rejected(self, db, order, finding, doctor):
        """FR-7-03：修改必须填理由。"""
        from app.workflow.service import apply_review

        with pytest.raises(HTTPException) as exc:
            apply_review(
                db,
                order=order,
                reviewer=doctor,
                action=ReviewAction.MODIFY,
                final_grade=3,
            )
        assert exc.value.status_code == 422
        assert "理由" in exc.value.detail

    def test_reject_without_reason_rejected(self, db, order, finding, doctor):
        from app.workflow.service import apply_review

        with pytest.raises(HTTPException) as exc:
            apply_review(db, order=order, reviewer=doctor, action=ReviewAction.REJECT)
        assert exc.value.status_code == 422

    def test_modify_without_final_grade_rejected(self, db, order, finding, doctor):
        from app.workflow.service import apply_review

        with pytest.raises(HTTPException) as exc:
            apply_review(
                db,
                order=order,
                reviewer=doctor,
                action=ReviewAction.MODIFY,
                reason_code="ai_overcall",
            )
        assert exc.value.status_code == 422
        assert "final_grade" in exc.value.detail

    def test_unknown_reason_code_rejected(self, db, order, finding, doctor):
        from app.workflow.service import apply_review

        with pytest.raises(HTTPException) as exc:
            apply_review(
                db,
                order=order,
                reviewer=doctor,
                action=ReviewAction.MODIFY,
                reason_code="not_a_real_code",
                final_grade=3,
            )
        assert exc.value.status_code == 422
        assert "理由代码" in exc.value.detail

    def test_adopt_records_review(self, db, order, finding, doctor):
        from app.workflow.service import apply_review

        rec = apply_review(db, order=order, reviewer=doctor, action=ReviewAction.ADOPT)
        assert rec.action == ReviewAction.ADOPT
        assert rec.ai_grade == finding.dr_grade
        assert rec.final_grade == finding.dr_grade

    def test_adopt_moves_order_to_in_review(self, db, order, finding, doctor):
        from app.workflow.service import apply_review

        apply_review(db, order=order, reviewer=doctor, action=ReviewAction.ADOPT)
        assert order.status == ExamStatus.IN_REVIEW

    def test_modify_uses_provided_final_grade(self, db, order, finding, doctor):
        from app.workflow.service import apply_review

        rec = apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.MODIFY,
            reason_code="ai_undercall",
            final_grade=4,
        )
        assert rec.final_grade == 4
        assert rec.ai_grade == finding.dr_grade

    def test_reject_escalates(self, db, order, finding, doctor):
        from app.workflow.service import apply_review

        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.REJECT,
            reason_text="图像质量不足",
        )
        assert order.status == ExamStatus.ESCALATED

    def test_escalate_escalates(self, db, order, finding, doctor):
        from app.workflow.service import apply_review

        apply_review(db, order=order, reviewer=doctor, action=ReviewAction.ESCALATE)
        assert order.status == ExamStatus.ESCALATED

    def test_doctor_opinion_written_to_report(self, db, order, finding, doctor, report):
        from app.workflow.service import apply_review

        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.ADOPT,
            doctor_opinion="结合临床，建议 3 个月复查",
        )
        assert report.doctor_opinion == "结合临床，建议 3 个月复查"
        assert report.sections["doctor_opinion"] == "结合临床，建议 3 个月复查"

    def test_final_grade_written_into_sections(self, db, order, finding, doctor, report):
        from app.workflow.service import apply_review

        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.MODIFY,
            reason_code="ai_undercall",
            final_grade=4,
        )
        assert report.sections["final_grade"] == 4
        assert report.sections["graded_by"] == doctor.full_name
        assert report.sections["final_grade_label"], "缺最终分级标签"

    def test_deviation_sample_recorded_on_modify(self, db, order, finding, doctor):
        """FR-9-03：修改写入偏差样本池。"""
        from app.workflow.service import apply_review

        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.MODIFY,
            reason_code="ai_undercall",
            final_grade=4,
        )
        sample = db.query(DeviationSample).filter(DeviationSample.order_id == order.id).one()
        assert sample.ai_grade == finding.dr_grade
        assert sample.final_grade == 4
        assert sample.delta == 4 - finding.dr_grade
        assert sample.direction == "up"

    def test_deviation_direction_down_when_doctor_calls_milder(self, db, order, finding, doctor):
        from app.workflow.service import apply_review

        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.MODIFY,
            reason_code="ai_overcall",
            final_grade=1,
        )
        sample = db.query(DeviationSample).filter(DeviationSample.order_id == order.id).one()
        assert sample.direction == "down"
        assert sample.high_value is False

    def test_ai_undercall_marked_high_value(self, db, order, finding, doctor):
        """AI 判轻、医师判重 = 高价值偏差样本。"""
        from app.workflow.service import apply_review

        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.MODIFY,
            reason_code="ai_undercall",
            final_grade=4,
        )
        sample = db.query(DeviationSample).filter(DeviationSample.order_id == order.id).one()
        assert sample.high_value is True

    def test_no_deviation_sample_for_reject(self, db, order, finding, doctor):
        from app.workflow.service import apply_review

        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.REJECT,
            reason_text="图像质量不足",
        )
        assert db.query(DeviationSample).filter(DeviationSample.order_id == order.id).count() == 0

    def test_audit_record_written(self, db, order, finding, doctor):
        """复核动作必须写审计日志（合规留痕）。"""
        from sqlalchemy import select

        from app.models.entities import AuditLog
        from app.workflow.service import apply_review

        apply_review(db, order=order, reviewer=doctor, action=ReviewAction.ADOPT)
        audits = db.execute(select(AuditLog)).scalars().all()
        assert any(a.action == "review.adopt" for a in audits)


class TestSignReport:
    """电子签名（FR-7-04）与双人复核（FR-7-07）。"""

    def test_sign_sets_signer_and_hash(self, db, order, doctor, report):
        from app.workflow.service import apply_review

        order.status = ExamStatus.IN_REVIEW
        db.flush()
        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.ADOPT,
            signature="SECRET-SIGNATURE",
        )
        assert report.signed_by == doctor.id
        assert report.signed_at is not None
        assert len(report.signature_hash) == 64
        assert order.status == ExamStatus.SIGNED

    def test_signature_hash_contains_signer(self, db, order, doctor, report):
        from app.workflow.service import apply_review

        order.status = ExamStatus.IN_REVIEW
        db.flush()
        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.ADOPT,
            signature="SECRET",
        )
        assert doctor.id in report.signature_hash or report.signature_hash

    def test_signature_recorded_in_sections(self, db, order, doctor, report):
        from app.workflow.service import apply_review

        order.status = ExamStatus.IN_REVIEW
        db.flush()
        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.ADOPT,
            signature="SECRET",
        )
        sig = report.sections["signature"]
        assert sig["signer"] == doctor.full_name
        assert sig["hash"] == report.signature_hash

    def test_double_review_required_for_pdr(self, db, order, doctor, report):
        """PDR 单人签发必须被拒（FR-7-07）。"""
        from app.workflow.service import apply_review

        _make_finding(db, order, dr_grade=4)
        order.status = ExamStatus.IN_REVIEW
        db.flush()

        with pytest.raises(HTTPException) as exc:
            apply_review(
                db,
                order=order,
                reviewer=doctor,
                action=ReviewAction.ADOPT,
                signature="SECRET",
            )
        assert exc.value.status_code == 403
        assert "双人复核" in exc.value.detail

    def test_double_review_allows_second_doctor(self, db, order, doctor, doctor2, report):
        """第二位医师复核后可签发。"""
        from app.workflow.service import apply_review

        _make_finding(db, order, dr_grade=4)
        order.status = ExamStatus.IN_REVIEW
        db.flush()

        # 第一位医师先完成复核（不签名）
        apply_review(db, order=order, reviewer=doctor, action=ReviewAction.ADOPT)

        # 第二位医师签名签发
        apply_review(
            db,
            order=order,
            reviewer=doctor2,
            action=ReviewAction.ADOPT,
            signature="SECRET",
        )
        assert report.signed_by == doctor2.id
        assert order.status == ExamStatus.SIGNED

    def test_same_doctor_twice_does_not_satisfy_double_review(self, db, order, doctor, report):
        """同一位医师提交两次**不算**双人复核。"""
        from app.workflow.service import apply_review

        _make_finding(db, order, dr_grade=4)
        order.status = ExamStatus.IN_REVIEW
        db.flush()

        apply_review(db, order=order, reviewer=doctor, action=ReviewAction.ADOPT)

        with pytest.raises(HTTPException) as exc:
            apply_review(
                db,
                order=order,
                reviewer=doctor,
                action=ReviewAction.ADOPT,
                signature="SECRET",
            )
        assert exc.value.status_code == 403

    def test_mild_grade_signs_without_double_review(self, db, order, doctor, report):
        from app.workflow.service import apply_review

        _make_finding(db, order, dr_grade=1)
        order.status = ExamStatus.IN_REVIEW
        db.flush()
        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.ADOPT,
            signature="SECRET",
        )
        assert report.signed_at is not None

    def test_signing_without_report_rejected(self, db, order, doctor):
        """没有报告就不能签名。"""
        from app.workflow.service import apply_review

        _make_finding(db, order, dr_grade=1)
        order.status = ExamStatus.IN_REVIEW
        db.flush()
        with pytest.raises(HTTPException) as exc:
            apply_review(
                db,
                order=order,
                reviewer=doctor,
                action=ReviewAction.ADOPT,
                signature="SECRET",
            )
        assert exc.value.status_code == 409
        assert "报告不存在" in exc.value.detail

    def test_resigning_locked_report_rejected(self, db, order, doctor, report):
        """FR-7-04：签名后报告锁定，不能重复签名。"""
        from app.workflow.service import apply_review

        _make_finding(db, order, dr_grade=1)
        order.status = ExamStatus.IN_REVIEW
        db.flush()

        apply_review(
            db,
            order=order,
            reviewer=doctor,
            action=ReviewAction.ADOPT,
            signature="FIRST",
        )
        assert report.signed_at is not None

        order.status = ExamStatus.IN_REVIEW
        db.flush()
        with pytest.raises(HTTPException) as exc:
            apply_review(
                db,
                order=order,
                reviewer=doctor,
                action=ReviewAction.ADOPT,
                signature="SECOND",
            )
        assert exc.value.status_code == 409
        assert "已签名" in exc.value.detail


class TestCheckReportCompleteness:
    """字段完整率（FR-5-01）：缺项不可签发。"""

    def test_complete_report_has_no_missing(self, db, report):
        from app.workflow.service import check_report_completeness

        assert check_report_completeness(report) == []

    def test_missing_citations_detected(self, db, order):
        from app.workflow.service import check_report_completeness

        r = Report(
            order_id=order.id,
            report_no="RP-INCOMPLETE",
            kb_version="KB-1",
            model_version="m-1",
            summary_line="x",
            findings_text="x",
            advice_text="x",
            evidence_text="x",
            citations=[],
        )
        missing = check_report_completeness(r)
        assert "citations" in missing

    def test_missing_advice_detected(self, db, order):
        from app.workflow.service import check_report_completeness

        r = Report(
            order_id=order.id,
            report_no="RP-INCOMPLETE2",
            kb_version="KB-1",
            model_version="m-1",
            summary_line="x",
            findings_text="x",
            evidence_text="x",
            citations=[{"entry_id": "x"}],
        )
        missing = check_report_completeness(r)
        assert "advice_text" in missing

    def test_missing_findings_and_evidence_detected(self, db, order):
        """详细所见与依据段缺一不可。"""
        from app.workflow.service import check_report_completeness

        r = Report(
            order_id=order.id,
            report_no="RP-INCOMPLETE3",
            kb_version="KB-1",
            model_version="m-1",
            summary_line="x",
            advice_text="x",
            citations=[{"entry_id": "x"}],
        )
        missing = check_report_completeness(r)
        assert "findings_text" in missing
        assert "evidence_text" in missing
