"""质控与运营看板的测试（PRD §7.10 / FR-9-01 ~ FR-9-05）。

这一层覆盖**人机一致性监控、模型漂移告警、漏诊复盘**三块，
它们是 SaMD 上市后持续运行的监管依据：

- FR-9-01 人机一致性（修改率 / 采纳率 / 升级率 / 加权 Kappa）
- FR-9-02 模型漂移告警（PSI > 0.25 或修改率突增 30%）
- FR-9-03 漏诊复盘样本池
- FR-9-05 效能指标

这些计算以前**完全没有测试**，而它们全是"数字算错了也没人知道"的
统计逻辑 —— 恰恰是最需要测试的一类代码。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.models.entities import (
    DeviationSample,
    ExamOrder,
    ExamStatus,
    InferenceResult,
    Patient,
    QualityMetric,
    ReviewAction,
    ReviewRecord,
)


@pytest.fixture()
def org_id() -> str:
    return "HOSP-Q"


@pytest.fixture()
def patient(db) -> Patient:
    p = Patient(empi_hash="empi-quality-1", name_enc="x", org_id="HOSP-Q")
    db.add(p)
    db.flush()
    return p


def _order(db, patient: Patient, *, order_no: str = "ORD-Q-1", org: str = "HOSP-Q"):
    o = ExamOrder(order_no=order_no, patient_id=patient.id, org_id=org)
    db.add(o)
    db.flush()
    return o


def _review(
    db,
    order: ExamOrder,
    *,
    action: ReviewAction = ReviewAction.ADOPT,
    ai_grade: int | None = 2,
    final_grade: int | None = 2,
    created_at: datetime | None = None,
):
    r = ReviewRecord(
        order_id=order.id,
        reviewer_id="rev-1",
        action=action,
        ai_grade=ai_grade,
        final_grade=final_grade,
        created_at=created_at or datetime.now(UTC),
    )
    db.add(r)
    db.flush()
    return r


# ------------------------------------------------------------------
# PSI
# ------------------------------------------------------------------


class TestPopulationStabilityIndex:
    """PSI（FR-9-02）。"""

    def test_identical_distributions_gives_zero(self):
        from app.quality.service import population_stability_index

        dist = [0.3, 0.2, 0.25, 0.15, 0.10]
        assert population_stability_index(dist, dist) == 0.0

    def test_large_shift_gives_large_psi(self):
        from app.quality.service import population_stability_index

        expected = [0.30, 0.20, 0.25, 0.15, 0.10]
        actual = [0.02, 0.03, 0.05, 0.10, 0.80]
        assert population_stability_index(expected, actual) > 0.25

    def test_small_shift_below_threshold(self):
        from app.quality.service import population_stability_index

        expected = [0.30, 0.20, 0.25, 0.15, 0.10]
        actual = [0.31, 0.21, 0.24, 0.14, 0.10]
        assert population_stability_index(expected, actual) < 0.25

    def test_zero_bucket_does_not_divide_by_zero(self):
        """基线分布里某个分桶为 0 时不能崩。"""
        from app.quality.service import population_stability_index

        assert population_stability_index([0.0, 0.0, 1.0], [0.0, 0.0, 1.0]) == 0.0
        psi = population_stability_index([0.0, 0.0, 1.0], [0.5, 0.5, 0.0])
        assert psi > 0

    def test_empty_input_is_safe(self):
        from app.quality.service import population_stability_index

        assert population_stability_index([], []) == 0.0


# ------------------------------------------------------------------
# 一致性指标（FR-9-01）
# ------------------------------------------------------------------


class TestConsistencyMetrics:
    def test_empty_database_returns_zeroes(self, db):
        from app.quality.service import consistency_metrics

        m = consistency_metrics(db)
        assert m["total_reviews"] == 0
        assert m["modify_rate"] == 0.0
        assert m["adoption_rate"] == 0.0
        assert m["escalation_rate"] == 0.0
        assert m["kappa"] is None

    def test_rates_computed_from_actions(self, db, patient):
        from app.quality.service import consistency_metrics

        o = _order(db, patient)
        _review(db, o, action=ReviewAction.ADOPT)
        _review(db, o, action=ReviewAction.MODIFY, final_grade=3)
        _review(db, o, action=ReviewAction.MODIFY, final_grade=4)
        _review(db, o, action=ReviewAction.REJECT)

        m = consistency_metrics(db)
        assert m["total_reviews"] == 4
        assert m["modify_rate"] == 0.5
        assert m["adoption_rate"] == 0.25
        # 升级率含 reject
        assert m["escalation_rate"] == 0.25

    def test_grade_delta_histogram(self, db, patient):
        from app.quality.service import consistency_metrics

        o = _order(db, patient)
        _review(db, o, action=ReviewAction.MODIFY, ai_grade=2, final_grade=3)
        _review(db, o, action=ReviewAction.MODIFY, ai_grade=2, final_grade=4)
        _review(db, o, action=ReviewAction.MODIFY, ai_grade=2, final_grade=2)

        m = consistency_metrics(db)
        assert m["grade_delta_histogram"]["1"] == 1
        assert m["grade_delta_histogram"]["2"] == 1
        assert m["grade_delta_histogram"]["0"] == 1
        assert m["up_grade_count"] == 2
        assert m["down_grade_count"] == 0

    def test_down_grade_counted(self, db, patient):
        from app.quality.service import consistency_metrics

        o = _order(db, patient)
        _review(db, o, action=ReviewAction.MODIFY, ai_grade=4, final_grade=2)
        m = consistency_metrics(db)
        assert m["down_grade_count"] == 1
        assert m["up_grade_count"] == 0

    def test_records_without_grades_skipped_in_histogram(self, db, patient):
        """没有分级信息的记录不该污染直方图。"""
        from app.quality.service import consistency_metrics

        o = _order(db, patient)
        _review(db, o, action=ReviewAction.REJECT, ai_grade=None, final_grade=None)
        m = consistency_metrics(db)
        assert m["total_reviews"] == 1
        assert m["grade_delta_histogram"] == {}

    def test_org_filter_excludes_other_orgs(self, db, patient):
        from app.quality.service import consistency_metrics

        o1 = _order(db, patient, order_no="ORD-Q-A", org="HOSP-Q")
        o2 = _order(db, patient, order_no="ORD-Q-B", org="HOSP-OTHER")
        _review(db, o1)
        _review(db, o2)

        assert consistency_metrics(db)["total_reviews"] == 2
        assert consistency_metrics(db, org_id="HOSP-Q")["total_reviews"] == 1

    def test_since_days_filters_old_records(self, db, patient):
        from app.quality.service import consistency_metrics

        o = _order(db, patient)
        _review(db, o, action=ReviewAction.ADOPT)
        old = datetime.now(UTC) - timedelta(days=90)
        _review(db, o, action=ReviewAction.ADOPT, created_at=old)

        # 默认窗口 30 天：90 天前那条不计入
        assert consistency_metrics(db)["total_reviews"] == 1
        # 放大窗口后才计入
        assert consistency_metrics(db, since_days=120)["total_reviews"] == 2

    def test_model_version_filter(self, db, patient):
        """按模型版本过滤：只统计该版本推理结果对应的复核。"""
        from app.quality.service import consistency_metrics

        o = _order(db, patient)
        db.add(
            InferenceResult(
                order_id=o.id,
                image_id="img-1",
                model_version="m-new",
                kb_version="KB-1",
                dr_grade=2,
            )
        )
        db.flush()
        _review(db, o)

        assert consistency_metrics(db, model_version="m-new")["total_reviews"] == 1
        assert consistency_metrics(db, model_version="m-old")["total_reviews"] == 0


class TestWeightedKappa:
    def test_none_when_no_records(self):
        from app.quality.service import weighted_kappa

        assert weighted_kappa([]) is None

    def test_perfect_agreement_is_one(self, db, patient):
        """完全一致时 Kappa = 1。

        注意：AI 分级分布**必须有多个等级**。若所有 AI 分级相同，
        期望一致率 p_e = 1，Kappa 在数学上未定义 —— 返回 None
        （见下面的 `test_single_grade_distribution_returns_none`）。
        """
        from app.quality.service import weighted_kappa

        o = _order(db, patient)
        rows = [
            _review(db, o, ai_grade=2, final_grade=2),
            _review(db, o, ai_grade=2, final_grade=2),
            _review(db, o, ai_grade=3, final_grade=3),
            _review(db, o, ai_grade=3, final_grade=3),
        ]
        assert weighted_kappa(rows) == 1.0

    def test_complete_disagreement_is_low(self, db, patient):
        from app.quality.service import weighted_kappa

        o = _order(db, patient)
        rows = [
            _review(db, o, ai_grade=0, final_grade=4),
            _review(db, o, ai_grade=4, final_grade=0),
        ]
        assert weighted_kappa(rows) < 0.0

    def test_single_grade_distribution_returns_none(self, db, patient):
        """所有 AI 分级都一样时期望一致率无法定义 -> None。"""
        from app.quality.service import weighted_kappa

        o = _order(db, patient)
        rows = [_review(db, o, ai_grade=0, final_grade=0) for _ in range(3)]
        assert weighted_kappa(rows) is None


# ------------------------------------------------------------------
# 漂移告警（FR-9-02）
# ------------------------------------------------------------------


class TestComputeDriftAlerts:
    def test_no_data_no_alerts(self, db):
        from app.quality.service import compute_drift_alerts

        assert compute_drift_alerts(db) == []

    def test_modify_rate_alert_present_when_reviews_exist(self, db, patient):
        from app.quality.service import compute_drift_alerts

        o = _order(db, patient)
        _review(db, o, action=ReviewAction.MODIFY, final_grade=3)
        alerts = compute_drift_alerts(db)
        assert any(a["metric"] == "modify_rate" for a in alerts)

    def test_baseline_window_excludes_recent_window(self, db, patient):
        """基线窗口必须**不含**近期数据。

        早先的实现里基线区间包含了近期窗口，修改率被稀释，
        漂移告警几乎不会触发 —— 这是个"静默失效"的统计 bug。
        """
        from app.quality.service import compute_drift_alerts

        o = _order(db, patient)
        # 近期全是 MODIFY
        for _ in range(5):
            _review(db, o, action=ReviewAction.MODIFY, final_grade=3)
        # 基线期（30 天前）全是 ADOPT
        base_time = datetime.now(UTC) - timedelta(days=20)
        for _ in range(5):
            _review(db, o, action=ReviewAction.ADOPT, created_at=base_time)

        alerts = compute_drift_alerts(db, since_days=14)
        alert = next(a for a in alerts if a["metric"] == "modify_rate")
        assert alert["value"] == 1.0, "近期修改率应为 100%"
        assert alert["detail"]["baseline_rate"] == 0.0, "基线修改率应为 0"
        assert alert["triggered"] is True, "修改率突增应触发告警"

    def test_no_alert_when_rate_stable(self, db, patient):
        from app.quality.service import compute_drift_alerts

        o = _order(db, patient)
        for _ in range(4):
            _review(db, o, action=ReviewAction.MODIFY, final_grade=3)
        base_time = datetime.now(UTC) - timedelta(days=20)
        for _ in range(4):
            _review(db, o, action=ReviewAction.MODIFY, final_grade=3, created_at=base_time)

        alerts = compute_drift_alerts(db, since_days=14)
        alert = next(a for a in alerts if a["metric"] == "modify_rate")
        assert alert["triggered"] is False

    def test_drift_alert_not_masked_by_diluted_baseline(self, db, patient):
        """回归：基线窗口包含近期数据会**掩盖**漂移。

        场景：近期修改率 60%（3/5），基线期 0%（全 ADOPT）。
        真实 spike = 0.6，应触发。

        旧实现里基线窗口把近期数据也算进去 -> 基线 = 3/10 = 0.3，
        spike = 0.3，而判定是 `spike > 0.30` —— 恰好**不**大于，
        告警被完全吞掉。
        """
        from app.quality.service import compute_drift_alerts

        o = _order(db, patient)
        for i in range(5):
            _review(
                db,
                o,
                action=ReviewAction.MODIFY if i < 3 else ReviewAction.ADOPT,
                final_grade=3 if i < 3 else 2,
            )
        base_time = datetime.now(UTC) - timedelta(days=20)
        for _ in range(5):
            _review(db, o, action=ReviewAction.ADOPT, final_grade=2, created_at=base_time)

        alerts = compute_drift_alerts(db, since_days=14)
        alert = next(a for a in alerts if a["metric"] == "modify_rate")
        assert alert["value"] == 0.6
        assert alert["detail"]["baseline_rate"] == 0.0
        assert alert["detail"]["delta"] == 0.6
        assert alert["triggered"] is True, "真实的 60% 修改率突增必须触发告警"

    def test_psi_alert_on_distribution_shift(self, db, patient):
        """分级分布严重偏离基线时应触发 PSI 告警。"""
        from app.quality.service import compute_drift_alerts

        o = _order(db, patient)
        # 绝大多数是 4 级（基线里 4 级只占 10%）
        for _ in range(20):
            db.add(
                InferenceResult(
                    order_id=o.id,
                    image_id="img",
                    model_version="m-1",
                    kb_version="KB-1",
                    dr_grade=4,
                )
            )
        db.flush()

        alerts = compute_drift_alerts(db)
        alert = next(a for a in alerts if a["metric"] == "grade_distribution_psi")
        assert alert["value"] > 0.25
        assert alert["triggered"] is True

    def test_psi_not_triggered_on_expected_distribution(self, db, patient):
        from app.quality.service import compute_drift_alerts

        o = _order(db, patient)
        for grade, n in [(0, 30), (1, 20), (2, 25), (3, 15), (4, 10)]:
            for _ in range(n):
                db.add(
                    InferenceResult(
                        order_id=o.id,
                        image_id="img",
                        model_version="m-1",
                        kb_version="KB-1",
                        dr_grade=grade,
                    )
                )
        db.flush()

        alerts = compute_drift_alerts(db)
        alert = next(a for a in alerts if a["metric"] == "grade_distribution_psi")
        assert alert["triggered"] is False


# ------------------------------------------------------------------
# 漏诊复盘（FR-9-03）
# ------------------------------------------------------------------


class TestHighValueSamples:
    def test_only_high_value_returned(self, db, patient):
        from app.quality.service import high_value_samples

        o = _order(db, patient)
        db.add(
            DeviationSample(
                order_id=o.id, ai_grade=1, final_grade=4, delta=3, direction="up", high_value=True
            )
        )
        db.add(
            DeviationSample(
                order_id=o.id,
                ai_grade=4,
                final_grade=1,
                delta=-3,
                direction="down",
                high_value=False,
            )
        )
        db.flush()

        samples = high_value_samples(db)
        assert len(samples) == 1
        assert samples[0].final_grade == 4

    def test_limit_respected(self, db, patient):
        from app.quality.service import high_value_samples

        o = _order(db, patient)
        for _i in range(5):
            db.add(
                DeviationSample(
                    order_id=o.id,
                    ai_grade=1,
                    final_grade=4,
                    delta=3,
                    direction="up",
                    high_value=True,
                )
            )
        db.flush()
        assert len(high_value_samples(db, limit=2)) == 2


# ------------------------------------------------------------------
# 指标记录与效能（FR-9-05）
# ------------------------------------------------------------------


class TestRecordMetric:
    def test_records_metric(self, db):
        from app.quality.service import record_metric

        m = record_metric(db, metric="psi", value=0.31, scope="org", scope_value="H1")
        assert m.id
        assert m.metric == "psi"
        assert m.value == 0.31
        assert m.scope == "org"
        assert m.scope_value == "H1"

    def test_detail_defaults_to_empty_dict(self, db):
        from app.quality.service import record_metric

        m = record_metric(db, metric="x", value=1.0)
        assert m.detail == {}


class TestOperationalMetrics:
    def test_empty_database(self, db):
        from app.quality.service import operational_metrics

        m = operational_metrics(db)
        assert m["total_orders"] == 0
        assert m["reject_rate"] == 0.0
        assert m["avg_latency_ms"] == 0.0
        assert m["p95_latency_ms"] == 0

    def test_reject_rate_computed(self, db, patient):
        from app.quality.service import operational_metrics

        _order(db, patient, order_no="ORD-Q-R1")
        o = _order(db, patient, order_no="ORD-Q-R2")
        o.status = ExamStatus.REJECTED
        db.flush()

        m = operational_metrics(db)
        assert m["total_orders"] == 2
        assert m["reject_rate"] == 0.5

    def test_latency_stats(self, db, patient):
        from app.quality.service import operational_metrics

        o = _order(db, patient)
        for ms in (100, 200, 300, 400):
            db.add(
                InferenceResult(
                    order_id=o.id,
                    image_id="img",
                    model_version="m-1",
                    kb_version="KB-1",
                    dr_grade=2,
                    latency_ms=ms,
                )
            )
        db.flush()

        m = operational_metrics(db)
        assert m["avg_latency_ms"] == 250.0
        assert m["p95_latency_ms"] > 0


# ------------------------------------------------------------------
# 指标落库查询
# ------------------------------------------------------------------


class TestQualityMetricPersistence:
    def test_metrics_queryable(self, db):
        from sqlalchemy import select

        from app.quality.service import record_metric

        record_metric(db, metric="kappa", value=0.8)
        record_metric(db, metric="psi", value=0.1)
        db.flush()

        rows = db.execute(select(QualityMetric)).scalars().all()
        assert len(rows) == 2
        assert {r.metric for r in rows} == {"kappa", "psi"}
