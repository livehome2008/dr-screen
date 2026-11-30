"""知识库治理 API 端到端测试：双人复核、职责分离、RBAC。

测的是**接口层的流程约束**能否被绕过 —— 越权审批、单人发布、
录入人自审都必须被拒绝。

认证 fixture（auth / auditor_auth / tech_auth / keeper_auth / ophth2_auth）
统一放在 `conftest.py`。
"""

from __future__ import annotations


def _create_entry(client, auth, entry_id: str) -> dict:
    r = client.post(
        "/api/v1/kb/entries",
        headers=auth,
        json={
            "id": entry_id,
            "domain": "K6",
            "title": f"治理流程测试条目 {entry_id}",
            "content": "中度非增殖期 DR，建议 3 至 6 个月复查眼底照相。",
            "clause_no": "11.3",
            "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
            "publisher": "国家卫生健康委相关专家共识",
            "version": "2023",
            "effective_date": "2023-06-01",
            "access_level": "doctor",
            "tags": ["grade_2", "followup_3_6m"],
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_entry_created_as_draft_with_author(client, keeper_auth):
    """新建条目必须是草稿态，且记录录入人（职责分离的判据）。"""
    body = _create_entry(client, keeper_auth, "KE-API-DRAFT-1")
    assert body["status"] == "draft"
    assert body["author_id"]


def test_submit_requires_complete_metadata(client, keeper_auth):
    """元数据缺失 -> 提交复核被拒（FR-6-02）。"""
    r = client.post(
        "/api/v1/kb/entries",
        headers=keeper_auth,
        json={
            "id": "KE-API-BAD-1",
            "domain": "K6",
            "title": "缺生效日期的条目",
            "content": "内容",
            "source_doc": "技术方案",
            "version": "2023",
            "access_level": "doctor",
        },
    )
    assert r.status_code == 200, r.text
    r2 = client.post("/api/v1/kb/entries/KE-API-BAD-1/submit", headers=keeper_auth)
    assert r2.status_code == 409
    assert "元数据" in r2.json()["detail"]


def test_publish_requires_two_approvals(client, keeper_auth, auth, ophth2_auth):
    """单人审批不足以发布 —— 双人复核是硬约束。"""
    _create_entry(client, keeper_auth, "KE-API-PUB-1")
    r = client.post("/api/v1/kb/entries/KE-API-PUB-1/submit", headers=keeper_auth)
    assert r.status_code == 200, r.text

    # 只批一次
    r = client.post(
        "/api/v1/kb/entries/KE-API-PUB-1/review",
        headers=auth,
        json={"decision": "approve"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["valid_approvals"] == 1
    assert body["ready_to_publish"] is False

    # 尝试发布 —— 应被拒
    r = client.post("/api/v1/kb/entries/KE-API-PUB-1/publish", headers=keeper_auth)
    assert r.status_code == 409
    assert "双人复核" in r.json()["detail"]

    # 第二人审批后可发布
    r = client.post(
        "/api/v1/kb/entries/KE-API-PUB-1/review",
        headers=ophth2_auth,
        json={"decision": "approve"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["ready_to_publish"] is True

    r = client.post("/api/v1/kb/entries/KE-API-PUB-1/publish", headers=keeper_auth)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "active"
    assert r.json()["next_review_date"]


def test_author_cannot_review_own_entry(client, keeper_auth):
    """录入人不得复核自己录入的条目。"""
    _create_entry(client, keeper_auth, "KE-API-SELF-1")
    client.post("/api/v1/kb/entries/KE-API-SELF-1/submit", headers=keeper_auth)
    r = client.post(
        "/api/v1/kb/entries/KE-API-SELF-1/review",
        headers=keeper_auth,
        json={"decision": "approve"},
    )
    assert r.status_code == 409
    assert "职责分离" in r.json()["detail"]


def test_repeat_approval_rejected(client, keeper_auth, auth):
    """同一人不得对同一条目重复审批（凑人数的路径要堵死）。"""
    _create_entry(client, keeper_auth, "KE-API-DUP-1")
    client.post("/api/v1/kb/entries/KE-API-DUP-1/submit", headers=keeper_auth)
    r = client.post(
        "/api/v1/kb/entries/KE-API-DUP-1/review",
        headers=auth,
        json={"decision": "approve"},
    )
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/v1/kb/entries/KE-API-DUP-1/review",
        headers=auth,
        json={"decision": "approve"},
    )
    assert r.status_code == 409
    assert "重复" in r.json()["detail"]


def test_technician_cannot_manage_kb(client, tech_auth):
    """技师无权治理知识库。"""
    assert client.get("/api/v1/kb/entries", headers=tech_auth).status_code == 403
    assert client.post("/api/v1/kb/entries/KE-X/submit", headers=tech_auth).status_code == 403
    assert client.post("/api/v1/kb/entries/KE-X/publish", headers=tech_auth).status_code == 403


def test_review_due_endpoint(client, keeper_auth):
    r = client.get("/api/v1/kb/review-due", headers=keeper_auth)
    assert r.status_code == 200
    assert "count" in r.json()


def test_governance_endpoint(client, keeper_auth):
    r = client.get("/api/v1/kb/governance", headers=keeper_auth)
    assert r.status_code == 200
    body = r.json()
    assert "governance" in body
    assert "manifest" in body
    assert body["governance"]["min_approvers"] == 2


def test_snapshot_endpoint_and_reproduction(client, keeper_auth):
    r = client.post("/api/v1/kb/snapshots", headers=keeper_auth)
    assert r.status_code == 200, r.text
    snap_id = r.json()["id"]

    r2 = client.get(f"/api/v1/kb/snapshots/{snap_id}/entries/KE-API-PUB-1", headers=keeper_auth)
    assert r2.status_code == 200
    assert "3 至 6 个月" in r2.json()["content"]


def test_review_state_endpoint(client, keeper_auth, auth):
    _create_entry(client, keeper_auth, "KE-API-STATE-1")
    client.post("/api/v1/kb/entries/KE-API-STATE-1/submit", headers=keeper_auth)
    client.post(
        "/api/v1/kb/entries/KE-API-STATE-1/review",
        headers=auth,
        json={"decision": "approve"},
    )
    r = client.get("/api/v1/kb/entries/KE-API-STATE-1/reviews", headers=keeper_auth)
    assert r.status_code == 200
    body = r.json()
    assert body["valid_approvals"] == 1
    assert body["ready_to_publish"] is False
    assert body["blocking"]
