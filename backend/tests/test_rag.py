"""RAG 测试：安全拒答、混合检索、生成降级、数字白名单（PRD §8）。"""

from __future__ import annotations

import pytest

from app.rag.generator import (
    Citation,
    build_number_whitelist,
    enforce_number_whitelist,
    enforce_vocabulary,
    generate_report_text,
    post_check_support,
)
from app.rag.safety import Intent, classify_intent
from app.rag.store import KnowledgeIndex


@pytest.fixture(scope="module")
def index() -> KnowledgeIndex:
    idx = KnowledgeIndex()
    idx.build(
        [
            {
                "id": "K6-FU-2",
                "domain": "K6",
                "title": "中度 NPDR 随访间隔",
                "content": "中度非增殖期 DR，建议 3 至 6 个月复查眼底照相，同时应转诊至上级医疗机构眼科。",
                "clause_no": "11.3",
                "source_doc": "分级诊疗服务技术方案",
                "version": "2023",
                "effective_date": "2023-06-01",
                "access_level": "doctor",
                "status": "active",
                "tags": ["grade_2", "followup_3_6m", "referral"],
            },
            {
                "id": "K7-EDU-001",
                "domain": "K7",
                "title": "什么是糖尿病视网膜病变",
                "content": "糖尿病视网膜病变是长期高血糖造成的视网膜血管损伤。早期往往没有症状。",
                "source_doc": "患者教育手册",
                "version": "2026-Q1",
                "effective_date": "2026-01-01",
                "access_level": "patient",
                "status": "active",
                "tags": ["education"],
            },
            {
                "id": "K1-OLD",
                "domain": "K1",
                "title": "过期条目",
                "content": "这条内容已过期，应当在检索阶段被排除。",
                "source_doc": "旧版指南",
                "version": "2010",
                "effective_date": "2010-01-01",
                "expiry_date": "2011-01-01",
                "access_level": "doctor",
                "status": "active",
                "tags": [],
            },
        ]
    )
    return idx


# ---------- 安全（红线拒答） ----------
def test_patient_dosage_question_refused():
    d = classify_intent("抗VEGF每次打多少剂量？", audience="patient")
    assert d.refused is True
    assert d.intent == Intent.ASK_DOSAGE


def test_patient_diagnosis_question_refused():
    d = classify_intent("我是不是确诊了糖尿病视网膜病变？", audience="patient")
    assert d.refused is True


def test_patient_emergency_question_refused():
    d = classify_intent("我突然看不见了，眼球剧痛", audience="patient")
    assert d.refused is True
    assert d.intent == Intent.ASK_EMERGENCY


def test_patient_non_dr_disease_refused():
    d = classify_intent("我是不是青光眼？", audience="patient")
    assert d.refused is True
    assert d.intent == Intent.OUT_OF_DOMAIN


def test_patient_education_allowed():
    d = classify_intent("什么是糖尿病视网膜病变？", audience="patient")
    assert d.refused is False


def test_doctor_treatment_question_escalates():
    d = classify_intent("该用激光还是抗VEGF治疗？", audience="doctor")
    assert d.escalate is True
    assert d.intent == Intent.ASK_TREATMENT


# ---------- 检索 ----------
def test_expired_entries_excluded_before_ranking(index: KnowledgeIndex):
    hits = index.search("过期条目", access_level="doctor", top_k=10)
    assert all(e.id != "K1-OLD" for e, _ in hits)


def test_patient_namespace_isolation(index: KnowledgeIndex):
    hits = index.search("随访间隔 转诊", access_level="patient", top_k=10)
    assert all(e.access_level == "patient" for e, _ in hits)


def test_doctor_can_see_staff_and_doctor(index: KnowledgeIndex):
    hits = index.search("随访间隔", access_level="doctor", top_k=10)
    assert all(e.access_level in {"doctor", "staff"} for e, _ in hits)


def test_search_finds_followup_entry(index: KnowledgeIndex):
    hits = index.search("中度非增殖期 3 至 6 个月 复查", access_level="doctor", top_k=5)
    assert hits
    assert hits[0][0].id == "K6-FU-2"


def test_context_compression_keeps_clause_no(index: KnowledgeIndex):
    entry = index.entries["K6-FU-2"]
    compressed = index.compress(entry, "复查间隔")
    assert compressed.startswith("§11.3")


# ---------- 生成层护栏 ----------
def test_banned_terms_replaced():
    text, warnings = enforce_vocabulary("已确诊糖尿病视网膜病变，必须手术。")
    assert "确诊" not in text
    assert "必须手术" not in text
    assert len(warnings) >= 2


def test_number_whitelist_blocks_foreign_numbers():
    allowed = {"3", "6"}
    text, warnings = enforce_number_whitelist("建议 3 至 6 个月复查，必要时 12 个月。", allowed)
    assert "12" not in text
    assert warnings


def test_number_whitelist_from_structured_and_citations():
    wl = build_number_whitelist({"dr_grade": 2, "confidence": 0.85}, ["建议 3 至 6 个月"])
    assert "2" in wl
    assert "3" in wl
    assert "6" in wl


def test_post_check_rejects_unsupported_sentence():
    citations = [
        Citation(
            entry_id="K6-FU-2",
            title="中度随访",
            clause_no="11.3",
            source_doc="技术方案",
            version="2023",
            effective_date="2023-06-01",
            publisher=None,
            domain="K6",
            snippet="建议 3 至 6 个月复查眼底照相",
        )
    ]
    ok, issues = post_check_support("建议 3 至 6 个月复查。完全无关的另一句话在这里。", citations)
    assert ok is False
    assert issues


def test_template_generator_always_works():
    """降级链：即使 LLM 不可用也必须能出报告。"""
    citations = [
        Citation(
            entry_id="K6-FU-2",
            title="中度 NPDR 随访间隔",
            clause_no="11.3",
            source_doc="分级诊疗服务技术方案",
            version="2023",
            effective_date="2023-06-01",
            publisher=None,
            domain="K6",
            snippet="建议 3 至 6 个月复查眼底照相",
        )
    ]
    out = generate_report_text(
        structured={
            "dr_grade": 2,
            "grade_label": "中度非增殖期 DR",
            "dme_label": "未见糖尿病黄斑水肿提示",
            "quality_label": "优",
            "lesion_text": "检出散在出血 12 处。",
            "evidence_text": "总病灶 12 处",
            "model_version": "v0.1",
            "kb_version": "KB-1",
            "advice": "建议 3 至 6 个月复查",
        },
        citations=citations,
        llm_client=None,
        use_llm=True,
    )
    assert out.text
    assert out.generator == "template"
    assert len(out.citations) == 1
