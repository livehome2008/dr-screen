"""端点层补测：模型注册治理 / Prometheus 指标。

## 为什么这些端点值得测

`registry.py` 是**模型上线的唯一受控入口**（FR-10-04）。
它的业务逻辑在 `app/registry/service.py`（已 89% 覆盖），
但**端点层的职责是「谁能做什么」** —— 这部分完全没被覆盖：

- 技师能不能看已注册模型的列表？（不能 —— 响应含 `weight_uri`）
- 闸门未通过时返回 409 还是 200？（409 —— 否则调用方会以为上线成功了）
- 模型不存在时是 404 还是 500？（404）

`metrics.py` 则是**可观测性出口** —— 它必须能被抓取，
但也**不能泄露患者级信息**。

## 数据落库

用 `app_db`（与 `client` 同库），见 `test_endpoints_three.py` 的说明。
"""

from __future__ import annotations

import pytest


@pytest.fixture()
def app_db(client):
    """与 `client` 同库的会话（端点用例必须用这个）。"""
    from app.core.db import SessionLocal
    from app.models.entities import ModelRegistry

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        try:
            session.query(ModelRegistry).filter(ModelRegistry.model_name.like("ep-test-%")).delete(
                synchronize_session=False
            )
            session.commit()
        except Exception:
            session.rollback()


@pytest.fixture()
def registered_model(app_db):
    """在库里放一个已注册模型（status=shadow）。"""
    from app.models.entities import ModelRegistry

    m = ModelRegistry(
        model_name="ep-test-model",
        version="v1",
        task="grade",
        framework="torch",
        weight_uri="/models/ep-test-model/v1.pt",
        status="shadow",
        metrics={"gate": {"passed": False}},
    )
    app_db.add(m)
    app_db.commit()
    return m


# ==================================================================
# registry.py
# ==================================================================


class TestRegistryWeights:
    def test_weights_status_ok(self, client, admin_auth):
        r = client.get("/api/v1/registry/weights", headers=admin_auth)
        assert r.status_code == 200
        assert isinstance(r.json(), dict)

    def test_weights_requires_auth(self, client):
        r = client.get("/api/v1/registry/weights")
        assert r.status_code in (401, 403)


class TestRegistryDatasets:
    def test_datasets_status_ok(self, client, admin_auth):
        r = client.get("/api/v1/registry/datasets", headers=admin_auth)
        assert r.status_code == 200
        assert "datasets" in r.json()

    def test_datasets_filter_by_name(self, client, admin_auth):
        """按名字过滤；未登记的名字 -> 404。"""
        r = client.get(
            "/api/v1/registry/datasets?name=definitely-not-registered", headers=admin_auth
        )
        assert r.status_code == 404

    def test_validate_requires_registry_role(self, client, tech_auth):
        """**技师不能触发数据集校验** —— 那是治理操作。"""
        r = client.post("/api/v1/registry/datasets/x/validate", headers=tech_auth)
        assert r.status_code in (401, 403)

    def test_validate_unknown_dataset_returns_404(self, client, admin_auth):
        r = client.post("/api/v1/registry/datasets/nope/validate", headers=admin_auth)
        assert r.status_code == 404


class TestRegistryModels:
    def test_list_models_ok(self, client, admin_auth, registered_model):
        r = client.get("/api/v1/registry/models", headers=admin_auth)
        assert r.status_code == 200
        names = [m["model_name"] for m in r.json()]
        assert "ep-test-model" in names

    def test_list_models_excludes_technician(self, client, tech_auth):
        """**技师看不到模型列表**。

        响应含 `weight_uri`（权重文件的服务端路径），属运维信息，
        不应下发给临床角色。
        """
        r = client.get("/api/v1/registry/models", headers=tech_auth)
        assert r.status_code in (401, 403)

    def test_list_models_allows_auditor(self, client, auditor_auth):
        """审计员可以看（只读审计需要）。"""
        r = client.get("/api/v1/registry/models", headers=auditor_auth)
        assert r.status_code == 200

    def test_model_entry_includes_gate_result(self, client, admin_auth, registered_model):
        """列表项必须带闸门结果 —— 上线状态要一眼可见。"""
        r = client.get("/api/v1/registry/models", headers=admin_auth)
        entry = next(m for m in r.json() if m["model_name"] == "ep-test-model")
        assert entry["gate_passed"] is False
        assert entry["status"] == "shadow"

    def test_current_version_ok(self, client, admin_auth):
        r = client.get("/api/v1/registry/current", headers=admin_auth)
        assert r.status_code == 200
        assert "model_version" in r.json()


class TestRegistryStatusChange:
    def test_change_to_invalid_status_returns_422(self, client, admin_auth, registered_model):
        """**非法目标状态 -> 422**（Query pattern 拦截）。

        `target_status` 有正则约束，只允许 shadow/active/disabled。
        """
        r = client.post(
            "/api/v1/registry/models/ep-test-model/v1/grade/status?target_status=evil",
            headers=admin_auth,
        )
        assert r.status_code == 422

    def test_change_unknown_model_returns_404(self, client, admin_auth):
        """模型不存在 -> **404**（不是 500）。

        404 的语义是「你要操作的东西不存在」，
        调用方据此知道不用重试。
        """
        r = client.post(
            "/api/v1/registry/models/no-such-model/v1/grade/status?target_status=shadow",
            headers=admin_auth,
        )
        assert r.status_code == 404

    def test_gate_failure_returns_409(self, client, admin_auth, registered_model, monkeypatch):
        """**闸门未通过 -> 409**，不是 200、不是 500。

        409 是「操作被拒绝，且可以重试（先补齐条件）」。
        返回 200 会让调用方以为模型已经上线 ——
        而实际它还在 shadow，这是最危险的一种错误。
        """
        from app.registry import service as service_mod

        def boom(*args, **kwargs):
            raise ValueError("闸门未通过：QWK 0.51 < 0.60")

        monkeypatch.setattr(service_mod, "set_status", boom)
        r = client.post(
            "/api/v1/registry/models/ep-test-model/v1/grade/status?target_status=active",
            headers=admin_auth,
        )
        assert r.status_code == 409
        assert "闸门" in r.json()["detail"]

    def test_status_change_requires_registry_role(self, client, tech_auth, registered_model):
        """技师不能改模型状态。"""
        r = client.post(
            "/api/v1/registry/models/ep-test-model/v1/grade/status?target_status=disabled",
            headers=tech_auth,
        )
        assert r.status_code in (401, 403)

    def test_successful_status_change(self, client, admin_auth, registered_model):
        """改到合法状态 -> 200，并回报新状态。"""
        r = client.post(
            "/api/v1/registry/models/ep-test-model/v1/grade/status"
            "?target_status=disabled&reason=%E6%B5%8B%E8%AF%95",
            headers=admin_auth,
        )
        assert r.status_code == 200
        assert r.json()["status"] == "disabled"


class TestRegistryCalibration:
    def test_calibration_without_data_returns_notes(self, client, admin_auth):
        """**没有复核样本 -> 返回 n=0 + 说明**，不是报错。

        这是诚实边界：没有标签就没有标定结果。
        """
        r = client.get("/api/v1/registry/calibration", headers=admin_auth)
        assert r.status_code == 200
        body = r.json()
        assert body["n"] == 0
        assert body["notes"]

    def test_fit_without_data_returns_404(self, client, admin_auth):
        """没有样本可标定时，**拟合接口返回 404**。

        与只读的 `calibration` 不同：那个返回 n=0 + notes（陈述事实），
        这个是「请求的拟合不存在」-> 404 更准确。
        """
        r = client.post("/api/v1/registry/calibration/fit", headers=admin_auth)
        assert r.status_code == 404

    def test_calibration_requires_registry_role(self, client, tech_auth):
        r = client.get("/api/v1/registry/calibration", headers=tech_auth)
        assert r.status_code in (401, 403)

    def test_since_days_range_is_enforced(self, client, admin_auth):
        """`since_days` 有上下界（1..3650）—— 越界 -> 422。"""
        r = client.get("/api/v1/registry/calibration?since_days=0", headers=admin_auth)
        assert r.status_code == 422
        r = client.get("/api/v1/registry/calibration?since_days=99999", headers=admin_auth)
        assert r.status_code == 422


class TestRegistryReload:
    def test_reload_requires_registry_role(self, client, tech_auth):
        """技师不能触发权重重载。"""
        r = client.post("/api/v1/registry/weights/reload", headers=tech_auth)
        assert r.status_code in (401, 403)


# ==================================================================
# metrics.py
# ==================================================================


class TestMetrics:
    def test_metrics_endpoint_returns_200(self, client, admin_auth):
        """Prometheus 端点必须可抓取。"""
        r = client.get("/api/v1/metrics", headers=admin_auth)
        assert r.status_code == 200

    def test_metrics_content_type(self, client, admin_auth):
        """装了 prometheus_client 时是 Prometheus 文本格式。

        没装则退化为 JSON —— 两种都要能返回 200，
        但内容类型必须与实际格式一致（否则 Prometheus 抓取会失败）。
        """
        from app.api.v1.endpoints import metrics as metrics_mod

        r = client.get("/api/v1/metrics", headers=admin_auth)
        assert r.status_code == 200
        if metrics_mod.AVAILABLE:
            assert "text/plain" in r.headers["content-type"]
        else:
            assert "application/json" in r.headers["content-type"]

    def test_metrics_allows_prometheus_scrape_without_auth(self, client):
        """Prometheus 抓取不能带 Bearer —— `/metrics` 必须匿名可访问。"""
        r = client.get("/api/v1/metrics")
        assert r.status_code == 200

    def test_metrics_json_fallback_has_expected_keys(self, client, admin_auth):
        """**降级模式必须提供可用的替代指标**。

        没装 prometheus_client 时返回 JSON，
        字段名要稳定 —— 监控告警规则是按字段名写的。
        """
        from app.api.v1.endpoints import metrics as metrics_mod

        r = client.get("/api/v1/metrics", headers=admin_auth)
        if not metrics_mod.AVAILABLE:
            body = r.json()
            assert "dr_inference_total" in body
            assert "dr_grade_total" in body
            assert "dr_avg_latency_ms" in body

    def test_metrics_does_not_leak_patient_data(self, client, admin_auth):
        """**指标端点不得泄露患者级信息**。

        指标是给监控系统抓的，可能被更广的人看到。
        只能有聚合数字，不能有姓名 / 身份证 / 订单号。
        """
        r = client.get("/api/v1/metrics", headers=admin_auth)
        text = r.text
        for forbidden in ("name_enc", "id_card", "empi_hash", "order_no"):
            assert forbidden not in text, f"指标端点泄露字段: {forbidden}"
