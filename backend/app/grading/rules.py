"""4:2:1 规则引擎（PRD §7.5 设计说明 / FR-4-03）。

规则必须"可计算、可审计"，不能是"模型说有就有"。
判定树输出硬证据（各象限计数、静脉串珠象限数、IRMA 象限数），
与模型概率融合；冲突时降级为"建议人工判读"并记录冲突样本。

4:2:1 规则（重度 NPDR 判据，满足任一）：
  1) 4 个象限各有 >20 处视网膜内出血
  2) ≥2 个象限有明确静脉串珠
  3) ≥1 个象限有显著 IRMA
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from app.models.entities import DRGrade

#: 象限集合（ICDR 命名：ST/SN/IT/IN）
QUADRANTS = ("ST", "SN", "IT", "IN")

#: 各病灶类型对应的"4:2:1 证据"映射
#: HE 计入"视网膜内出血"；IRMA 计入 IRMA 判据；静脉串珠在 V1 由 SE+结构特征近似
SEVERE_NPDR_HE_THRESHOLD = 20  # 每象限出血 > 20
SEVERE_NPDR_VB_QUADRANTS = 2  # 静脉串珠象限数 ≥ 2
SEVERE_NPDR_IRMA_QUADRANTS = 1  # IRMA 象限数 ≥ 1

#: 中度 NPDR 下界：任何超过"轻度"的病灶组合
MODERATE_MARKERS = {"EX", "SE", "IRMA", "NV", "HE"}


@dataclass
class RuleEvidence:
    """规则引擎输出的可解释硬证据。"""

    quadrant_he: dict[str, int] = field(default_factory=dict)
    quadrant_lesions: dict[str, dict[str, int]] = field(default_factory=dict)
    quadrant_total: dict[str, int] = field(default_factory=dict)
    he_quadrants_over_threshold: int = 0
    venous_beading_quadrants: int = 0
    irma_quadrants: int = 0
    nv_present: bool = False
    ex_present: bool = False
    total_he: int = 0
    total_lesions: int = 0
    triggered: list[str] = field(default_factory=list)
    rule_grade: int = 0
    rule_grade_label: str = ""
    conflict_with_model: bool = False
    conflict_note: str = ""
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def aggregate_quadrants(
    lesions: list[dict[str, Any]],
) -> tuple[dict[str, int], dict[str, dict[str, int]], dict[str, int]]:
    """按象限聚合病灶计数（FR-3-03）。

    lesions: [{type, quadrant, ...}]
    返回 (每象限出血数, 每象限各类型计数, 每象限总数)
    """
    q_he = dict.fromkeys(QUADRANTS, 0)
    q_type = {q: {} for q in QUADRANTS}
    q_total = dict.fromkeys(QUADRANTS, 0)
    for les in lesions:
        q = (les.get("quadrant") or "unknown").upper()
        if q not in q_total:
            q = "unknown"
            q_type.setdefault(q, {})
        ltype = (les.get("type") or "").upper()
        q_type[q][ltype] = q_type[q].get(ltype, 0) + 1
        q_total[q] = q_total.get(q, 0) + 1
        if ltype == "HE":
            q_he[q] = q_he.get(q, 0) + 1
    return q_he, q_type, q_total


def _count_venous_beading(q_type: dict[str, dict[str, int]], lesions: list[dict[str, Any]]) -> int:
    """静脉串珠象限计数。

    V1 无独立静脉串珠标注类别，采用近似策略：
    若病灶清单中显式携带 `venous_beading` 标记则直接采用；
    否则用"象限内 SE(软性渗出) + HE 密集"作为弱信号，但不单独触发规则，
    仅作为可解释证据展示，避免误判（宁可判轻让人复查，不可误判重度）。
    """
    flagged = {
        (les.get("quadrant") or "").upper() for les in lesions if les.get("venous_beading") is True
    }
    return len(flagged & set(QUADRANTS))


def evaluate_421(
    lesions: list[dict[str, Any]],
    *,
    model_grade: int | None = None,
) -> RuleEvidence:
    """执行 4:2:1 判定树。"""
    q_he, q_type, q_total = aggregate_quadrants(lesions)

    ev = RuleEvidence(
        quadrant_he=q_he,
        quadrant_lesions=q_type,
        quadrant_total=q_total,
        total_he=sum(q_he.values()),
        total_lesions=sum(q_total.values()),
    )
    ev.he_quadrants_over_threshold = sum(
        1 for q in QUADRANTS if q_he.get(q, 0) > SEVERE_NPDR_HE_THRESHOLD
    )
    ev.venous_beading_quadrants = _count_venous_beading(q_type, lesions)
    ev.irma_quadrants = sum(1 for q in QUADRANTS if q_type.get(q, {}).get("IRMA", 0) > 0)
    ev.nv_present = any((les.get("type") or "").upper() == "NV" for les in lesions)
    ev.ex_present = any((les.get("type") or "").upper() == "EX" for les in lesions)

    # --- 触发重度 NPDR 的三条判据 ---
    if ev.he_quadrants_over_threshold >= 4:
        ev.triggered.append(
            f"4:2:1-A 4 个象限各有 >{SEVERE_NPDR_HE_THRESHOLD} 处视网膜内出血"
            f"（各象限 { {q: q_he.get(q, 0) for q in QUADRANTS} }）"
        )
    if ev.venous_beading_quadrants >= SEVERE_NPDR_VB_QUADRANTS:
        ev.triggered.append(f"4:2:1-B {ev.venous_beading_quadrants} 个象限存在明确静脉串珠")
    if ev.irma_quadrants >= SEVERE_NPDR_IRMA_QUADRANTS:
        ev.triggered.append(f"4:2:1-C {ev.irma_quadrants} 个象限存在显著 IRMA")

    if ev.triggered:
        ev.rule_grade = int(DRGrade.SEVERE_NPDR)
    elif ev.nv_present:
        ev.rule_grade = int(DRGrade.PDR)
    elif ev.ex_present or ev.irma_quadrants > 0 or ev.total_he > 5:
        ev.rule_grade = int(DRGrade.MODERATE_NPDR)
    elif ev.total_lesions > 0:
        ev.rule_grade = int(DRGrade.MILD_NPDR)
    else:
        ev.rule_grade = int(DRGrade.NO_DR)

    # 静脉串珠弱信号提示（不改变判定，仅作证据）
    weak = [q for q in QUADRANTS if q_type.get(q, {}).get("SE", 0) >= 2 and q_he.get(q, 0) >= 15]
    if weak:
        ev.notes.append(f"象限 {weak} 内软性渗出密集且出血较多，存在静脉串珠可能，建议人工复核确认")

    ev.rule_grade_label = {
        0: "无 DR",
        1: "轻度非增殖期 DR",
        2: "中度非增殖期 DR",
        3: "重度非增殖期 DR",
        4: "增殖期 DR",
    }[ev.rule_grade]

    if model_grade is not None:
        diff = abs(model_grade - ev.rule_grade)
        if diff >= 2:
            ev.conflict_with_model = True
            ev.conflict_note = (
                f"规则引擎判定「{ev.rule_grade_label}」与模型判定等级相差 {diff} 级，"
                "按 PRD 要求降级为「建议人工判读」并归档冲突样本。"
            )
    return ev
