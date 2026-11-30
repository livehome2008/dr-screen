"""4:2:1 规则引擎与分级融合测试（PRD FR-4-01/02/03）。"""

from __future__ import annotations

from app.grading.decision import assess_dme, decide
from app.grading.rules import evaluate_421
from app.models.entities import DMELevel, DRGrade


def _lesions(he_per_quad: dict[str, int], extra: list[dict] | None = None) -> list[dict]:
    out: list[dict] = []
    for q, n in he_per_quad.items():
        for _i in range(n):
            out.append({"type": "HE", "quadrant": q, "x": 100.0, "y": 100.0, "w": 5, "h": 5})
    out.extend(extra or [])
    return out


def test_no_lesions_means_no_dr():
    ev = evaluate_421([])
    assert ev.rule_grade == int(DRGrade.NO_DR)
    assert not ev.triggered


def test_421_rule_a_four_quadrants_over_20_he():
    lesions = _lesions({"IT": 21, "ST": 25, "IN": 30, "SN": 22})
    ev = evaluate_421(lesions)
    assert ev.rule_grade == int(DRGrade.SEVERE_NPDR)
    assert ev.he_quadrants_over_threshold == 4
    assert any("4:2:1-A" in t for t in ev.triggered)


def test_421_rule_c_irma_one_quadrant():
    lesions = _lesions({}, [{"type": "IRMA", "quadrant": "IN", "x": 10, "y": 10, "w": 8, "h": 8}])
    ev = evaluate_421(lesions)
    assert ev.rule_grade == int(DRGrade.SEVERE_NPDR)
    assert any("4:2:1-C" in t for t in ev.triggered)


def test_nv_implies_pdr():
    lesions = [{"type": "NV", "quadrant": "IT", "x": 1, "y": 1, "w": 4, "h": 4}]
    ev = evaluate_421(lesions)
    assert ev.rule_grade == int(DRGrade.PDR)


def test_model_rule_conflict_detected():
    lesions = _lesions({"IT": 25, "ST": 25, "IN": 25, "SN": 25})
    ev = evaluate_421(lesions, model_grade=int(DRGrade.NO_DR))
    assert ev.conflict_with_model is True
    assert ev.conflict_note


def test_fusion_takes_more_severe_side():
    """筛查场景：宁可判重，不可漏诊。"""
    lesions = _lesions({"IT": 25, "ST": 25, "IN": 25, "SN": 25})
    decision = decide(
        model_probs=[0.9, 0.05, 0.03, 0.01, 0.01],
        lesions=lesions,
        macula_center=(500.0, 500.0),
        disk_diameter=100.0,
    )
    assert decision.dr_grade == int(DRGrade.SEVERE_NPDR)
    assert decision.rule_conflict is True
    assert decision.needs_manual_review is True


def test_referral_threshold_is_moderate_npdr():
    """中度 NPDR 及以上需转诊（FR-4-02）。"""
    decision = decide(
        model_probs=[0.05, 0.1, 0.7, 0.1, 0.05],
        lesions=[{"type": "HE", "quadrant": "IT", "x": 1, "y": 1, "w": 4, "h": 4}],
        macula_center=(500.0, 500.0),
        disk_diameter=100.0,
    )
    assert decision.dr_grade == int(DRGrade.MODERATE_NPDR)
    assert decision.referral_required is True


def test_mild_npdr_does_not_require_referral():
    """轻度 NPDR 不触发转诊。"""
    decision = decide(
        model_probs=[0.1, 0.8, 0.06, 0.03, 0.01],
        lesions=[{"type": "MA", "quadrant": "IT", "x": 1, "y": 1, "w": 4, "h": 4}],
        macula_center=(500.0, 500.0),
        disk_diameter=100.0,
    )
    assert decision.dr_grade == int(DRGrade.MILD_NPDR)
    assert decision.referral_required is False


def test_dme_triggers_referral_regardless_of_grade():
    """疑似 DME 即使分级轻也需转诊。"""
    decision = decide(
        model_probs=[0.1, 0.75, 0.1, 0.03, 0.02],
        lesions=[{"type": "EX", "quadrant": "ST", "x": 495, "y": 495, "w": 10, "h": 10}],
        macula_center=(500.0, 500.0),
        disk_diameter=100.0,
    )
    assert decision.dme_level != DMELevel.NONE.value
    assert decision.referral_required is True


def test_dme_center_involved_when_exudate_at_macula():
    lesions = [{"type": "EX", "quadrant": "IT", "x": 495, "y": 495, "w": 10, "h": 10}]
    level, ev = assess_dme(lesions, macula_center=(500.0, 500.0), disk_diameter=100.0)
    assert level == DMELevel.CENTER.value
    assert ev["requires_oct_confirmation"] is True


def test_dme_none_without_exudate():
    level, _ = assess_dme([], macula_center=(500.0, 500.0), disk_diameter=100.0)
    assert level == DMELevel.NONE.value


def test_evidence_is_always_produced():
    """FR-4-03：每条分级结论至少列出 1 条量化依据。"""
    decision = decide(
        model_probs=[0.1, 0.1, 0.7, 0.05, 0.05],
        lesions=[],
        macula_center=None,
        disk_diameter=0.0,
    )
    assert len(decision.evidence) >= 1
