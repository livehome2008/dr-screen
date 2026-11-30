"""置信度校准（PRD §8 第 8 项）。

## 为什么需要

临床场景里「**高置信度但错了**」比「低置信度」危险得多：
低置信度会触发人工复核，高置信度的错误会被直接采信。
模型输出的原始置信度（softmax 概率）**通常过度自信** ——
尤其在小样本医学数据集上训练的模型。

§8 第 8 项的要求是「接入 ECE/可靠性曲线，用真实复核数据做温度标定」。
本模块提供：

- **温度标定（temperature scaling）**：一个标量参数 T，
  把 logits 除以 T 后再 softmax。T > 1 压低过度自信，T < 1 提升保守度。
  **只改置信度，不改 argmax 预测** —— 所以不改变分级结论，
  只让置信度变得可信。这是医学场景最需要的性质。
- **可靠性曲线（reliability diagram）**：分箱后「预测置信度 vs 实际准确率」。
- **ECE / MCE / Brier**：三个互补的校准度量。

## 两种标定对象（不要混用）

温度标定的数学对象是**一个标量 T**，但要拟合它，
必须先说清楚「被标定的那个概率」到底是什么：

### 1. 多类别标签（DR-Screen 的主场景）

模型给出 5 个类别的概率 `p = [p0..p4]`，真值是 `y`（医师最终判定的分级）。
标定：`p' = softmax(log(p) / T)`。

这是 Guo et al. (2017) 的标准做法。目标函数是**多类别交叉熵**：

    NLL(T) = -[ log p'_y ]

`argmax(p')` 与 `argmax(p)` 相同（正数 T 不改变排序），
所以**分级结论不变，只改置信度**。

### 2. 二分类「是否正确」

模型输出一个 `P(正确)` 的概率 `q`，真值 `y ∈ {0,1}`。
标定：`q' = sigmoid(logit(q) / T)`，目标是二项 NLL。

**注意**：DR-Screen 的 `InferenceResult.confidence` **不是** `P(正确)` ——
它是「模型对所预测分级的确信度」。把它当成 `P(正确)` 喂进二项 NLL
会让温度方向**反掉**：
「模型说 0.2 但实际 90% 对」这种欠自信样本，
错误的目标函数会一路把 T 推到上界（更自信），与标定目的正相反。

所以本模块把两个场景的函数**分开命名**，不提供混淆的通用入口：

- `fit_temperature(probs, labels)`  —— 多类别（主场景）
- `fit_temperature_binary(q, labels)` —— 二分类 P(正确)

## 诚实边界

- 温度标定需要**有标签的数据**。在 DR-Screen 里，
  标签来自医师复核结果（`ReviewRecord.final_grade`），
  即「医师最终判定的分级 vs 模型当时给出的分级概率」。
- 只有**复核过的病例**才有标签，因此这个标定反映的是
  「被复核人群上的校准」—— 存在选择偏差（复核本身不随机）。
  文档里必须如实说明，不能说成「全人群校准」。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from app.core.logging import get_logger

logger = get_logger(__name__)

#: 温度搜索的上下界
#:
#: 下界 0.5 而不是 0.05：温度趋近 0 时 `softmax(log(p)/T)` 会让置信度
#: 饱和到 1.0（预测类别概率 -> 1，其余 -> 0）。此时所有置信度都变成
#: 「非 0 即 1」，模型丧失了表达不确定性的能力 ——
#: 对临床系统来说是**倒退**，不是改进。
#:
#: 标定只允许让模型「更保守」（T>1）或「略微更自信」（T>=0.5），
#: 不允许把模型推成「永远确定」。
TEMP_MIN = 0.5
TEMP_MAX = 10.0
#: 粗搜步数
TEMP_STEPS = 200

#: 标定必须带来的最小 NLL 改善。改善小于这个值就保持 T=1 ——
#: NLL 在某些区域是平的，无意义的标定只会把置信度推向饱和。
MIN_IMPROVEMENT = 1e-4

#: 概率的安全下界（避免 log(0)）
EPS = 1e-12


@dataclass
class CalibrationParams:
    """标定参数。"""

    temperature: float = 1.0
    method: str = "identity"
    n_samples: int = 0
    ece_before: float = 0.0
    ece_after: float = 0.0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": round(self.temperature, 4),
            "method": self.method,
            "n_samples": self.n_samples,
            "ece_before": self.ece_before,
            "ece_after": self.ece_after,
            "notes": self.notes,
        }


@dataclass
class ReliabilityBin:
    """可靠性曲线上的一个分箱。"""

    lower: float
    upper: float
    count: int
    avg_confidence: float
    accuracy: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "lower": round(self.lower, 4),
            "upper": round(self.upper, 4),
            "count": self.count,
            "avg_confidence": round(self.avg_confidence, 4),
            "accuracy": round(self.accuracy, 4),
            "gap": round(self.avg_confidence - self.accuracy, 4),
        }


# ------------------------------------------------------------------
# 度量
# ------------------------------------------------------------------


def expected_calibration_error(
    confidences: Sequence[float],
    correct: Sequence[bool],
    n_bins: int = 10,
) -> float:
    """期望校准误差（ECE）。

    ECE = Σ (n_b / N) · |avg_conf_b - acc_b|

    最常用的单一数字。缺点是**分箱方式会影响结果**，
    且对「哪一箱偏了」不敏感 —— 所以要配合可靠性曲线一起看。
    """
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


def maximum_calibration_error(
    confidences: Sequence[float],
    correct: Sequence[bool],
    n_bins: int = 10,
) -> float:
    """最大校准误差（MCE）。

    ECE 的补充：单个分箱里最大的偏差。
    ECE 可能很小但某一箱偏得离谱 —— 那个箱往往就是高置信度区间，
    正是最危险的。
    """
    n = len(confidences)
    if n == 0:
        return 0.0
    bins: list[list[int]] = [[] for _ in range(n_bins)]
    for i, c in enumerate(confidences):
        idx = min(n_bins - 1, max(0, int(c * n_bins)))
        bins[idx].append(i)

    worst = 0.0
    for idx in bins:
        if not idx:
            continue
        avg_conf = sum(confidences[i] for i in idx) / len(idx)
        # 注意：`correct[i]` 是 bool，不能再迭代它 ——
        # 写成 `sum(1 for i in correct[i])` 会抛
        # "TypeError: argument of type 'bool' is not iterable"。
        avg_acc = sum(1 for i in idx if correct[i]) / len(idx)
        worst = max(worst, abs(avg_conf - avg_acc))
    return round(worst, 4)


def brier_score(confidences: Sequence[float], correct: Sequence[bool]) -> float:
    """Brier 分数（越小越好）。

    对**单个**样本的置信度比 ECE 敏感 —— 它不看分箱，
    所以能反映「个别样本的置信度离谱」这种情况。
    """
    n = len(confidences)
    if n == 0:
        return 0.0
    total = sum(
        (c - (1.0 if ok else 0.0)) ** 2 for c, ok in zip(confidences, correct, strict=False)
    )
    return round(total / n, 4)


def reliability_curve(
    confidences: Sequence[float],
    correct: Sequence[bool],
    n_bins: int = 10,
) -> list[ReliabilityBin]:
    """可靠性曲线数据。

    返回每个非空分箱的「平均置信度」与「实际准确率」。
    理想情况下两者相等（模型说 80% 就该有 80% 准确）。
    """
    n = len(confidences)
    if n == 0:
        return []
    bins: list[list[int]] = [[] for _ in range(n_bins)]
    for i, c in enumerate(confidences):
        idx = min(n_bins - 1, max(0, int(c * n_bins)))
        bins[idx].append(i)

    out: list[ReliabilityBin] = []
    for idx, members in enumerate(bins):
        if not members:
            continue
        avg_conf = sum(confidences[i] for i in members) / len(members)
        acc = sum(1 for i in members if correct[i]) / len(members)
        out.append(
            ReliabilityBin(
                lower=idx / n_bins,
                upper=(idx + 1) / n_bins,
                count=len(members),
                avg_confidence=avg_conf,
                accuracy=acc,
            )
        )
    return out


# ------------------------------------------------------------------
# 概率 / logits 变换
# ------------------------------------------------------------------


def probabilities_to_logits(probs: Sequence[float]) -> list[float]:
    """概率 -> logits（取对数）。

    softmax 的逆（差一个常数，对 softmax 无影响）。
    """
    return [math.log(max(p, EPS)) for p in probs]


def apply_temperature_to_probs(probs: Sequence[float], temperature: float) -> list[float]:
    """对多类别概率施加温度标定。

    `p' = softmax(log(p) / T)`

    **不改变 argmax**（正数 T 不改变排序）——
    所以分级结论不变，只改置信度。这是标定能安全上线的前提。
    """
    if temperature <= 0:
        raise ValueError("temperature 必须为正数")
    if not probs:
        return []
    if temperature == 1.0:
        return list(probs)
    logits = [lp / temperature for lp in probabilities_to_logits(probs)]
    m = max(logits)
    exps = [math.exp(x - m) for x in logits]
    s = sum(exps)
    return [e / s for e in exps]


def apply_temperature(confidence: float, temperature: float) -> float:
    """对**二分类概率**施加温度标定。

    `q' = sigmoid(logit(q) / T)`

    ## 重要：输入必须是「某个二元事件的概率」

    本函数把 `confidence` 当作待标定的概率。调用方必须保证
    传入的量语义上确实是概率（例如「P(该结论正确)」）。

    **DR-Screen 的 `InferenceResult.confidence` 不是这个量** ——
    它是「模型对所预测分级的确信度」。要标定它请用
    `apply_temperature_to_probs`（多类别路径）。

    混用会让温度方向反掉：把「模型说 0.2 但实际 90% 对」
    这种欠自信样本直接当 P(正确) 处理，目标函数会把 T 推到上界，
    与标定目的正相反。
    """
    if temperature <= 0:
        raise ValueError("temperature 必须为正数")
    p = min(max(confidence, EPS), 1 - EPS)
    if temperature == 1.0:
        return p
    odds = p / (1 - p)
    scaled = odds ** (1.0 / temperature)
    return scaled / (1 + scaled)


# ------------------------------------------------------------------
# 目标函数
# ------------------------------------------------------------------


def multiclass_nll(
    probs: Sequence[Sequence[float]],
    labels: Sequence[int],
    temperature: float,
) -> float:
    """多类别交叉熵（温度标定的目标函数）。

    NLL(T) = -mean[ log softmax(log(p)/T)[y] ]

    用交叉熵而不是 ECE：ECE 是分段常数函数，梯度不连续，
    梯度搜索会卡住；交叉熵光滑且是标准做法。
    """
    if not probs:
        return 0.0
    total = 0.0
    for p, y in zip(probs, labels, strict=False):
        if not p or y < 0 or y >= len(p):
            continue
        calibrated = apply_temperature_to_probs(p, temperature)
        total += -math.log(max(calibrated[y], EPS))
    return total / len(probs)


def binary_nll(
    probabilities: Sequence[float],
    labels: Sequence[bool],
    temperature: float,
) -> float:
    """二项对数似然（标定 P(正确) 时用）。

    NLL(T) = -mean[ y·log q' + (1-y)·log(1-q') ]

    `probabilities` 必须是「P(正确)」这类二元事件的概率。
    """
    if not probabilities:
        return 0.0
    total = 0.0
    for p, ok in zip(probabilities, labels, strict=False):
        q = apply_temperature(p, temperature)
        y = 1.0 if ok else 0.0
        q = min(max(q, EPS), 1 - EPS)
        total += -(y * math.log(q) + (1 - y) * math.log(1 - q))
    return total / len(probabilities)


# ------------------------------------------------------------------
# 温度拟合
# ------------------------------------------------------------------


def _golden_section(
    f: Any,
    lo: float,
    hi: float,
    iterations: int = 40,
) -> tuple[float, float]:
    """黄金分割搜索最小值（目标函数单峰时有效）。"""
    phi = (math.sqrt(5) - 1) / 2
    a, b = lo, hi
    c1 = b - phi * (b - a)
    d1 = a + phi * (b - a)
    f1 = f(c1)
    f2 = f(d1)
    for _ in range(iterations):
        if f1 < f2:
            b, d1, f2 = d1, c1, f1
            c1 = b - phi * (b - a)
            f1 = f(c1)
        else:
            a, c1, f1 = c1, d1, f2
            d1 = a + phi * (b - a)
            f2 = f(d1)
    return (a + b) / 2, min(f1, f2)


def fit_temperature(
    probs: Sequence[Sequence[float]],
    labels: Sequence[int],
    *,
    temp_min: float = TEMP_MIN,
    temp_max: float = TEMP_MAX,
    steps: int = TEMP_STEPS,
) -> CalibrationParams:
    """拟合最优温度（多类别路径 —— DR-Screen 的主场景）。

    输入：每个样本的**类别概率**与**真值类别**。
    输出：标定参数 `temperature`。

    **只改置信度，不改预测** —— `apply_temperature_to_probs` 保证
    argmax 不变。这一点必须成立，否则标定会悄悄改变临床结论。

    约束：T ∈ [temp_min, temp_max]。温度太小会让置信度饱和到 0/1，
    过大则退化成均匀分布 —— 都要避免。
    """
    n = len(probs)
    if n == 0:
        return CalibrationParams(
            temperature=1.0,
            method="identity",
            n_samples=0,
            notes=["无样本，保持原温度"],
        )
    if len(labels) != n:
        raise ValueError("probs 与 labels 长度不一致")

    best_t = 1.0
    best_loss = multiclass_nll(probs, labels, 1.0)
    loss_at_one = best_loss

    # 粗搜
    step = (temp_max - temp_min) / max(1, steps - 1)
    for i in range(steps):
        t = temp_min + i * step
        loss = multiclass_nll(probs, labels, t)
        if loss < best_loss:
            best_loss = loss
            best_t = t

    # 细化
    lo = max(temp_min, best_t - step)
    hi = min(temp_max, best_t + step)
    refined, refined_loss = _golden_section(lambda t: multiclass_nll(probs, labels, t), lo, hi)
    if refined_loss < best_loss:
        best_t = refined
        best_loss = refined_loss

    # **改进太小就保持 T=1**。
    #
    # NLL 在某些区域是平的（比如模型本来就分得很开、标签也一致时，
    # T→0 与 T=1 的损失差别可以忽略）。这时优化器会把 T 推到边界，
    # 产生一个「饱和」的模型 —— 置信度全部贴近 0 或 1，
    # 实际信息量却没增加，纯属噪声放大。
    #
    # 阈值 1e-4 意味着：损失改善不到 0.0001 就认为「不需要标定」。
    if loss_at_one - best_loss < MIN_IMPROVEMENT:
        best_t = 1.0
        best_loss = loss_at_one

    confs, correct = _confidence_and_correctness(probs, labels)
    ece_before = expected_calibration_error(confs, correct)
    calibrated = [apply_temperature_to_probs(p, best_t) for p in probs]
    cal_confs, cal_correct = _confidence_and_correctness(calibrated, labels)
    ece_after = expected_calibration_error(cal_confs, cal_correct)

    notes: list[str] = []
    if best_t > 1.05:
        notes.append(f"温度 {best_t:.3f} > 1：模型过度自信，标定后置信度更保守")
    elif best_t < 0.95:
        notes.append(f"温度 {best_t:.3f} < 1：模型过度保守，标定后置信度更激进")
    else:
        notes.append("温度接近 1，原模型置信度基本可用")
    if ece_after > ece_before + 1e-9:
        notes.append("标定后 ECE 未改善，建议检查数据或改用其他标定方法")
    if n < 50:
        notes.append(f"样本量仅 {n}，标定结果不稳定，仅供参考")
    notes.append("标定基于被复核病例，存在选择偏差，非全人群校准")

    return CalibrationParams(
        temperature=best_t,
        method="temperature_scaling",
        n_samples=n,
        ece_before=ece_before,
        ece_after=ece_after,
        notes=notes,
    )


def fit_temperature_binary(
    probabilities: Sequence[float],
    labels: Sequence[bool],
    *,
    temp_min: float = TEMP_MIN,
    temp_max: float = TEMP_MAX,
    steps: int = TEMP_STEPS,
) -> CalibrationParams:
    """拟合最优温度（二分类 P(正确) 路径）。

    输入的 `probabilities` 必须是「P(该结论正确)」这类二元事件的概率。
    不要把「模型对预测类别的确信度」传进来 —— 见模块文档的说明。
    """
    n = len(probabilities)
    if n == 0:
        return CalibrationParams(
            temperature=1.0,
            method="identity",
            n_samples=0,
            notes=["无样本，保持原温度"],
        )
    if len(labels) != n:
        raise ValueError("probabilities 与 labels 长度不一致")

    best_t = 1.0
    best_loss = binary_nll(probabilities, labels, 1.0)
    loss_at_one = best_loss

    step = (temp_max - temp_min) / max(1, steps - 1)
    for i in range(steps):
        t = temp_min + i * step
        loss = binary_nll(probabilities, labels, t)
        if loss < best_loss:
            best_loss = loss
            best_t = t

    lo = max(temp_min, best_t - step)
    hi = min(temp_max, best_t + step)
    refined, refined_loss = _golden_section(lambda t: binary_nll(probabilities, labels, t), lo, hi)
    if refined_loss < best_loss:
        best_t = refined
        best_loss = refined_loss

    # 改进太小就保持 T=1（同多类别路径的理由）
    if loss_at_one - best_loss < MIN_IMPROVEMENT:
        best_t = 1.0
        best_loss = loss_at_one

    ece_before = expected_calibration_error(list(probabilities), list(labels))
    calibrated = [apply_temperature(p, best_t) for p in probabilities]
    ece_after = expected_calibration_error(calibrated, list(labels))

    notes: list[str] = []
    if best_t > 1.05:
        notes.append(f"温度 {best_t:.3f} > 1：过度自信，标定后更保守")
    elif best_t < 0.95:
        notes.append(f"温度 {best_t:.3f} < 1：过度保守，标定后更激进")
    else:
        notes.append("温度接近 1，原置信度基本可用")
    if n < 50:
        notes.append(f"样本量仅 {n}，标定结果不稳定，仅供参考")

    return CalibrationParams(
        temperature=best_t,
        method="temperature_scaling_binary",
        n_samples=n,
        ece_before=ece_before,
        ece_after=ece_after,
        notes=notes,
    )


def _confidence_and_correctness(
    probs: Sequence[Sequence[float]],
    labels: Sequence[int],
) -> tuple[list[float], list[bool]]:
    """从类别概率里提取「置信度 + 是否预测正确」。

    这是 ECE / 可靠性曲线的输入：置信度取预测类别的概率，
    正确性取「预测类别 == 真值类别」。
    """
    confs: list[float] = []
    correct: list[bool] = []
    for p, y in zip(probs, labels, strict=False):
        if not p:
            continue
        pred = max(range(len(p)), key=lambda i: p[i])
        confs.append(float(p[pred]))
        correct.append(pred == y)
    return confs, correct


# ------------------------------------------------------------------
# 报告
# ------------------------------------------------------------------


def calibration_report(
    probs: Sequence[Sequence[float]],
    labels: Sequence[int],
    *,
    temperature: float | None = None,
    n_bins: int = 10,
) -> dict[str, Any]:
    """完整的校准报告：标定前后的对比 + 可靠性曲线。

    `temperature=None` 时先自动拟合一个最优温度再报告。
    """
    if not probs:
        return {"n": 0, "notes": ["无可评测样本"]}

    if temperature is None:
        params = fit_temperature(probs, labels)
    else:
        params = CalibrationParams(
            temperature=temperature,
            method="given",
            n_samples=len(probs),
        )

    calibrated = [apply_temperature_to_probs(p, params.temperature) for p in probs]
    confs, correct = _confidence_and_correctness(probs, labels)
    cal_confs, _ = _confidence_and_correctness(calibrated, labels)

    params.ece_before = expected_calibration_error(confs, correct)
    params.ece_after = expected_calibration_error(cal_confs, correct)

    return {
        "n": len(probs),
        "params": params.to_dict(),
        "before": {
            "ece": params.ece_before,
            "mce": maximum_calibration_error(confs, correct),
            "brier": brier_score(confs, correct),
            "avg_confidence": round(sum(confs) / len(confs), 4),
            "accuracy": round(sum(correct) / len(correct), 4),
            "reliability": [b.to_dict() for b in reliability_curve(confs, correct, n_bins)],
        },
        "after": {
            "ece": params.ece_after,
            "mce": maximum_calibration_error(cal_confs, correct),
            "brier": brier_score(cal_confs, correct),
            "avg_confidence": round(sum(cal_confs) / len(cal_confs), 4),
            "accuracy": round(sum(correct) / len(correct), 4),
            "reliability": [b.to_dict() for b in reliability_curve(cal_confs, correct, n_bins)],
        },
        "notes": params.notes,
    }


# ------------------------------------------------------------------
# 从真实复核数据构造标定数据集
# ------------------------------------------------------------------


def build_calibration_dataset(
    db: Any,
    *,
    since_days: int | None = None,
) -> tuple[list[list[float]], list[int]]:
    """从医师复核记录构造标定数据集（多类别路径）。

    返回 `(probs, labels)`：
    - `probs[i]` —— 该次推理输出的**分级概率**（5 类）
    - `labels[i]` —— 医师最终判定的分级（真值类别）

    标签来源：
    - `ADOPT` —— 医师采纳，用 `ai_grade` 作为真值
    - `MODIFY` —— 医师改了分级，用 `final_grade` 作为真值
    - `REJECT` / `ESCALATE` —— 排除（不构成「对错」样本）

    置信度取该检查单**推理结果**里较重眼的 `grade_probabilities`
    （双眼以较重眼为准，与推理端点一致）。

    ## 诚实边界

    只有**被复核过**的病例才有标签。复核本身不是随机抽样
    （低置信度、冲突病例更容易被复核），所以这个数据集**存在选择偏差** ——
    标定出来的温度反映的是「被复核人群」的校准，不是全人群。

    这个偏差的方向通常是：复核人群里「高置信度」的样本更少，
    导致标定出的 T 偏大（更保守）。用于临床时应当：
    1. 在尽可能大的复核样本上标定；
    2. 标定后**重新评估** ECE，并保留标定前后的对比；
    3. 在模型版本变更时**重新标定**（分布变了，旧温度失效）。
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from app.models.entities import ExamOrder, ReviewAction, ReviewRecord

    stmt = select(ReviewRecord)
    if since_days is not None:
        since = datetime.now(UTC) - timedelta(days=since_days)
        stmt = stmt.where(ReviewRecord.created_at >= since)
    reviews = list(db.execute(stmt).scalars())

    if not reviews:
        return [], []

    order_ids = {r.order_id for r in reviews}
    orders = {
        o.id: o for o in db.execute(select(ExamOrder).where(ExamOrder.id.in_(order_ids))).scalars()
    }

    probs: list[list[float]] = []
    labels: list[int] = []
    for review in reviews:
        order = orders.get(review.order_id)
        if order is None:
            continue
        findings = order.findings
        if not findings:
            continue
        # 双眼以较重眼为准（FR-4-06）
        worst = max(findings, key=lambda f: (f.dr_grade, f.confidence))
        grade_probs = worst.grade_probabilities
        if not grade_probs:
            continue

        if review.action == ReviewAction.ADOPT:
            label = review.ai_grade
        elif review.action == ReviewAction.MODIFY:
            label = review.final_grade
        else:
            # REJECT / ESCALATE 不构成对错样本
            continue

        if label is None or label < 0 or label >= len(grade_probs):
            continue

        probs.append([float(x) for x in grade_probs])
        labels.append(int(label))

    return probs, labels
