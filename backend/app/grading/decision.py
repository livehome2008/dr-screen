"""分级融合决策层 + DME 疑似判定 + 置信度/校准（PRD §7.5）。

双通道：规则引擎（硬证据） + 模型概率（模式判别）→ 融合决策。
- 两者一致 → 直接采纳
- 相差 1 级 → 按"宁可判重"原则取更严重的一侧，并标记需复核
- 相差 ≥ 2 级 → 降级为"建议人工判读"，记录冲突样本
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from app.core.config import settings
from app.grading.rules import RuleEvidence, evaluate_421
from app.models.entities import GRADE_LABELS, DMELevel, DRGrade

#: 黄斑中心受累判定距离阈值（以视盘直径 DD 为单位）
DME_CENTER_DISTANCE_DD = 1.0
DME_NEAR_DISTANCE_DD = 2.0


@dataclass
class GradingDecision:
    dr_grade: int
    grade_label: str
    grade_probabilities: list[float]
    confidence: float
    dme_level: str
    dme_evidence: dict[str, Any] = field(default_factory=dict)
    rule_evidence: dict[str, Any] = field(default_factory=dict)
    rule_conflict: bool = False
    evidence: list[str] = field(default_factory=list)
    referral_required: bool = False
    needs_manual_review: bool = False
    calibration: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dr_grade": self.dr_grade,
            "grade_label": self.grade_label,
            "grade_probabilities": self.grade_probabilities,
            "confidence": self.confidence,
            "dme_level": self.dme_level,
            "dme_evidence": self.dme_evidence,
            "rule_evidence": self.rule_evidence,
            "rule_conflict": self.rule_conflict,
            "evidence": self.evidence,
            "referral_required": self.referral_required,
            "needs_manual_review": self.needs_manual_review,
            "calibration": self.calibration,
        }


def _ordinal_softmax(logits: list[float]) -> list[float]:
    """序数模型的概率展开：k 个累积阈值 → k+1 级概率。"""
    m = max(logits)
    exps = [math.exp(x - m) for x in logits]
    s = sum(exps)
    cum = [e / s for e in exps]  # P(y > k)
    probs = []
    prev = 1.0
    for c in cum:
        probs.append(max(prev - c, 0.0))
        prev = c
    probs.append(prev)
    total = sum(probs) or 1.0
    return [p / total for p in probs]


def fuse_grades(
    model_probs: list[float],
    rule: RuleEvidence,
) -> tuple[int, float, bool, list[str]]:
    """融合模型概率与规则硬证据。

    返回 (最终等级, 置信度, 是否冲突, 依据列表)
    """
    model_grade = int(max(range(len(model_probs)), key=lambda i: model_probs[i]))
    model_conf = float(model_probs[model_grade])
    rule_grade = rule.rule_grade

    # 规则引擎给出的下界：规则侧判定为某级时，模型不得低于该级（除非规则本身更轻）
    # 取两者中"有依据支持"的一侧，避免模型单方面压低分级造成漏诊
    evidence: list[str] = []
    if rule.triggered:
        evidence.extend(rule.triggered)
    else:
        evidence.append(
            f"未触发 4:2:1 重度 NPDR 判据（出血超阈值象限 {rule.he_quadrants_over_threshold} 个，"
            f"IRMA 象限 {rule.irma_quadrants} 个，总病灶 {rule.total_lesions} 处）"
        )
    evidence.append(f"模型模式判别输出「{GRADE_LABELS[model_grade]}」（概率 {model_conf:.3f}）")
    evidence.extend(rule.notes)

    diff = abs(model_grade - rule_grade)
    conflict = diff >= 2

    if diff == 0:
        final = model_grade
        confidence = min(0.99, model_conf * 0.75 + 0.25 * min(1.0, rule.total_lesions / 10.0) + 0.2)
    elif diff == 1:
        # 筛查场景：宁可判重，不可漏诊
        final = max(model_grade, rule_grade)
        confidence = model_conf * 0.6
        evidence.append(
            f"模型与规则相差 1 级，按筛查场景『宁可判重』原则取更严重一侧「{GRADE_LABELS[final]}」"
        )
    else:
        final = max(model_grade, rule_grade)
        confidence = model_conf * 0.45
        conflict = True
        evidence.append(rule.conflict_note or "模型与规则严重不一致，标记为建议人工判读")

    if rule.nv_present:
        evidence.append("检出新生血管（NV），提示增殖期改变")
        final = max(final, int(DRGrade.PDR))
    if rule.ex_present:
        evidence.append("检出硬性渗出（EX），提示存在糖尿病黄斑水肿风险")

    confidence = float(max(0.0, min(0.99, confidence)))
    return final, confidence, conflict, evidence


def assess_dme(
    lesions: list[dict[str, Any]],
    *,
    macula_center: tuple[float, float] | None,
    disk_diameter: float,
) -> tuple[str, dict[str, Any]]:
    """DME 疑似判定（FR-4-05）。

    基于硬渗/渗出与黄斑中心的距离，输出：
      no_suspicion / suspected_non_center / suspected_center_involved
    始终附带"建议 OCT 确认"。
    """
    ev: dict[str, Any] = {
        "method": "exudate_distance_to_macula",
        "requires_oct_confirmation": True,
        "note": "基于 CFP 的替代指标，仅为提示级能力，建议 OCT 确认。",
    }
    if not macula_center or disk_diameter <= 0:
        ev["level"] = DMELevel.NONE.value
        ev["reason"] = "缺少黄斑定位信息，无法评估"
        return DMELevel.NONE.value, ev

    mx, my = macula_center
    near_ex = 0
    near_he = 0
    min_dist_dd = None
    for les in lesions:
        ltype = (les.get("type") or "").upper()
        cx = float(les.get("x", 0)) + float(les.get("w", 0)) / 2
        cy = float(les.get("y", 0)) + float(les.get("h", 0)) / 2
        dist = math.hypot(cx - mx, cy - my) / disk_diameter
        if min_dist_dd is None or dist < min_dist_dd:
            min_dist_dd = dist
        if dist <= DME_CENTER_DISTANCE_DD:
            if ltype == "EX":
                near_ex += 1
            elif ltype == "HE":
                near_he += 1
        elif dist <= DME_NEAR_DISTANCE_DD and ltype == "EX":
            near_ex += 1

    ev["min_distance_dd"] = round(min_dist_dd, 3) if min_dist_dd is not None else None
    ev["exudates_near_macula"] = near_ex
    ev["hemorrhages_near_macula"] = near_he

    # 注意：min_dist_dd 可能为 0.0（病灶中心恰在黄斑中心），不能用 `or` 短路
    closest = min_dist_dd if min_dist_dd is not None else 99.0
    center_has_ex = near_ex >= 1 and closest <= DME_CENTER_DISTANCE_DD
    center_has_he = near_he >= 3 and closest <= DME_CENTER_DISTANCE_DD

    if center_has_ex:
        level = DMELevel.CENTER
        ev["reason"] = (
            f"黄斑中心 {DME_CENTER_DISTANCE_DD} DD 范围内检出硬性渗出（最近距离 {closest:.2f} DD）"
        )
    elif center_has_he:
        level = DMELevel.CENTER
        ev["reason"] = f"黄斑中心区域出血密集（{near_he} 处，最近 {closest:.2f} DD）"
    elif near_ex >= 1:
        level = DMELevel.NON_CENTER
        ev["reason"] = (
            f"黄斑周围 {DME_NEAR_DISTANCE_DD} DD 内检出硬性渗出"
            f"（最近距离 {closest:.2f} DD），提示可能非中心受累"
        )
    else:
        level = DMELevel.NONE
        ev["reason"] = "黄斑区未见硬性渗出聚集"

    ev["level"] = level.value
    return level.value, ev


def expected_calibration_error(probs: list[float], confidence: float, label: int) -> float:
    """单样本 ECE 近似：|预测置信度 - 是否预测正确|。"""
    pred = int(max(range(len(probs)), key=lambda i: probs[i]))
    return abs(confidence - (1.0 if pred == label else 0.0))


def decide(
    *,
    model_probs: list[float],
    lesions: list[dict[str, Any]],
    macula_center: tuple[float, float] | None,
    disk_diameter: float,
    model_probs_source: str = "model",
) -> GradingDecision:
    """完整决策：规则 → 融合 → DME → 置信度。"""
    model_grade = int(max(range(len(model_probs)), key=lambda i: model_probs[i]))
    rule = evaluate_421(lesions, model_grade=model_grade)
    final_grade, confidence, conflict, evidence = fuse_grades(model_probs, rule)

    dme_level, dme_ev = assess_dme(
        lesions, macula_center=macula_center, disk_diameter=disk_diameter
    )

    # 融合后重排概率：以最终等级为中心平滑
    probs = list(model_probs)
    probs[final_grade] = min(0.999, max(probs[final_grade], confidence))
    total = sum(probs) or 1.0
    probs = [p / total for p in probs]

    needs_manual = conflict or confidence < settings.confidence_threshold_low
    if needs_manual:
        evidence.append(
            f"置信度 {confidence:.3f} "
            + ("低于阈值" if confidence < settings.confidence_threshold_low else "")
            + "，标记为低置信并强制优先人工复核"
        )

    referral = final_grade >= int(DRGrade.MODERATE_NPDR) or dme_level in (
        DMELevel.CENTER.value,
        DMELevel.NON_CENTER.value,
    )

    return GradingDecision(
        dr_grade=final_grade,
        grade_label=GRADE_LABELS[final_grade],
        grade_probabilities=[round(p, 5) for p in probs],
        confidence=round(confidence, 4),
        dme_level=dme_level,
        dme_evidence=dme_ev,
        rule_evidence=rule.to_dict(),
        rule_conflict=conflict,
        evidence=evidence,
        referral_required=referral,
        needs_manual_review=needs_manual,
        calibration={
            "ece_single": round(
                expected_calibration_error(model_probs, confidence, final_grade), 4
            ),
            "source": model_probs_source,
            "threshold_low_confidence": settings.confidence_threshold_low,
        },
    )
