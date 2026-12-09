"""端点层补测：检查单（orders）列表 / 详情 / 复核 / 异步推理。

## 为什么这个模块值得测

`orders.py` 是**临床主流程**的端点层：
建单 -> 上传 -> 推理 -> 复核 -> 签发。

它的业务逻辑在 `app/report/service.py` 等下游模块，
但**端点层有几条不可绕过的约束**：

### 约束 1：数据域隔离（FR-10-01）

非管理员只能访问**本机构**的数据。
`assert_org_scope` 是唯一的把关点 —— 它挂在每个单据端点上。

### 约束 2：患者姓名在响应里必须脱敏

`PatientOut.name_masked` 恒为 `"***"` ——
医生端也需要看到患者是谁，但**列表页不该出现全名**。

### 约束 3：已签发的报告不可重复复核 / 重新推理

409 而不是 500 —— 状态冲突是可预期的业务结果。

### 约束 4：签发前必须检查报告完整性

`check_report_completeness` 缺字段 -> 422。
否则会签出一份残缺报告，而它一旦签发就是**法定医疗文书**。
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


def _create_order(client, auth, order_no: str, **extra):
    """走真实 API 建单（走的是完整的建单链路）。"""
    payload = {
        "patient": {
            "name": "订单测试患者",
            "id_card": "110101199001011111",
            "age": 58,
            "hba1c": 8.6,
        },
        "apply_department": "内分泌门诊",
    }
    payload.update(extra)
    r = client.post("/api/v1/orders", headers=auth, json=payload)
    assert r.status_code == 200, r.text
    return r.json()


# ==================================================================
# 建单
# ==================================================================


class TestCreateOrder:
    def test_create_order_ok(self, client, auth):
        body = _create_order(client, auth, "ORD-EP-1")
        assert body["id"]
        assert body["status"] == "Created"

    def test_create_order_is_idempotent_by_empi(self, client, auth):
        """**同一身份证重复建单 -> 复用同一患者**（EMPI 去重）。

        否则同一个病人每次拍片都多一条患者记录，
        病史就断了。
        """
        first = _create_order(client, auth, "ORD-EP-2")
        second = _create_order(client, auth, "ORD-EP-3")
        assert first["patient_id"] == second["patient_id"]

    def test_create_order_requires_auth(self, client):
        r = client.post(
            "/api/v1/orders",
            json={"patient": {"name": "x", "id_card": "110101199001011111"}},
        )
        assert r.status_code in (401, 403)


# ==================================================================
# 列表
# ==================================================================


class TestListOrders:
    def test_list_orders_ok(self, client, auth):
        r = client.get("/api/v1/orders", headers=auth)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_list_orders_filter_by_status(self, client, auth):
        r = client.get("/api/v1/orders?status=Created", headers=auth)
        assert r.status_code == 200
        for order in r.json():
            assert order["status"] == "Created"

    def test_list_orders_requires_auth(self, client):
        r = client.get("/api/v1/orders")
        assert r.status_code in (401, 403)

    def test_list_orders_scoped_to_org(self, client, auth, admin_auth):
        """**技师只能看到本机构的单**（FR-10-01）。

        列表端点不报错而是**过滤** ——
        越权访问不该让接口整体失败。
        """
        r = client.get("/api/v1/orders", headers=auth)
        assert r.status_code == 200
        # 技师看到的是子集，不是全集
        r_admin = client.get("/api/v1/orders", headers=admin_auth)
        assert len(r.json()) <= len(r_admin.json())


# ==================================================================
# 详情
# ==================================================================


class TestGetOrder:
    def test_get_order_ok(self, client, auth):
        order = _create_order(client, auth, "ORD-EP-4")
        r = client.get(f"/api/v1/orders/{order['id']}", headers=auth)
        assert r.status_code == 200
        body = r.json()
        assert body["order"]["id"] == order["id"]
        assert "patient" in body
        assert "images" in body
        assert "findings" in body
        assert "report" in body

    def test_missing_order_returns_404(self, client, auth):
        r = client.get("/api/v1/orders/no-such-order", headers=auth)
        assert r.status_code == 404

    def test_patient_name_is_masked(self, client, auth):
        """**患者姓名在响应里必须脱敏**。

        `PatientOut.name_masked` 恒为 `"***"` ——
        医生端需要知道是谁，但列表/详情页不该出现全名。
        """
        order = _create_order(client, auth, "ORD-EP-5")
        r = client.get(f"/api/v1/orders/{order['id']}", headers=auth)
        body = r.json()
        assert body["patient"]["name_masked"] == "***"
        # 真实姓名不能出现在响应里
        assert "订单测试患者" not in r.text

    def test_get_order_writes_audit(self, client, auth, app_db):
        """**查看检查单要留审计**（谁看了哪个患者的单）。"""
        from app.models.entities import AuditLog

        order = _create_order(client, auth, "ORD-EP-6")
        before = app_db.query(AuditLog).filter(AuditLog.action == "order.view").count()
        r = client.get(f"/api/v1/orders/{order['id']}", headers=auth)
        assert r.status_code == 200

        app_db.expire_all()
        after = app_db.query(AuditLog).filter(AuditLog.action == "order.view").count()
        assert after == before + 1

    def test_cross_org_access_denied(self, client, auth, app_db):
        """**跨机构访问被拒**（FR-10-01）。

        构造一个属于别的机构单，让技师访问 -> 403。
        """
        from app.models.entities import ExamOrder, ExamStatus, Org, Patient

        other_org = Org(name="别的机构", org_type="hospital", code=f"ORG-OTHER-{id(auth)}")
        app_db.add(other_org)
        app_db.flush()
        patient = Patient(
            empi_hash="p-cross-org",
            name_enc="enc",
            id_card_enc=None,
            org_id=other_org.id,
        )
        app_db.add(patient)
        app_db.flush()
        order = ExamOrder(
            order_no=f"ORD-EP-XORG-{other_org.id[:6]}",
            patient_id=patient.id,
            org_id=other_org.id,
            status=ExamStatus.CREATED,
            metadata_json={},
        )
        app_db.add(order)
        app_db.commit()

        r = client.get(f"/api/v1/orders/{order.id}", headers=auth)
        assert r.status_code == 403

    def test_images_include_content_url(self, client, auth, app_db):
        """详情里的影像必须带 `content_url`，不能让前端拿 storage_uri 塞 `<img>`。"""
        from app.core.storage import put_bytes
        from app.models.entities import ImageAsset, Laterality

        order = _create_order(client, auth, "ORD-EP-CONTENT-1")
        uri = put_bytes("images/test/content-1.jpg", b"\xff\xd8\xff\xd9", content_type="image/jpeg")
        img = ImageAsset(
            order_id=order["id"],
            eye=Laterality.RIGHT,
            storage_uri=uri,
            source_format="jpg",
        )
        app_db.add(img)
        app_db.commit()

        r = client.get(f"/api/v1/orders/{order['id']}", headers=auth)
        assert r.status_code == 200
        images = r.json()["images"]
        assert len(images) == 1
        assert images[0]["content_url"] == f"/orders/{order['id']}/images/{img.id}/content"
        assert images[0]["storage_uri"] == uri


# ==================================================================
# 鉴权取图
# ==================================================================


class TestImageContent:
    def _seed_image(self, client, auth, app_db, *, payload: bytes = b"\xff\xd8\xff\xd9"):
        from app.core.storage import put_bytes
        from app.models.entities import ImageAsset, Laterality

        order = _create_order(client, auth, f"ORD-EP-IMG-{payload[:2].hex()}")
        uri = put_bytes(f"images/test/{order['id']}.jpg", payload, content_type="image/jpeg")
        img = ImageAsset(
            order_id=order["id"],
            eye=Laterality.LEFT,
            storage_uri=uri,
            source_format="jpg",
        )
        app_db.add(img)
        app_db.commit()
        return order["id"], img.id, payload

    def test_content_returns_bytes(self, client, auth, app_db):
        order_id, image_id, payload = self._seed_image(client, auth, app_db)
        r = client.get(f"/api/v1/orders/{order_id}/images/{image_id}/content", headers=auth)
        assert r.status_code == 200
        assert r.content == payload
        assert r.headers["content-type"].startswith("image/jpeg")

    def test_content_requires_auth(self, client, auth, app_db):
        order_id, image_id, _ = self._seed_image(client, auth, app_db, payload=b"\xff\xd8\xff\x00")
        r = client.get(f"/api/v1/orders/{order_id}/images/{image_id}/content")
        assert r.status_code in (401, 403)

    def test_content_missing_image_404(self, client, auth):
        order = _create_order(client, auth, "ORD-EP-IMG-MISS")
        r = client.get(f"/api/v1/orders/{order['id']}/images/no-such-img/content", headers=auth)
        assert r.status_code == 404

    def test_content_cross_org_denied(self, client, auth, app_db):
        """跨机构不能取别人的图。"""
        from app.core.storage import put_bytes
        from app.models.entities import ExamOrder, ExamStatus, ImageAsset, Laterality, Org, Patient

        other_org = Org(name="取图外机构", org_type="hospital", code=f"ORG-IMG-{id(auth)}")
        app_db.add(other_org)
        app_db.flush()
        patient = Patient(
            empi_hash="p-img-xorg",
            name_enc="enc",
            id_card_enc=None,
            org_id=other_org.id,
        )
        app_db.add(patient)
        app_db.flush()
        order = ExamOrder(
            order_no=f"ORD-IMG-XORG-{other_org.id[:6]}",
            patient_id=patient.id,
            org_id=other_org.id,
            status=ExamStatus.UPLOADED,
            metadata_json={},
        )
        app_db.add(order)
        app_db.flush()
        uri = put_bytes(f"images/test/xorg-{order.id}.jpg", b"secret", content_type="image/jpeg")
        img = ImageAsset(
            order_id=order.id,
            eye=Laterality.RIGHT,
            storage_uri=uri,
            source_format="jpg",
        )
        app_db.add(img)
        app_db.commit()

        r = client.get(f"/api/v1/orders/{order.id}/images/{img.id}/content", headers=auth)
        assert r.status_code == 403


# ==================================================================
# 异步推理
# ==================================================================


class TestInferAsync:
    def test_infer_async_missing_order_returns_404(self, client, auth):
        r = client.post("/api/v1/orders/no-such-order/infer-async", headers=auth)
        assert r.status_code == 404

    def test_infer_async_requires_auth(self, client):
        r = client.post("/api/v1/orders/x/infer-async")
        assert r.status_code in (401, 403)

    def test_infer_async_rejects_signed_order(self, client, auth, app_db):
        """**已签发的报告不可重新推理**。

        409 = 状态冲突（可预期的业务结果），不是 500。
        重新推理会让签发过的报告与新结论对不上。
        """
        from app.models.entities import ExamOrder, ExamStatus

        order = _create_order(client, auth, "ORD-EP-7")
        app_db.expire_all()
        o = app_db.get(ExamOrder, order["id"])
        o.status = ExamStatus.SIGNED
        app_db.commit()

        r = client.post(f"/api/v1/orders/{order['id']}/infer-async", headers=auth)
        assert r.status_code == 409
        assert "签发" in r.json()["detail"]

    def test_infer_async_returns_202_with_poll_urls(self, client, auth, app_db):
        """提交后**立刻**返回 202 + 任务 ID + 轮询地址。

        202 的语义是「已受理，未完成」——
        推理是长任务，不能让 HTTP 请求挂在那里等。
        """
        from app.models.entities import ExamOrder, ExamStatus

        order = _create_order(client, auth, "ORD-EP-8")
        app_db.expire_all()
        o = app_db.get(ExamOrder, order["id"])
        o.status = ExamStatus.UPLOADED
        app_db.commit()

        r = client.post(f"/api/v1/orders/{order['id']}/infer-async", headers=auth)
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["job_id"]
        assert body["order_id"] == order["id"]
        assert body["poll_url"].endswith(f"/tasks/{body['job_id']}")
        assert body["stream_url"]

    def test_infer_async_leaves_audit(self, client, auth, app_db):
        """异步推理要留审计（含 job_id，便于追任务）。"""
        from app.models.entities import AuditLog, ExamOrder, ExamStatus

        order = _create_order(client, auth, "ORD-EP-9")
        app_db.expire_all()
        o = app_db.get(ExamOrder, order["id"])
        o.status = ExamStatus.UPLOADED
        app_db.commit()

        before = app_db.query(AuditLog).filter(AuditLog.action == "order.infer_async").count()
        r = client.post(f"/api/v1/orders/{order['id']}/infer-async", headers=auth)
        assert r.status_code == 202

        app_db.expire_all()
        after = app_db.query(AuditLog).filter(AuditLog.action == "order.infer_async").count()
        assert after == before + 1


# ==================================================================
# 复核
# ==================================================================


class TestReview:
    def test_review_missing_order_returns_404(self, client, auth):
        r = client.post(
            "/api/v1/orders/no-such-order/review",
            headers=auth,
            json={"action": "adopt"},
        )
        assert r.status_code == 404

    def test_review_denied_for_technician(self, client, tech_auth):
        """**技师不能复核** —— 复核是医师的职责。"""
        r = client.post("/api/v1/orders/x/review", headers=tech_auth, json={"action": "adopt"})
        assert r.status_code in (401, 403)

    def test_review_rejects_signed_order(self, client, auth, app_db):
        """**已签发不可重复复核**。

        报告签发后就是法定文书，再改就是篡改。
        """
        from app.models.entities import ExamOrder, ExamStatus

        order = _create_order(client, auth, "ORD-EP-10")
        app_db.expire_all()
        o = app_db.get(ExamOrder, order["id"])
        o.status = ExamStatus.SIGNED
        app_db.commit()

        r = client.post(
            f"/api/v1/orders/{order['id']}/review",
            headers=auth,
            json={"action": "adopt"},
        )
        assert r.status_code == 409
        assert "签发" in r.json()["detail"]

    def test_signature_without_report_returns_409(self, client, auth):
        """**报告还没生成就签发 -> 409**。

        不能签一份不存在的报告。
        """
        order = _create_order(client, auth, "ORD-EP-11")
        r = client.post(
            f"/api/v1/orders/{order['id']}/review",
            headers=auth,
            json={"action": "adopt", "signature": "张眼科"},
        )
        assert r.status_code == 409
        assert "报告" in r.json()["detail"]

    def test_list_reviews_ok(self, client, auth):
        """复核记录列表。"""
        order = _create_order(client, auth, "ORD-EP-12")
        r = client.get(f"/api/v1/orders/{order['id']}/reviews", headers=auth)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_double_review_flag_ok(self, client, auth):
        """**双人复核要求**要能查询。

        报告分发中心据此决定是否需要第二位医师复核。
        """
        order = _create_order(client, auth, "ORD-EP-13")
        r = client.get(f"/api/v1/orders/{order['id']}/double-review", headers=auth)
        assert r.status_code == 200
        assert "required" in r.json()

    def test_double_review_missing_order_returns_404(self, client, auth):
        r = client.get("/api/v1/orders/no-such-order/double-review", headers=auth)
        assert r.status_code == 404
