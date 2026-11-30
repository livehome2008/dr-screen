"""置信度校准的单元测试（PRD §8 第 8 项）。

覆盖：
- ECE / MCE / Brier 三个度量
- 可靠性曲线
- 多类别温度标定（DR-Screen 主场景）
- 二分类 P(正确) 温度标定
- 用**真实复核数据**做标定的链路

## 两条必须锁住的不变量

1. **标定不改变预测** —— `apply_temperature_to_probs` 不改 argmax。
   否则标定会悄悄改变临床结论，这是最严重的失败模式。
2. **温度方向正确** —— 过度自信 -> T>1；欠自信 -> T<1。
   早先的实现把「模型置信度」误当「P(正确)」，
   导致温度方向反转，这条测试就是为了防止回归。
"""

from __future__ import annotations

import math

import pytest

from app.registry.calibration import (
    MIN_IMPROVEMENT,
    TEMP_MAX,
    TEMP_MIN,
    CalibrationParams,
    apply_temperature,
    apply_temperature_to_probs,
    binary_nll,
    brier_score,
    calibration_report,
    expected_calibration_error,
    fit_temperature,
    fit_temperature_binary,
    maximum_calibration_error,
    multiclass_nll,
    probabilities_to_logits,
    reliability_curve,
)

# ------------------------------------------------------------------
# ECE / MCE / Brier
# ------------------------------------------------------------------


class TestExpectedCalibrationError:
    def test_perfectly_calibrated_gives_zero(self):
        # 10 个样本说 0.8，其中 8 个对 -> 分箱内置信度 == 准确率
        confs = [0.8] * 10
        correct = [True] * 8 + [False] * 2
        assert expected_calibration_error(confs, correct) == 0.0

    def test_overconfident_gives_positive(self):
        confs = [0.9] * 10
        correct = [True] * 5 + [False] * 5
        assert expected_calibration_error(confs, correct) > 0

    def test_empty_gives_zero(self):
        assert expected_calibration_error([], []) == 0.0

    def test_confidence_one_is_clamped_to_last_bin(self):
        """confidence=1.0 不能索引越界。"""
        ece = expected_calibration_error([1.0, 1.0, 0.0], [True, True, False])
        assert 0.0 <= ece <= 1.0

    def test_confidence_zero_is_clamped_to_first_bin(self):
        assert expected_calibration_error([0.0, 0.0], [False, False]) == 0.0

    def test_more_bins_changes_result(self):
        """ECE 依赖分箱数 —— 文档里必须说明这个局限。

        要看出差别，样本的置信度必须**在箱边界附近连续分布**：
        如果每组的置信度都相同，拆箱不会改变各箱的加权平均，
        ECE 与分箱数无关。
        """
        confs = [0.12, 0.18, 0.28, 0.34, 0.62, 0.68, 0.78, 0.84, 0.88, 0.92]
        correct = [True, False, True, False, True, False, True, False, True, False]
        e2 = expected_calibration_error(confs, correct, n_bins=2)
        e10 = expected_calibration_error(confs, correct, n_bins=10)
        e20 = expected_calibration_error(confs, correct, n_bins=20)
        assert not (e2 == e10 == e20)

    def test_uniform_confidence_is_bin_independent(self):
        """置信度全都相同时，分箱数不影响 ECE —— 因为都在同一箱。"""
        confs = [0.5] * 10
        correct = [True] * 6 + [False] * 4
        e10 = expected_calibration_error(confs, correct, n_bins=10)
        e5 = expected_calibration_error(confs, correct, n_bins=5)
        assert e10 == e5


class TestMaximumCalibrationError:
    def test_empty_gives_zero(self):
        assert maximum_calibration_error([], []) == 0.0

    def test_worst_bin_dominates(self):
        # 一箱完全准确，一箱严重过度自信
        confs = [0.1] * 5 + [0.95] * 5
        correct = [True] * 5 + [False] * 5
        assert maximum_calibration_error(confs, correct) > 0.9

    def test_mce_at_least_ece(self):
        """MCE 按定义 >= ECE。"""
        confs = [0.3, 0.4, 0.7, 0.8, 0.85, 0.9]
        correct = [True, False, True, True, False, True]
        assert maximum_calibration_error(confs, correct) >= expected_calibration_error(
            confs, correct
        )


class TestBrierScore:
    def test_perfect_predictions_give_zero(self):
        assert brier_score([1.0, 0.0], [True, False]) == 0.0

    def test_worst_predictions_give_one(self):
        assert brier_score([0.0, 1.0], [True, False]) == 1.0

    def test_empty_gives_zero(self):
        assert brier_score([], []) == 0.0

    def test_half_confidence_is_medium(self):
        assert 0.2 < brier_score([0.5], [True]) < 0.3


# ------------------------------------------------------------------
# 可靠性曲线
# ------------------------------------------------------------------


class TestReliabilityCurve:
    def test_empty_gives_empty(self):
        assert reliability_curve([], []) == []

    def test_bins_cover_all_samples(self):
        confs = [0.05, 0.15, 0.45, 0.55, 0.85, 0.95]
        correct = [True, False, True, True, False, True]
        bins = reliability_curve(confs, correct, n_bins=10)
        assert sum(b.count for b in bins) == len(confs)

    def test_bin_to_dict_shape(self):
        d = reliability_curve([0.5] * 4, [True] * 4, n_bins=10)[0].to_dict()
        assert set(d) == {"lower", "upper", "count", "avg_confidence", "accuracy", "gap"}

    def test_accuracy_and_confidence_reflect_data(self):
        bins = reliability_curve([0.9] * 10, [True] * 3 + [False] * 7, n_bins=10)
        b = bins[0]
        assert b.count == 10
        assert b.avg_confidence == pytest.approx(0.9)
        assert b.accuracy == pytest.approx(0.3)


# ------------------------------------------------------------------
# 概率 / logits 变换
# ------------------------------------------------------------------


class TestProbabilityTransforms:
    def test_probabilities_to_logits(self):
        logits = probabilities_to_logits([0.25, 0.75])
        assert logits[0] < logits[1]
        assert logits[0] == pytest.approx(math.log(0.25))

    def test_probabilities_to_logits_handles_zero(self):
        """概率为 0 不能 log(0)。"""
        logits = probabilities_to_logits([0.0, 1.0])
        assert all(math.isfinite(x) for x in logits)

    def test_identity_temperature_returns_same_probs(self):
        probs = [0.7, 0.2, 0.1]
        assert apply_temperature_to_probs(probs, 1.0) == pytest.approx(probs)

    def test_temperature_preserves_sum(self):
        probs = [0.7, 0.2, 0.1]
        out = apply_temperature_to_probs(probs, 3.0)
        assert sum(out) == pytest.approx(1.0)

    def test_higher_temperature_flattens(self):
        probs = [0.9, 0.1]
        out = apply_temperature_to_probs(probs, 2.0)
        assert out[0] < 0.9
        assert out[1] > 0.1

    def test_lower_temperature_sharpens(self):
        probs = [0.6, 0.4]
        out = apply_temperature_to_probs(probs, 0.5)
        assert out[0] > 0.6

    def test_rejects_non_positive_temperature(self):
        with pytest.raises(ValueError):
            apply_temperature_to_probs([0.5, 0.5], 0.0)

    def test_empty_probs(self):
        assert apply_temperature_to_probs([], 2.0) == []


class TestApplyTemperatureBinary:
    def test_identity_is_noop(self):
        assert apply_temperature(0.7, 1.0) == pytest.approx(0.7)

    def test_higher_temperature_reduces_confidence(self):
        assert apply_temperature(0.9, 2.0) < 0.9

    def test_lower_temperature_makes_more_extreme(self):
        """T < 1 让概率**更极端**（离 0.5 更远）。

        注意方向：温度不是「往 1 推」，而是**离 0.5 更远** ——
        q=0.4 在 T=0.5 时变 0.3077（更小的值），
        q=0.9 在 T=0.5 时变 0.9878（更大的值）。
        0.5 本身是任何温度下的不动点。
        """
        assert apply_temperature(0.4, 0.5) < 0.4
        assert apply_temperature(0.9, 0.5) > 0.9

    def test_higher_temperature_makes_closer_to_half(self):
        """T > 1 把概率拉向 0.5 —— 这就是「压低过度自信」。"""
        assert apply_temperature(0.9, 2.0) < 0.9
        assert apply_temperature(0.9, 2.0) > 0.5
        assert apply_temperature(0.2, 2.0) > 0.2
        assert apply_temperature(0.2, 2.0) < 0.5

    def test_half_confidence_is_a_fixed_point(self):
        """0.5 在任何温度下都是不动点 —— 温度只改变「偏离 0.5 的程度」。"""
        for t in (0.5, 1.0, 2.0, 10.0):
            assert apply_temperature(0.5, t) == pytest.approx(0.5)

    def test_monotonic_in_confidence(self):
        """单调性是「不改变预测」的前提 —— 必须锁住。"""
        for t in (0.5, 1.0, 2.0):
            vals = [apply_temperature(c, t) for c in (0.1, 0.3, 0.5, 0.7, 0.9)]
            assert vals == sorted(vals), f"温度 {t} 下不是单调递增"

    def test_preserves_ordering_of_samples(self):
        out = [apply_temperature(c, 2.5) for c in (0.2, 0.5, 0.8)]
        assert out[0] < out[1] < out[2]

    def test_confidence_zero_stays_finite(self):
        assert math.isfinite(apply_temperature(0.0, 2.0))

    def test_confidence_one_stays_finite(self):
        assert math.isfinite(apply_temperature(1.0, 2.0))

    def test_rejects_non_positive_temperature(self):
        with pytest.raises(ValueError):
            apply_temperature(0.5, 0.0)
        with pytest.raises(ValueError):
            apply_temperature(0.5, -1.0)


# ------------------------------------------------------------------
# 目标函数
# ------------------------------------------------------------------


class TestObjectiveFunctions:
    def test_multiclass_nll_empty(self):
        assert multiclass_nll([], [], 1.0) == 0.0

    def test_multiclass_nll_lower_for_better_fit(self):
        probs = [[0.9, 0.1], [0.8, 0.2]]
        labels = [0, 0]
        good = multiclass_nll(probs, labels, 1.0)
        bad = multiclass_nll([[0.1, 0.9], [0.2, 0.8]], labels, 1.0)
        assert good < bad

    def test_multiclass_nll_ignores_out_of_range_labels(self):
        """标签越界不该崩（也不该污染损失）。"""
        assert math.isfinite(multiclass_nll([[0.9, 0.1]], [5], 1.0))

    def test_binary_nll_empty(self):
        assert binary_nll([], [], 1.0) == 0.0

    def test_binary_nll_lower_for_better_predictions(self):
        good = binary_nll([0.9, 0.8], [True, True], 1.0)
        bad = binary_nll([0.1, 0.2], [True, True], 1.0)
        assert good < bad

    def test_binary_nll_no_infinity_at_zero(self):
        assert math.isfinite(binary_nll([0.0], [True], 1.0))


# ------------------------------------------------------------------
# 多类别温度标定（主场景）
# ------------------------------------------------------------------


class TestFitTemperatureMulticlass:
    def test_overconfident_model_gets_temperature_above_one(self):
        """模型说 0.9 实际只有 60% 对 -> 需要 T > 1 压低。"""
        probs = [[0.9, 0.1]] * 6 + [[0.9, 0.1]] * 4
        labels = [0] * 6 + [1] * 4
        params = fit_temperature(probs, labels)
        assert params.temperature > 1.0
        assert params.method == "temperature_scaling"
        assert params.n_samples == 10

    def test_underconfident_model_gets_temperature_below_one(self):
        """模型预测对了类别但置信度太低 -> 需要 T < 1 提升。

        **这是防止回归的关键测试**：早先的实现把「模型置信度」
        误当成「P(正确)」喂进二项 NLL，温度方向会反掉 ——
        优化器一路把 T 推到上界，与标定目的正相反。

        构造要点：模型必须 **argmax 就是对的**（[0.55, 0.45] 预测类别 0），
        只是概率不够高。如果模型 argmax 预测错了（如 [0.45, 0.55]），
        那它就不是「欠自信」而是「过度自信地猜错」——
        温度标定无法翻转 argmax，此时 T>1 才是正确答案。
        """
        probs = [[0.55, 0.45]] * 9 + [[0.55, 0.45]]
        labels = [0] * 9 + [1]
        assert max(range(2), key=lambda i: probs[0][i]) == 0  # argmax 是对的
        params = fit_temperature(probs, labels)
        assert params.temperature < 1.0

    def test_confidently_wrong_model_gets_temperature_above_one(self):
        """模型 argmax 猜错且很自信 -> T > 1（把概率摊平）。

        温度标定**不能翻转预测**，只能调整置信度。
        这个用例锁住「不试图用温度去纠正系统性错误」。
        """
        probs = [[0.2, 0.8]] * 9 + [[0.2, 0.8]]
        labels = [0] * 9 + [1]
        assert max(range(2), key=lambda i: probs[0][i]) == 1  # argmax 是错的
        params = fit_temperature(probs, labels)
        assert params.temperature > 1.0

    def test_overconfident_calibration_improves_ece(self):
        probs = [[0.9, 0.1]] * 6 + [[0.9, 0.1]] * 4
        labels = [0] * 6 + [1] * 4
        params = fit_temperature(probs, labels)
        assert params.ece_after < params.ece_before

    def test_does_not_change_predictions(self):
        """**核心不变量**：温度标定不改 argmax。

        这是标定能安全上线的唯一前提 —— 标定只让置信度可信，
        不改变分级结论。
        """
        probs = [[0.7, 0.2, 0.1], [0.1, 0.8, 0.1], [0.2, 0.3, 0.5], [0.6, 0.35, 0.05]]
        labels = [0, 1, 2, 0]
        params = fit_temperature(probs, labels)
        for p in probs:
            before = max(range(len(p)), key=lambda i: p[i])
            after_probs = apply_temperature_to_probs(p, params.temperature)
            after = max(range(len(after_probs)), key=lambda i: after_probs[i])
            assert before == after, "温度标定改变了预测类别"

    def test_empty_returns_identity(self):
        params = fit_temperature([], [])
        assert params.temperature == 1.0
        assert params.n_samples == 0
        assert params.notes

    def test_mismatched_lengths_raise(self):
        with pytest.raises(ValueError):
            fit_temperature([[0.9, 0.1]], [])

    def test_small_sample_produces_warning(self):
        params = fit_temperature([[0.8, 0.2]] * 5, [0, 0, 1, 1, 0])
        assert any("样本量" in n for n in params.notes)

    def test_temperature_within_bounds(self):
        probs = [[0.9, 0.1]] * 30
        labels = [0] * 3 + [1] * 27
        params = fit_temperature(probs, labels)
        assert TEMP_MIN <= params.temperature <= TEMP_MAX

    def test_selection_bias_is_disclosed(self):
        """标定基于被复核病例，必须披露选择偏差。"""
        params = fit_temperature([[0.8, 0.2]] * 10, [0] * 5 + [1] * 5)
        assert any("选择偏差" in n for n in params.notes)

    def test_notes_explain_overconfidence(self):
        probs = [[0.9, 0.1]] * 6 + [[0.9, 0.1]] * 4
        labels = [0] * 6 + [1] * 4
        params = fit_temperature(probs, labels)
        assert any("过度自信" in n for n in params.notes)

    def test_to_dict_shape(self):
        d = fit_temperature([[0.5, 0.5]] * 4, [0, 0, 1, 1]).to_dict()
        assert set(d) == {
            "temperature",
            "method",
            "n_samples",
            "ece_before",
            "ece_after",
            "notes",
        }


class TestTemperatureStaysInSaneRange:
    def test_no_saturation_to_certainty(self):
        """温度不能把置信度推到 1.0 —— 那会让模型丧失表达不确定的能力。"""
        probs = [[0.9, 0.1]] * 6 + [[0.9, 0.1]] * 4
        labels = [0] * 6 + [1] * 4
        params = fit_temperature(probs, labels)
        out = apply_temperature_to_probs([0.9, 0.1], params.temperature)
        assert out[0] < 1.0
        assert out[0] > 0.5

    def test_min_improvement_threshold_is_positive(self):
        assert MIN_IMPROVEMENT > 0


# ------------------------------------------------------------------
# 二分类温度标定
# ------------------------------------------------------------------


class TestFitTemperatureBinary:
    def test_overconfident_gets_temperature_above_one(self):
        probs = [0.9] * 6 + [0.9] * 4
        labels = [True] * 6 + [False] * 4
        params = fit_temperature_binary(probs, labels)
        assert params.temperature > 1.0
        assert params.method == "temperature_scaling_binary"

    def test_underconfident_probability_moves_toward_half(self):
        """P(正确)=0.2 但实际 90% 对 -> 最优 T > 1，把概率往 0.5 拉。

        ## 温度标定的固有局限（必须如实理解）

        温度家族是 `q' = sigmoid(logit(q)/T)` —— 它**只能把概率往 0.5 拉**
        （T>1）或沿原方向推得更极端（T<1）。它**无法**把 0.2 直接变成 0.9。

        要做那种「重新映射」，需要 Platt scaling 或 isotonic regression。
        温度标定的价值不在于修正任意偏差，而在于
        **消除「过度自信」这一类最危险、也最普遍的偏差**。

        所以这里的正确期望是 T > 1（往 0.5 靠，ECE 改善），
        而不是 T < 1（那会把它推得更低，更糟）。
        """
        probs = [0.2] * 9 + [0.2]
        labels = [True] * 9 + [False]
        params = fit_temperature_binary(probs, labels)
        assert params.temperature > 1.0
        assert params.ece_after < params.ece_before

    def test_cannot_exceed_half_without_leaving_family(self):
        """温度标定不改变概率的「半轴」属性。

        这是数学性质：sigmoid(logit(q)/T) 在 q<0.5 时永远 < 0.5
        （T>0），q>0.5 时永远 > 0.5。温度只改变距离 0.5 的远近。
        """
        for t in (0.5, 1.0, 2.0, 10.0):
            assert apply_temperature(0.2, t) < 0.5
            assert apply_temperature(0.8, t) > 0.5

    def test_empty_returns_identity(self):
        params = fit_temperature_binary([], [])
        assert params.temperature == 1.0

    def test_mismatched_lengths_raise(self):
        with pytest.raises(ValueError):
            fit_temperature_binary([0.5], [])


# ------------------------------------------------------------------
# 报告
# ------------------------------------------------------------------


class TestCalibrationReport:
    def test_empty_gives_no_samples(self):
        assert calibration_report([], [])["n"] == 0

    def test_report_has_before_and_after(self):
        probs = [[0.9, 0.1]] * 6 + [[0.9, 0.1]] * 4
        labels = [0] * 6 + [1] * 4
        r = calibration_report(probs, labels)
        assert r["n"] == 10
        assert "before" in r and "after" in r
        assert r["before"]["ece"] > 0
        assert r["params"]["temperature"] > 1.0

    def test_given_temperature_is_respected(self):
        probs = [[0.9, 0.1]] * 5
        labels = [0, 0, 1, 1, 0]
        r = calibration_report(probs, labels, temperature=2.0)
        assert r["params"]["temperature"] == 2.0
        assert r["params"]["method"] == "given"

    def test_report_includes_reliability_curves(self):
        probs = [[0.5, 0.5]] * 10
        labels = [0] * 5 + [1] * 5
        r = calibration_report(probs, labels)
        assert "reliability" in r["before"]
        assert "reliability" in r["after"]

    def test_accuracy_unchanged_by_calibration(self):
        """标定只改置信度，准确率不变。"""
        probs = [[0.9, 0.1], [0.8, 0.2], [0.2, 0.8], [0.3, 0.7]]
        labels = [0, 1, 0, 1]
        r = calibration_report(probs, labels)
        assert r["before"]["accuracy"] == r["after"]["accuracy"]


# ------------------------------------------------------------------
# 用真实复核数据标定
# ------------------------------------------------------------------


class TestCalibrationFromReviewRecords:
    """从医师复核记录构造标定数据集。

    真实链路：模型当时给出的**分级概率** + 医师最终判定的分级
    -> 标定参数。这是 §8 第 8 项说的「用真实复核数据做温度标定」。
    """

    @pytest.fixture()
    def patient(self, db):
        from app.models.entities import Patient

        p = Patient(empi_hash="empi-calib-1", name_enc="x", org_id="HOSP-CAL")
        db.add(p)
        db.flush()
        return p

    @pytest.fixture()
    def order_with_finding(self, db, patient):
        """带推理结果的检查单 —— 标定数据集需要分级概率。"""
        from app.models.entities import InferenceResult
        from tests.test_quality import _order

        o = _order(db, patient)
        db.add(
            InferenceResult(
                order_id=o.id,
                image_id="img-calib",
                model_version="m-1",
                kb_version="KB-1",
                dr_grade=2,
                grade_probabilities=[0.05, 0.15, 0.6, 0.15, 0.05],
                confidence=0.6,
            )
        )
        db.flush()
        return o

    def test_build_dataset_from_reviews(self, db, order_with_finding):
        from app.models.entities import ReviewAction
        from app.registry.calibration import build_calibration_dataset
        from tests.test_quality import _review

        o = order_with_finding
        _review(db, o, action=ReviewAction.ADOPT, ai_grade=2, final_grade=2)
        _review(db, o, action=ReviewAction.MODIFY, ai_grade=2, final_grade=3)
        db.flush()

        probs, labels = build_calibration_dataset(db)
        assert len(probs) == len(labels)
        assert len(probs) == 2
        # 一致 -> 标签是预测的类别；修改 -> 标签是医师改成的类别
        assert labels == [2, 3]
        assert probs[0] == [0.05, 0.15, 0.6, 0.15, 0.05]

    def test_reject_reviews_excluded(self, db, order_with_finding):
        """REJECT / ESCALATE 不构成对错样本，应被排除。"""
        from app.models.entities import ReviewAction
        from app.registry.calibration import build_calibration_dataset
        from tests.test_quality import _review

        o = order_with_finding
        _review(db, o, action=ReviewAction.REJECT, ai_grade=2, final_grade=2)
        _review(db, o, action=ReviewAction.ESCALATE, ai_grade=2, final_grade=2)
        db.flush()

        assert build_calibration_dataset(db) == ([], [])

    def test_review_without_finding_is_skipped(self, db, patient):
        """没有推理结果的复核记录无法提供概率，应被跳过。"""
        from app.models.entities import ReviewAction
        from app.registry.calibration import build_calibration_dataset
        from tests.test_quality import _order, _review

        o = _order(db, patient)
        _review(db, o, action=ReviewAction.ADOPT, ai_grade=2, final_grade=2)
        db.flush()

        assert build_calibration_dataset(db) == ([], [])

    def test_no_reviews_gives_empty_dataset(self, db, order_with_finding):
        from app.registry.calibration import build_calibration_dataset

        assert build_calibration_dataset(db) == ([], [])

    def test_fit_on_review_derived_dataset(self, db, order_with_finding):
        from app.models.entities import ReviewAction
        from app.registry.calibration import build_calibration_dataset, fit_temperature
        from tests.test_quality import _review

        o = order_with_finding
        for _ in range(6):
            _review(db, o, action=ReviewAction.ADOPT, ai_grade=2, final_grade=2)
        db.flush()

        probs, labels = build_calibration_dataset(db)
        assert len(probs) == 6
        params = fit_temperature(probs, labels)
        assert params.n_samples == 6
        assert TEMP_MIN <= params.temperature <= TEMP_MAX


# ------------------------------------------------------------------
# 校准 API 端点
# ------------------------------------------------------------------


class TestCalibrationEndpoints:
    def test_calibration_report_requires_registry_role(self, client):
        r = client.get("/api/v1/registry/calibration")
        assert r.status_code in (401, 403)

    def test_calibration_report_returns_empty_without_reviews(self, client, admin_auth):
        r = client.get("/api/v1/registry/calibration", headers=admin_auth)
        assert r.status_code == 200
        body = r.json()
        assert body["n"] == 0
        assert body["notes"]

    def test_fit_calibration_404_without_reviews(self, client, admin_auth):
        r = client.post("/api/v1/registry/calibration/fit", headers=admin_auth)
        assert r.status_code == 404

    def test_calibration_endpoints_exist_in_schema(self, client):
        paths = client.get("/openapi.json").json()["paths"]
        assert "/api/v1/registry/calibration" in paths
        assert "/api/v1/registry/calibration/fit" in paths


# ------------------------------------------------------------------
# 参数对象
# ------------------------------------------------------------------


class TestCalibrationParams:
    def test_default_is_identity(self):
        p = CalibrationParams()
        assert p.temperature == 1.0
        assert p.method == "identity"

    def test_to_dict(self):
        p = CalibrationParams(temperature=1.5, method="temperature_scaling", n_samples=100)
        d = p.to_dict()
        assert d["temperature"] == 1.5
        assert d["method"] == "temperature_scaling"
        assert d["n_samples"] == 100
