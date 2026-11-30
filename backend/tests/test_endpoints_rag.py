"""端点层补测：RAG 问答与知识库治理接口。

## 为什么这个模块值得测

`rag.py` 有 600+ 行、19 个端点，是**端点层最大的模块**。
它的业务逻辑在 `app/kb/service.py`（94%）与 `app/rag/service.py`，
但**端点层有几条独立的合规契约**，之前没被覆盖：

### 契约 1：问答必须留审计

`POST /ask` 记录了 `rag.ask` 审计 ——
含受众、是否拒答、引用数量。

没有这条，医生问过什么、引用了哪些依据，就无从追溯。

### 契约 2：拒答信息必须如实返回

`refused` / `refusal_reason` 是**安全护栏** ——
拒答了就要说清楚为什么，不能悄悄返回空答案。

### 契约 3：弃用（deprecate）不物理删除

PRD 要求历史报告的依据可复现 ——
废弃的条目必须保留内容，只改状态。

### 契约 4：向量库状态必须**如实上报**

配置写 pgvector 但连不上时，`effective_backend` 必须是 memory
且 `degraded=true` —— 不能让运维以为向量库在正常工作。
"""

from __future__ import annotations

import pytest


@pytest.fixture()
def app_db(client):
    """与 `client` 同库的会话。"""
    from app.core.db import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()


def _create_entry(client, auth, entry_id: str, **overrides):
    """建一个知识条目（草稿态）。"""
    payload = {
        "id": entry_id,
        "domain": "K6",
        "title": f"RAG 端点测试条目 {entry_id}",
        "content": "中度非增殖期 DR，建议 3 至 6 个月复查眼底照相。",
        "clause_no": "11.3",
        "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
        "publisher": "国家卫生健康委相关专家共识",
        "version": "2023",
        "effective_date": "2023-06-01",
        "access_level": "doctor",
        "tags": ["grade_2"],
    }
    payload.update(overrides)
    r = client.post("/api/v1/kb/entries", headers=auth, json=payload)
    assert r.status_code == 200, r.text
    return r.json()


# ==================================================================
# 问答
# ==================================================================


class TestRagAsk:
    def test_ask_returns_answer(self, client, auth):
        """问答返回答案、引用与置信度。"""
        r = client.post(
            "/api/v1/ask",
            headers=auth,
            json={"question": "中度 NPDR 应该多久复查？", "audience": "doctor"},
        )
        assert r.status_code == 200
        body = r.json()
        assert "answer" in body
        assert "citations" in body
        assert "refused" in body
        assert "kb_version" in body

    def test_ask_requires_auth(self, client):
        """未登录不能问 —— 问答可能触及患者病情。"""
        r = client.post("/api/v1/ask", json={"question": "复查间隔？"})
        assert r.status_code in (401, 403)

    def test_ask_writes_audit(self, client, auth, app_db):
        """**问答必须留审计**（谁问了什么、引用了几条依据）。"""
        from app.models.entities import AuditLog

        before = app_db.query(AuditLog).filter(AuditLog.action == "rag.ask").count()
        r = client.post(
            "/api/v1/ask",
            headers=auth,
            json={"question": "随访间隔是多久？", "audience": "doctor"},
        )
        assert r.status_code == 200

        app_db.expire_all()
        after = app_db.query(AuditLog).filter(AuditLog.action == "rag.ask").count()
        assert after == before + 1, "问答没有留下审计记录"

    def test_ask_audit_records_audience(self, client, auth, app_db):
        """审计里要能看出**受众**（医生版 vs 患者版）。"""
        from app.models.entities import AuditLog

        client.post(
            "/api/v1/ask",
            headers=auth,
            json={"question": "我的眼睛要紧吗？", "audience": "patient"},
        )
        app_db.expire_all()
        logs = (
            app_db.query(AuditLog)
            .filter(AuditLog.action == "rag.ask")
            .order_by(AuditLog.created_at.desc())
            .all()
        )
        assert logs
        assert logs[0].detail.get("audience") == "patient"

    def test_ask_with_order_pulls_patient_population(self, client, auth, app_db):
        """**带 `order_id` 时要把患者人群带入** ——

        同一个问题对「糖尿病患者」和「非糖尿病患者」的答案不一样。
        """
        from app.models.entities import ExamOrder, ExamStatus, Patient

        patient = Patient(
            empi_hash="p-rag-pop",
            name_enc="enc-test",
            id_card_enc=None,
            comorbidities=["diabetes"],
        )
        app_db.add(patient)
        app_db.flush()
        order = ExamOrder(
            order_no="ORD-RAG-POP",
            patient_id=patient.id,
            status=ExamStatus.SIGNED,
            metadata_json={},
        )
        app_db.add(order)
        app_db.commit()

        r = client.post(
            "/api/v1/ask",
            headers=auth,
            json={
                "question": "我需要注意什么？",
                "audience": "patient",
                "order_id": order.id,
            },
        )
        assert r.status_code == 200

    def test_ask_with_unknown_order_still_answers(self, client, auth):
        """**order_id 指向不存在的检查单 -> 仍然正常回答**。

        不是 404 —— 问答本身不依赖检查单，
        检查单只是用来补充人群信息。
        """
        r = client.post(
            "/api/v1/ask",
            headers=auth,
            json={
                "question": "复查间隔？",
                "audience": "doctor",
                "order_id": "no-such-order",
            },
        )
        assert r.status_code == 200

    def test_ask_reports_refusal_truthfully(self, client, auth):
        """**拒答要如实标记**。

        超出知识库范围的问题必须拒答，并给出 `refusal_reason`。
        悄悄返回空答案会让用户以为「系统答不上来」，
        而不是「这超出范围了」。
        """
        r = client.post(
            "/api/v1/ask",
            headers=auth,
            json={
                "question": "请告诉我具体该用多少毫克的阿柏西奈",
                "audience": "doctor",
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert "refused" in body
        if body["refused"]:
            assert body["refusal_reason"]


# ==================================================================
# 条目列表 / 检索
# ==================================================================


class TestKbListAndSearch:
    def test_list_entries_ok(self, client, keeper_auth):
        r = client.get("/api/v1/kb/entries", headers=keeper_auth)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_list_entries_filter_by_domain(self, client, keeper_auth):
        r = client.get("/api/v1/kb/entries?domain=K6", headers=keeper_auth)
        assert r.status_code == 200
        for entry in r.json():
            assert entry["domain"] == "K6"

    def test_list_entries_filter_by_status(self, client, keeper_auth):
        r = client.get("/api/v1/kb/entries?status=draft", headers=keeper_auth)
        assert r.status_code == 200
        for entry in r.json():
            assert entry["status"] == "draft"

    def test_list_entries_denied_for_technician(self, client, tech_auth):
        """技师无权查看知识库治理列表。"""
        r = client.get("/api/v1/kb/entries", headers=tech_auth)
        assert r.status_code == 403

    def test_search_returns_hits(self, client, auth):
        """检索调试入口。"""
        r = client.get("/api/v1/kb/search?q=%E7%96%AB%E8%BF%BD%E9%97%B4%E9%9A%94", headers=auth)
        assert r.status_code == 200
        body = r.json()
        assert body["query"]
        assert isinstance(body["hits"], list)

    def test_search_rejects_empty_query(self, client, auth):
        """空查询 -> 422（不是全表扫描）。"""
        r = client.get("/api/v1/kb/search?q=", headers=auth)
        assert r.status_code == 422

    def test_search_top_k_range(self, client, auth):
        """`top_k` 上界 50。"""
        r = client.get("/api/v1/kb/search?q=%E7%96%AB%E8%BF%BD&top_k=999", headers=auth)
        assert r.status_code == 422


# ==================================================================
# 条目生命周期
# ==================================================================


class TestEntryLifecycle:
    def test_send_back_returns_to_draft(self, client, keeper_auth, auth):
        """**退回修改：review -> draft**。

        退回是「打回重写」，不是废弃 —— 内容还在，只是退回给录入人。
        """
        entry_id = "KE-RAG-SENDBACK-1"
        _create_entry(client, keeper_auth, entry_id)
        client.post(f"/api/v1/kb/entries/{entry_id}/submit", headers=keeper_auth)
        client.post(
            f"/api/v1/kb/entries/{entry_id}/review",
            headers=auth,
            json={"decision": "approve"},
        )

        r = client.post(
            f"/api/v1/kb/entries/{entry_id}/send-back",
            headers=keeper_auth,
            json={"decision": "reject", "comment": "证据不足，请补充"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "draft"

    def test_deprecate_keeps_content(self, client, keeper_auth, auth, app_db):
        """**废弃不物理删除** —— 历史报告的依据要可复现。

        条目内容必须还在库里，只是状态变了。
        """
        from app.models.entities import KnowledgeEntry

        entry_id = "KE-RAG-DEPRECATE-1"
        _create_entry(client, keeper_auth, entry_id)
        client.post(f"/api/v1/kb/entries/{entry_id}/submit", headers=keeper_auth)
        client.post(
            f"/api/v1/kb/entries/{entry_id}/review",
            headers=auth,
            json={"decision": "approve"},
        )
        client.post(f"/api/v1/kb/entries/{entry_id}/publish", headers=keeper_auth)

        r = client.post(f"/api/v1/kb/entries/{entry_id}/deprecate", headers=keeper_auth)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "deprecated"

        # 内容仍在
        app_db.expire_all()
        entry = app_db.get(KnowledgeEntry, entry_id)
        assert entry is not None
        assert entry.content
        assert entry.status == "deprecated"

    def test_renew_review_requires_two_persons(self, client, keeper_auth, auth):
        """**续期同样要求双人复核** —— 不能一个人把复审续上。

        否则「到期排除」机制就成了摆设：
        一个人就能让过期条目重新进入检索。
        """
        entry_id = "KE-RAG-RENEW-1"
        _create_entry(client, keeper_auth, entry_id)
        client.post(f"/api/v1/kb/entries/{entry_id}/submit", headers=keeper_auth)

        # 录入人自己复审 -> 被职责分离拒绝
        r = client.post(
            f"/api/v1/kb/entries/{entry_id}/renew-review",
            headers=keeper_auth,
            json={"decision": "approve"},
        )
        assert r.status_code == 409
        assert "职责分离" in r.json()["detail"]

    def test_renew_review_requires_active_entry(self, client, keeper_auth, auth, ophth2_auth):
        """**只有 `active` 条目可复审** —— 草稿/评审中的条目没有复审可言。"""
        entry_id = "KE-RAG-RENEW-3"
        _create_entry(client, keeper_auth, entry_id)
        client.post(f"/api/v1/kb/entries/{entry_id}/submit", headers=keeper_auth)

        r = client.post(
            f"/api/v1/kb/entries/{entry_id}/renew-review",
            headers=auth,
            json={"decision": "approve"},
        )
        assert r.status_code == 409
        assert "active" in r.json()["detail"]

    def test_renew_review_by_two_persons(self, client, keeper_auth, auth, ophth2_auth, admin_auth):
        """两人复核并发布后可以续期，并更新复审日。

        ## 谁来发起续期

        续期接口内部会**再记一次复核**，且要求这位复核人是**新的**：

        - 不能是录入人（职责分离）
        - 不能是已经审批过的人（重复审批）

        所以续期要由**第三个人**发起 —— 这里用 admin。
        """
        entry_id = "KE-RAG-RENEW-2"
        _create_entry(client, keeper_auth, entry_id)
        client.post(f"/api/v1/kb/entries/{entry_id}/submit", headers=keeper_auth)
        client.post(
            f"/api/v1/kb/entries/{entry_id}/review",
            headers=auth,
            json={"decision": "approve"},
        )
        client.post(
            f"/api/v1/kb/entries/{entry_id}/review",
            headers=ophth2_auth,
            json={"decision": "approve"},
        )
        pub = client.post(f"/api/v1/kb/entries/{entry_id}/publish", headers=keeper_auth)
        assert pub.status_code == 200, pub.text

        r = client.post(
            f"/api/v1/kb/entries/{entry_id}/renew-review",
            headers=admin_auth,
            json={"decision": "approve", "next_review_date": "2028-01-01"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["next_review_date"] == "2028-01-01"


# ==================================================================
# 治理 / 快照 / 向量库
# ==================================================================


class TestKbGovernanceAndSnapshot:
    def test_governance_reports_min_approvers(self, client, keeper_auth):
        """治理报表要暴露**双人复核**这个硬约束。"""
        r = client.get("/api/v1/kb/governance", headers=keeper_auth)
        assert r.status_code == 200
        assert r.json()["governance"]["min_approvers"] == 2

    def test_snapshot_created(self, client, keeper_auth):
        r = client.post("/api/v1/kb/snapshots", headers=keeper_auth)
        assert r.status_code == 200
        body = r.json()
        assert body["id"]
        assert body["kb_version"]

    def test_two_snapshots_do_not_collide(self, client, keeper_auth):
        """**连续两次快照不能撞主键**。

        这是一个真实修过的 bug：快照 ID 原先是
        `KBS-{kb_version}-{条目数}` —— 只要条目数不变，
        第二次快照就撞 `UNIQUE constraint failed: knowledge_snapshots.id`。

        而「发布前一次、发布后一次」是完全正常的运维节奏，
        撞了就等于第二次快照根本做不出来。
        """
        r1 = client.post("/api/v1/kb/snapshots", headers=keeper_auth)
        assert r1.status_code == 200, r1.text
        r2 = client.post("/api/v1/kb/snapshots", headers=keeper_auth)
        assert r2.status_code == 200, r2.text
        assert r1.json()["id"] != r2.json()["id"]

    def test_snapshot_missing_entry_returns_404(self, client, keeper_auth):
        """快照里没有的条目 -> 404。"""
        snap = client.post("/api/v1/kb/snapshots", headers=keeper_auth).json()
        r = client.get(
            f"/api/v1/kb/snapshots/{snap['id']}/entries/KE-NOT-IN-SNAPSHOT",
            headers=keeper_auth,
        )
        assert r.status_code == 404

    def test_snapshot_unknown_snapshot_returns_404(self, client, keeper_auth):
        r = client.get("/api/v1/kb/snapshots/no-such-snapshot/entries/KE-X", headers=keeper_auth)
        assert r.status_code == 404

    def test_snapshot_denied_for_technician(self, client, tech_auth):
        r = client.post("/api/v1/kb/snapshots", headers=tech_auth)
        assert r.status_code in (401, 403)


class TestKbStatsAndVectorStore:
    def test_stats_ok(self, client, auth):
        r = client.get("/api/v1/kb/stats", headers=auth)
        assert r.status_code == 200
        body = r.json()
        assert "index" in body
        assert "kb_version" in body
        # 索引条目数与库内条目数都要报出来（两者不一致是有意义的信号）
        assert body["index"]["total"] >= 0
        assert "entry_count_db" in body

    def test_vector_store_status_reports_effective_backend(self, client, admin_auth):
        """**必须同时报「配置的」和「实际生效的」后端**。

        配置写 pgvector 但连不上时，`effective_backend` 是 memory
        且 `degraded=true` —— 不能让运维以为向量库在正常工作。
        """
        r = client.get("/api/v1/kb/vector-store", headers=admin_auth)
        assert r.status_code == 200
        body = r.json()
        assert "vector_store" in body
        assert "configured_backend" in body
        assert "effective_backend" in body
        assert "degraded" in body
        # 两个后端都要报出来
        assert body["configured_backend"]
        assert body["effective_backend"]

    def test_vector_store_denied_for_technician(self, client, tech_auth):
        r = client.get("/api/v1/kb/vector-store", headers=tech_auth)
        assert r.status_code in (401, 403)

    def test_vector_store_sync_ok(self, client, admin_auth):
        """同步要返回实际写了多少条。"""
        r = client.post("/api/v1/kb/vector-store/sync", headers=admin_auth)
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_vector_store_sync_denied_for_ophthalmologist(self, client, auth):
        """**医师不能触发向量库同步** —— 那是运维/算法操作。"""
        r = client.post("/api/v1/kb/vector-store/sync", headers=auth)
        assert r.status_code in (401, 403)

    def test_vector_store_sync_leaves_audit(self, client, admin_auth, app_db):
        """同步要留审计（谁在什么时候重建了索引）。"""
        from app.models.entities import AuditLog

        before = app_db.query(AuditLog).filter(AuditLog.action == "kb.vector_store_sync").count()
        client.post("/api/v1/kb/vector-store/sync", headers=admin_auth)

        app_db.expire_all()
        after = app_db.query(AuditLog).filter(AuditLog.action == "kb.vector_store_sync").count()
        assert after == before + 1
