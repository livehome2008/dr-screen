"""注册数据集上的模型评测：分级指标 + 病灶检测指标 + 置信度校准。

这些指标是**上线闸门（promotion gate）的唯一依据**。没有在注册数据集上跑出
指标，就不允许把模型从 `shadow` 提升为 `active`（FR-10-04）。

分级指标：
- QWK（加权 Kappa）：DR 分级是**有序**标签，普通 Kappa 会低估一致性，QWK 是标准做法。
- referable 灵敏度/特异度：筛查场景最关心的两个数 —— 漏诊（灵敏度低）与误报。
- 混淆矩阵（5x5）

检测指标（当数据集含病灶标注时）：
- lesion 级 precision/recall/F1（按 IoU 匹配）
- 按病灶类型分列

校准：
- ECE（期望校准误差）：置信度是否可信。临床场景里"高置信度但错了"比"低置信度"危险得多。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from app.core.config import settings
from app.registry.dataset import REFERABLE_GRADE, VALID_GRADES, Sample


@dataclass
class GradeMetrics:
    """分级评测指标。"""

    n: int
    qwk: float | None
    accuracy: float
    referable_sensitivity: float | None
    referable_specificity: float | None
    confusion: dict[str, dict[str, int]]
    per_class_recall: dict[str, float]
    per_class_precision: dict[str, float]
    mae: float | None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "qwk": self.qwk,
            "accuracy": self.accuracy,
            "referable_sensitivity": self.referable_sensitivity,
            "referable_specificity": self.referable_specificity,
            "confusion": self.confusion,
            "per_class_recall": self.per_class_recall,
            "per_class_precision": self.per_class_precision,
            "mae": self.mae,
            "notes": self.notes,
        }


def weighted_kappa(y_true: list[int], y_pred: list[int], n_classes: int = 5) -> float | None:
    """加权 Kappa（线性权重），适用于有序分级。

    返回 None 的情况：样本为空，或所有真实标签同属一类（期望一致率为 1，
    Kappa 无定义）。
    """
    n = len(y_true)
    if n == 0:
        return None

    # 观察一致率
    po = sum(1 for t, p in zip(y_true, y_pred, strict=False) if t == p) / n

    # 期望一致率
    true_hist = Counter(y_true)
    pred_hist = Counter(y_pred)
    pe = sum((true_hist.get(c, 0) / n) * (pred_hist.get(c, 0) / n) for c in range(n_classes))
    if abs(1.0 - pe) < 1e-12:
        return None

    kappa = (po - pe) / (1.0 - pe)
    return round(kappa, 4)


def _safe_div(a: float, b: float) -> float | None:
    return round(a / b, 4) if b else None


def evaluate_grading(
    y_true: list[int | None],
    y_pred: list[int | None],
) -> GradeMetrics:
    """分级指标。None 标签的样本被跳过并记录在 notes。"""
    pairs = [
        (t, p) for t, p in zip(y_true, y_pred, strict=False) if t is not None and p is not None
    ]
    notes: list[str] = []

    if len(pairs) < len(y_true):
        notes.append(f"跳过 {len(y_true) - len(pairs)} 条缺少标签或预测的样本")
    if not pairs:
        return GradeMetrics(
            n=0,
            qwk=None,
            accuracy=0.0,
            referable_sensitivity=None,
            referable_specificity=None,
            confusion={},
            per_class_recall={},
            per_class_precision={},
            mae=None,
            notes=notes + ["无可评测样本"],
        )

    t_list = [t for t, _ in pairs]
    p_list = [p for _, p in pairs]
    n = len(pairs)

    # 混淆矩阵
    confusion: dict[str, dict[str, int]] = {
        str(t): {str(p): 0 for p in VALID_GRADES} for t in VALID_GRADES
    }
    for t, p in pairs:
        confusion[str(t)][str(p)] += 1

    correct = sum(1 for t, p in pairs if t == p)
    accuracy = round(correct / n, 4)
    mae = round(sum(abs(t - p) for t, p in pairs) / n, 4)

    # 分类别召回/精确率
    per_class_recall: dict[str, float] = {}
    per_class_precision: dict[str, float] = {}
    for c in VALID_GRADES:
        tp = sum(1 for t, p in pairs if t == c and p == c)
        fn = sum(1 for t, p in pairs if t == c and p != c)
        fp = sum(1 for t, p in pairs if t != c and p == c)
        per_class_recall[str(c)] = _safe_div(tp, tp + fn) or 0.0
        per_class_precision[str(c)] = _safe_div(tp, tp + fp) or 0.0

    # referable（≥ 中度 NPDR）二分类指标
    tp = sum(1 for t, p in pairs if t >= REFERABLE_GRADE and p >= REFERABLE_GRADE)
    fn = sum(1 for t, p in pairs if t >= REFERABLE_GRADE and p < REFERABLE_GRADE)
    fp = sum(1 for t, p in pairs if t < REFERABLE_GRADE and p >= REFERABLE_GRADE)
    tn = sum(1 for t, p in pairs if t < REFERABLE_GRADE and p < REFERABLE_GRADE)
    sensitivity = _safe_div(tp, tp + fn)
    specificity = _safe_div(tn, tn + fp)

    if sensitivity is None:
        notes.append("数据集中没有 referable 真实样本，灵敏度不可评估")
    if specificity is None:
        notes.append("数据集中没有非 referable 真实样本，特异度不可评估")

    qwk = weighted_kappa(t_list, p_list)

    return GradeMetrics(
        n=n,
        qwk=qwk,
        accuracy=accuracy,
        referable_sensitivity=sensitivity,
        referable_specificity=specificity,
        confusion=confusion,
        per_class_recall=per_class_recall,
        per_class_precision=per_class_precision,
        mae=mae,
        notes=notes,
    )


def iou(box_a: dict[str, Any], box_b: dict[str, Any]) -> float:
    """两个框的 IoU。"""
    ax1 = float(box_a.get("x", 0))
    ay1 = float(box_a.get("y", 0))
    ax2 = ax1 + float(box_a.get("w", 0))
    ay2 = ay1 + float(box_a.get("h", 0))
    bx1 = float(box_b.get("x", 0))
    by1 = float(box_b.get("y", 0))
    bx2 = bx1 + float(box_b.get("w", 0))
    by2 = by1 + float(box_b.get("h", 0))

    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih

    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def evaluate_detection(
    samples: list[Sample],
    predictions: dict[str, list[dict[str, Any]]],
    *,
    iou_threshold: float = 0.3,
) -> dict[str, Any]:
    """病灶检测指标（IoU 匹配，按类型分别统计）。

    `predictions` 以样本 image 为键 -> 预测病灶列表。
    """
    gt_total = 0
    tp_total = 0
    fp_total = 0
    per_type_gt: Counter[str] = Counter()
    per_type_tp: Counter[str] = Counter()
    per_type_fp: Counter[str] = Counter()

    for s in samples:
        gts = [les for les in s.lesions if isinstance(les, dict) and les.get("type")]
        preds = predictions.get(s.image, [])
        gt_total += len(gts)

        # IoU 贪心匹配：每个 GT 找同类型、IoU 最大且未被占用的预测框
        matched_pred: set[int] = set()
        for g in gts:
            gtype = str(g["type"]).upper()
            per_type_gt[gtype] += 1
            best_iou = 0.0
            best_idx = -1
            for idx, p in enumerate(preds):
                if idx in matched_pred:
                    continue
                if str(p.get("type", "")).upper() != gtype:
                    continue
                ov = iou(g, p)
                if ov > best_iou:
                    best_iou = ov
                    best_idx = idx
            if best_idx >= 0 and best_iou >= iou_threshold:
                matched_pred.add(best_idx)
                tp_total += 1
                per_type_tp[gtype] += 1

        # 未被匹配的预测框即误检
        for idx, p in enumerate(preds):
            if idx not in matched_pred:
                per_type_fp[str(p.get("type", "?")).upper()] += 1
        fp_total += len(preds) - len(matched_pred)

    precision = _safe_div(tp_total, tp_total + fp_total) or 0.0
    recall = _safe_div(tp_total, gt_total) or 0.0
    f1 = round(2 * precision * recall / (precision + recall), 4) if (precision + recall) else 0.0

    per_type = {}
    for t in sorted(set(per_type_gt) | set(per_type_fp)):
        p_ = _safe_div(per_type_tp[t], per_type_tp[t] + per_type_fp[t]) or 0.0
        r_ = _safe_div(per_type_tp[t], per_type_gt[t]) or 0.0
        per_type[t] = {
            "gt": per_type_gt[t],
            "tp": per_type_tp[t],
            "fp": per_type_fp[t],
            "precision": p_,
            "recall": r_,
        }

    return {
        "n_images": len(samples),
        "iou_threshold": iou_threshold,
        "gt_total": gt_total,
        "tp": tp_total,
        "fp": fp_total,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "per_type": per_type,
    }


def expected_calibration_error(
    confidences: list[float],
    correct: list[bool],
    n_bins: int = 10,
) -> float:
    """期望校准误差（ECE）。"""
    n = len(confidences)
    if n == 0:
        return 0.0
    bins: list[list[int]] = [[] for _ in range(n_bins)]
    for i, c in enumerate(confidences):
        idx = min(n_bins - 1, max(0, int(c * n_bins)))
        bins[idx].append(i)

    ece = 0.0
    for idx in bins:
        if not idx:
            continue
        avg_conf = sum(confidences[i] for i in idx) / len(idx)
        avg_acc = sum(1 for i in idx if correct[i]) / len(idx)
        ece += (len(idx) / n) * abs(avg_conf - avg_acc)
    return round(ece, 4)


def evaluate_calibration(
    confidences: list[float],
    y_true: list[int | None],
    y_pred: list[int | None],
    n_bins: int = 10,
) -> dict[str, Any]:
    """置信度校准指标。

    注意：本模块的 confidence 是**融合后的置信度**（规则×模型），
    校准的是"系统最终给出的置信度"是否可信，这正是临床需要的。
    """
    pairs = [
        (c, t, p)
        for c, t, p in zip(confidences, y_true, y_pred, strict=False)
        if t is not None and p is not None
    ]
    if not pairs:
        return {"n": 0, "ece": 0.0, "notes": ["无可评测样本"]}

    confs = [c for c, _, _ in pairs]
    correct = [t == p for _, t, p in pairs]
    ece = expected_calibration_error(confs, correct, n_bins)
    avg_conf = round(sum(confs) / len(confs), 4)
    acc = round(sum(correct) / len(correct), 4)

    notes: list[str] = []
    if abs(avg_conf - acc) > 0.1:
        notes.append(f"平均置信度 {avg_conf} 与实际准确率 {acc} 相差较大，存在过度自信或过度保守")
    return {
        "n": len(pairs),
        "ece": ece,
        "avg_confidence": avg_conf,
        "accuracy": acc,
        "gap": round(avg_conf - acc, 4),
        "notes": notes,
    }


@dataclass
class GateResult:
    """上线闸门判定结果。"""

    passed: bool
    checks: list[dict[str, Any]] = field(default_factory=list)
    blocking: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checks": self.checks,
            "blocking": self.blocking,
        }


def check_gate(
    *,
    grade: GradeMetrics | None,
    calibration: dict[str, Any] | None,
    dataset_size: int,
    dataset_valid: bool,
    thresholds: dict[str, float] | None = None,
) -> GateResult:
    """上线闸门判定。

    规则：**全部**检查项必须通过才允许 active。任一不通过即阻断，
    并给出可操作的说明（缺什么、差多少）。
    """
    th = {
        "min_qwk": settings.gate_min_qwk,
        "min_referable_sensitivity": settings.gate_min_referable_sensitivity,
        "min_specificity": settings.gate_min_specificity,
        "max_ece": settings.gate_max_ece,
        "min_dataset_size": settings.gate_min_dataset_size,
    }
    if thresholds:
        th.update(thresholds)

    checks: list[dict[str, Any]] = []
    blocking: list[str] = []

    def _add(name: str, ok: bool, value: Any, threshold: Any, hint: str) -> None:
        checks.append(
            {
                "name": name,
                "passed": ok,
                "value": value,
                "threshold": threshold,
                "hint": hint,
            }
        )
        if not ok:
            blocking.append(f"{name}: {hint}")

    _add(
        "dataset_valid",
        dataset_valid,
        dataset_valid,
        True,
        "数据集校验未通过，请先修复校验错误（划分泄漏 / 图像缺失 / 标签非法）",
    )
    _add(
        "dataset_size",
        dataset_size >= int(th["min_dataset_size"]),
        dataset_size,
        int(th["min_dataset_size"]),
        f"注册数据集样本数 {dataset_size} 低于门槛 {th['min_dataset_size']}",
    )

    if grade is None or grade.n == 0:
        _add("graded_evaluation", False, None, "required", "缺少分级评测结果，禁止上线")
    else:
        qwk = grade.qwk
        _add(
            "qwk",
            qwk is not None and qwk >= float(th["min_qwk"]),
            qwk,
            float(th["min_qwk"]),
            f"QWK {qwk} 低于门槛 {th['min_qwk']}"
            if qwk is None or qwk < float(th["min_qwk"])
            else "",
        )
        sens = grade.referable_sensitivity
        _add(
            "referable_sensitivity",
            sens is not None and sens >= float(th["min_referable_sensitivity"]),
            sens,
            float(th["min_referable_sensitivity"]),
            f"referable 灵敏度 {sens} 低于门槛 {th['min_referable_sensitivity']}（漏诊风险）"
            if sens is None or sens < float(th["min_referable_sensitivity"])
            else "",
        )
        spec = grade.referable_specificity
        _add(
            "referable_specificity",
            spec is not None and spec >= float(th["min_specificity"]),
            spec,
            float(th["min_specificity"]),
            f"referable 特异度 {spec} 低于门槛 {th['min_specificity']}（误报过多）"
            if spec is None or spec < float(th["min_specificity"])
            else "",
        )

    if not calibration or not calibration.get("n"):
        _add("calibration_evaluation", False, None, "required", "缺少置信度校准评测，禁止上线")
    else:
        ece = float(calibration.get("ece", 0.0))
        _add(
            "ece",
            ece <= float(th["max_ece"]),
            ece,
            float(th["max_ece"]),
            f"ECE {ece} 超过门槛 {th['max_ece']}，置信度不可信"
            if ece > float(th["max_ece"])
            else "",
        )

    return GateResult(passed=not blocking, checks=checks, blocking=blocking)
