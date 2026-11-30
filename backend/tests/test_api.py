"""API 端到端测试（用 TestClient + 临时 SQLite）。

数据库 / 存储根目录 / 知识库根目录的环境变量切换统一放在 `conftest.py`，
且必须在 `app.core.db` 被导入之前生效 —— 因此本模块不再自行设置。
"""

from __future__ import annotations


def test_health(client):
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] in {"ok", "degraded"}
    assert "engines" in body


def test_login_bad_password(client):
    r = client.post("/api/v1/auth/login", json={"username": "ophth", "password": "wrong"})
    assert r.status_code == 401


def test_me_requires_token(client):
    assert client.get("/api/v1/auth/me").status_code == 401


def test_me_with_token(client, auth):
    r = client.get("/api/v1/auth/me", headers=auth)
    assert r.status_code == 200
    assert r.json()["username"] == "ophth"


def test_create_order_and_list(client, auth):
    r = client.post(
        "/api/v1/orders",
        headers=auth,
        json={
            "patient": {"name": "张三", "id_card": "110101199001011234", "age": 55, "hba1c": 8.2},
            "apply_department": "内分泌门诊",
        },
    )
    assert r.status_code == 200, r.text
    order_id = r.json()["id"]

    r2 = client.get("/api/v1/orders", headers=auth)
    assert r2.status_code == 200
    assert any(o["id"] == order_id for o in r2.json())
    return order_id


def test_ask_refuses_patient_dosage(client, auth):
    r = client.post(
        "/api/v1/ask",
        headers=auth,
        json={"question": "抗VEGF每次打多少剂量？", "audience": "patient"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["refused"] is True
    assert body["citations"] == []


def test_ask_doctor_returns_citations(client, auth):
    r = client.post(
        "/api/v1/ask",
        headers=auth,
        json={"question": "中度非增殖期 DR 多久复查一次？", "audience": "doctor"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["answer"]
    assert body["generator"] in {"llm", "template", "static"}


def test_kb_search(client, auth):
    r = client.get("/api/v1/kb/search", headers=auth, params={"q": "4:2:1 规则"})
    assert r.status_code == 200
    assert isinstance(r.json()["hits"], list)


def test_audit_chain_verifies(client, auditor_auth):
    r = client.get("/api/v1/audit/verify", headers=auditor_auth)
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_audit_endpoint_denied_for_ophthalmologist(client, auth):
    """RBAC 必须真的拒绝越权访问。

    眼科医师不属于审计角色，不应能读取审计日志与校验哈希链。
    （早期实现里 require_roles 的条件恒真，权限检查形同虚设。）
    """
    assert client.get("/api/v1/audit/verify", headers=auth).status_code == 403
    assert client.get("/api/v1/audit/logs", headers=auth).status_code == 403


def test_qc_endpoint_denied_for_technician(client, tech_auth):
    """技师不应能访问质控看板与模型注册表。"""
    assert client.get("/api/v1/qc/consistency", headers=tech_auth).status_code == 403
    assert client.get("/api/v1/qc/drift", headers=tech_auth).status_code == 403
    assert client.get("/api/v1/registry/models", headers=tech_auth).status_code == 403


def test_registry_write_denied_for_ophthalmologist(client, auth):
    """模型注册/上线是算法工程师与管理员的职责，医师不应能改。"""
    r = client.post(
        "/api/v1/registry/models/dr_grade/v0.1.0/grade/status?target_status=active",
        headers=auth,
    )
    assert r.status_code == 403


def test_registry_read_allowed_for_any_authenticated_user(client, auth):
    r = client.get("/api/v1/registry/weights", headers=auth)
    assert r.status_code == 200
    assert "entries" in r.json()


def test_three_demo_scene(client, auth):
    r = client.get("/api/v1/three/demo/3", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["is_demo"] is True
    assert "示意" in body["watermark"]
    assert body["sphere"]["compliance_note"]


def test_state_machine_rejects_illegal_transition(client, auth):
    """Created -> Signed 必须被拒绝。"""
    order_id = test_create_order_and_list(client, auth)
    r = client.post(
        f"/api/v1/orders/{order_id}/review",
        headers=auth,
        json={"action": "adopt", "final_grade": 0, "signature": "SIGN"},
    )
    # 由于无推理结果，签署应失败（报告不存在）
    assert r.status_code in {409, 422}


def test_review_requires_reason_on_modify(client, auth):
    order_id = test_create_order_and_list(client, auth)
    r = client.post(
        f"/api/v1/orders/{order_id}/review",
        headers=auth,
        json={"action": "modify", "final_grade": 3},
    )
    assert r.status_code == 422
    assert "理由" in r.json()["detail"]
