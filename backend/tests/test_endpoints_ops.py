"""端点层补测：质控 / 审计 / 运维 / PACS 健康检查。

## 为什么这些端点值得测

`ops.py` 聚合了**运营与合规**相关的端点。
它的业务逻辑在 `app/quality/service.py` 与 `app/audit/service.py`（已覆盖），
但**端点层的职责**是「谁能看什么」「返回什么形状」—— 这部分没被覆盖：

- **审计导出必须留痕**（FR-10-05）—— 导出行为本身要进审计报表
- **审计日志的可见性** —— 审计员能看，普通医师不能
- **哈希链校验** —— 审计防篡改的核心
- **PACS 健康检查不能误报** —— 之前修过一个 bug：
  `from app.main import _dicom_scp` 拿到的是 import 时的 `None`，
  导致健康检查**永远**报 `running: false`。
  这类 bug 极难靠肉眼发现，必须有测试钉住。

## 数据落库

用 `app_db`（与 `client` 同库）。
"""

from __future__ import annotations

import pytest


@pytest.fixture()
def app_db(client):
    """与 `client` 同库的会话（端点用例必须用这个）。"""
    from app.core.db import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()


# ==================================================================
# 健康检查
# ==================================================================


class TestHealth:
    def test_health_is_public(self, client):
        """**存活探针不要求鉴权** —— k8s 拉不到就重启服务。"""
        r = client.get("/api/v1/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] in {"ok", "degraded"}
        assert "engines" in body
        assert "kb_version" in body

    def test_health_reports_db_status(self, client):
        """数据库状态必须如实上报。"""
        r = client.get("/api/v1/health")
        assert r.json()["db"] == "ok"

    def test_health_degrades_when_db_broken(self, client, monkeypatch):
        """**数据库不可用 -> status=degraded**，不能报 ok。

        报 ok 的话，k8s 不会重启服务，
        而所有业务请求都在失败 —— 这是最难排查的一类故障。
        """
        from sqlalchemy import select

        from app.api.v1.endpoints import ops as ops_mod

        class _BrokenSession:
            def execute(self, *args, **kwargs):
                raise RuntimeError("数据库不可用")

        monkeypatch.setattr(ops_mod, "get_db", lambda: _BrokenSession())
        # 直接调函数更直接（避免依赖覆盖的细节）
        result = ops_mod.health(db=_BrokenSession())
        assert result.status == "degraded"
        assert "error" in result.db
        assert select  # noqa: B018 保持 import 使用


class TestPacsHealth:
    def test_pacs_health_reports_structure(self, client):
        """PACS 健康检查要同时报 DICOM 与 HL7 两段。"""
        r = client.get("/api/v1/health/pacs")
        assert r.status_code == 200
        body = r.json()
        assert "dicom_scp" in body
        assert "hl7_mllp" in body
        assert "timestamp" in body

    def test_pacs_health_reports_mwl_aet(self, client):
        """**必须报 MWL 的 AE Title**。

        对接方要按这个配 PACS 的 MWL 节点 ——
        少了它，对接方只能猜。
        """
        r = client.get("/api/v1/health/pacs")
        dicom = r.json()["dicom_scp"]
        assert "mwl_aet" in dicom
        assert dicom["mwl_aet"]

    def test_pacs_health_reports_both_aets(self, client):
        """C-STORE 与 C-FIND 是**不同的 AET** —— 都要报出来。

        对接方配错 AET 会导致连不上，
        而如果健康检查只报一个，他们无从判断是哪个配错了。
        """
        r = client.get("/api/v1/health/pacs")
        dicom = r.json()["dicom_scp"]
        assert dicom["aet"]
        assert dicom["mwl_aet"]
        assert dicom["aet"] != dicom["mwl_aet"]

    def test_pacs_health_reflects_live_state(self, client, monkeypatch):
        """**健康检查必须反映真实运行状态**，而不是 import 时的快照。

        这是之前修过的一个 bug 的回归测试：
        端点曾用 `from app.main import _dicom_scp` ——
        那把**import 时刻**的值（`None`）复制到了局部名字里，
        之后 `app.main._dicom_scp` 怎么赋值都不会影响它。

        结果：SCP 好好地在跑，健康检查**永远**报 `running: false`。
        这是最坏的一类 bug —— 监控说一切正常，
        运维据此判断「影像接入没问题」。
        """
        import app.main as main
        from app.api.v1.endpoints import ops as ops_mod

        class _FakeScp:
            #: `status` 在真实实现里是 **property**（不是方法）——
            #: 健康检查端点按 `scp.status` 取值。
            @property
            def status(self):
                return {"running": True, "aet": "FAKE_AET", "accepted": 7}

        class _FakeListener:
            _running = True
            received_count = 3
            ack_count = 3
            error_count = 0

        monkeypatch.setattr(main, "_dicom_scp", _FakeScp(), raising=False)
        monkeypatch.setattr(main, "_mllp_listener", _FakeListener(), raising=False)

        body = ops_mod.pacs_health()
        assert body["dicom_scp"]["running"] is True
        assert body["dicom_scp"]["accepted"] == 7
        assert body["hl7_mllp"]["running"] is True
        assert body["hl7_mllp"]["acked"] == 3

    def test_pacs_health_handles_not_started(self, client, monkeypatch):
        """**服务没起来时不能抛异常** —— 健康检查必须永远返回 200。

        一个会抛异常的健康检查比没有还糟：
        监控系统会把它当成探针失败，反复重启服务。
        """
        import app.main as main
        from app.api.v1.endpoints import ops as ops_mod

        monkeypatch.setattr(main, "_dicom_scp", None, raising=False)
        monkeypatch.setattr(main, "_mllp_listener", None, raising=False)

        body = ops_mod.pacs_health()
        assert body["dicom_scp"]["running"] is False
        assert body["hl7_mllp"]["running"] is False


# ==================================================================
# 质控
# ==================================================================


class TestQcEndpoints:
    def test_consistency_ok(self, client, auditor_auth):
        r = client.get("/api/v1/qc/consistency", headers=auditor_auth)
        assert r.status_code == 200
        body = r.json()
        assert "total_reviews" in body
        assert "modify_rate" in body

    def test_consistency_denied_for_technician(self, client, tech_auth):
        assert client.get("/api/v1/qc/consistency", headers=tech_auth).status_code == 403

    def test_consistency_since_days_range(self, client, auditor_auth):
        """`since_days` 有上下界（1..365）。"""
        assert (
            client.get("/api/v1/qc/consistency?since_days=0", headers=auditor_auth).status_code
            == 422
        )
        assert (
            client.get("/api/v1/qc/consistency?since_days=9999", headers=auditor_auth).status_code
            == 422
        )

    def test_drift_ok(self, client, auditor_auth):
        r = client.get("/api/v1/qc/drift", headers=auditor_auth)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_drift_denied_for_ophthalmologist(self, client, auth):
        """**医师看不到漂移告警** —— 漂移是算法/质控的内部指标。

        （注意这与 `require_roles` 的传递闭包有关：
        医师角色不在 QC_MANAGER/ADMIN/ALGO_ENGINEER 里。）
        """
        r = client.get("/api/v1/qc/drift", headers=auth)
        assert r.status_code == 403

    def test_deviations_ok(self, client, auditor_auth):
        r = client.get("/api/v1/qc/deviations", headers=auditor_auth)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_deviations_limit_range(self, client, auditor_auth):
        assert client.get("/api/v1/qc/deviations?limit=0", headers=auditor_auth).status_code == 422

    def test_operational_ok(self, client, auditor_auth):
        r = client.get("/api/v1/qc/operational", headers=auditor_auth)
        assert r.status_code == 200
        assert "total_orders" in r.json()

    def test_operational_denied_for_ophthalmologist(self, client, auth):
        """运营指标只对 QC_MANAGER / ADMIN 开放。"""
        r = client.get("/api/v1/qc/operational", headers=auth)
        assert r.status_code == 403


# ==================================================================
# 随访
# ==================================================================


class TestFollowups:
    def test_followups_ok(self, client, auth):
        r = client.get("/api/v1/followups", headers=auth)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_followups_filter_by_status(self, client, auth):
        """按状态过滤。"""
        r = client.get("/api/v1/followups?status=draft", headers=auth)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_followups_requires_auth(self, client):
        r = client.get("/api/v1/followups")
        assert r.status_code in (401, 403)


# ==================================================================
# 审计
# ==================================================================


class TestAuditEndpoints:
    def test_audit_logs_ok(self, client, auditor_auth):
        r = client.get("/api/v1/audit/logs", headers=auditor_auth)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_audit_logs_filter_by_action(self, client, auditor_auth):
        r = client.get("/api/v1/audit/logs?action=auth.login", headers=auditor_auth)
        assert r.status_code == 200
        for entry in r.json():
            assert entry["action"] == "auth.login"

    def test_audit_logs_limit_range(self, client, auditor_auth):
        assert client.get("/api/v1/audit/logs?limit=0", headers=auditor_auth).status_code == 422

    def test_audit_verify_ok(self, client, auditor_auth):
        """哈希链校验。"""
        r = client.get("/api/v1/audit/verify", headers=auditor_auth)
        assert r.status_code == 200

    def test_audit_export_leaves_trace(self, client, auditor_auth, app_db):
        """**导出行为本身必须进入审计报表**（FR-10-05）。

        没有这条记录，「谁把审计日志导走了」就无从查证 ——
        而导出正是数据离开系统的那一刻。
        """
        from app.models.entities import AuditLog

        before = app_db.query(AuditLog).filter(AuditLog.action == "audit.export").count()
        r = client.get("/api/v1/audit/export", headers=auditor_auth)
        assert r.status_code == 200
        assert r.json()["exported"] is True

        app_db.expire_all()
        after = app_db.query(AuditLog).filter(AuditLog.action == "audit.export").count()
        assert after == before + 1, "审计导出没有留下痕迹"

    def test_audit_export_denied_for_technician(self, client, tech_auth):
        r = client.get("/api/v1/audit/export", headers=tech_auth)
        assert r.status_code in (401, 403)


# ==================================================================
# 模型列表 / schema
# ==================================================================


class TestOpsModels:
    def test_models_list_ok(self, client, auth):
        """`/models` 面向所有登录用户（不含 weight_uri）。

        注意路由：`ops.router` **没有 prefix**，
        所以是 `/api/v1/models`（而不是 `/api/v1/ops/models`）——
        `registry.router` 才有 `/registry` 前缀。
        """
        r = client.get("/api/v1/models", headers=auth)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_models_list_does_not_expose_weight_uri(self, client, auth):
        """**`/models` 不得暴露 `weight_uri`**。

        `/registry/models` 有角色限制，所以那里可以给；
        这个端点任何登录用户都能调，所以不给。
        """
        r = client.get("/api/v1/models", headers=auth)
        for entry in r.json():
            assert "weight_uri" not in entry

    def test_models_registry_ok(self, client, admin_auth):
        r = client.get("/api/v1/models/registry", headers=admin_auth)
        assert r.status_code == 200
        body = r.json()
        assert "registered" in body
        assert "inference_by_version" in body
        assert "kb_versions" in body


class TestSchemaStatus:
    def test_schema_status_ok(self, client, admin_auth):
        """**schema 状态要能回答「线上跑的是哪个版本」**。"""
        r = client.get("/api/v1/ops/schema", headers=admin_auth)
        assert r.status_code == 200
        body = r.json()
        assert body["current_revision"]
        assert body["head_revision"]
        assert "up_to_date" in body
        assert "has_drift" in body

    def test_schema_status_denied_for_technician(self, client, tech_auth):
        r = client.get("/api/v1/ops/schema", headers=tech_auth)
        assert r.status_code in (401, 403)

    def test_schema_status_survives_drift_check_error(self, client, admin_auth, monkeypatch):
        """**漂移检测挂了也不能让整个端点 500**。

        漂移检测是「额外诊断信息」，
        它坏了应该如实报 `has_drift=None` + 错误信息，
        而不是让运维连「当前版本号是多少」都查不到。
        """
        from app.core import migrations as mig_mod

        def boom():
            raise RuntimeError("检测脚本炸了")

        monkeypatch.setattr(mig_mod, "schema_drift", boom)
        r = client.get("/api/v1/ops/schema", headers=admin_auth)
        assert r.status_code == 200
        body = r.json()
        assert body["has_drift"] is None
        assert body["drift_count"] == 0
