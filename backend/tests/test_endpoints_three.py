"""端点层补测：3D 可视化（FR-12-08 / PRD §18.7）。

## 为什么这个模块值得测

3D 模块的**业务逻辑很薄**（映射病灶到球面坐标），
但**合规护栏很厚**：

- 3D 模块**无诊断输出接口** —— 只提供可视化数据与患教文案（PRD §18.7）
- 全场景必须带「示意可视化，不用于诊断与测量」标识
- 涉及患者影像 -> 必须鉴权、必须留审计痕迹

「逻辑薄」不等于「不该测」——
恰恰因为逻辑薄，**约束是否被守住**就成了唯一的风险点。

## 数据落库

用 `app_db`（与 `client` **同一个数据库**）而不是 `conftest.db` ——
后者走独立引擎，端点里的 `get_db` 读不到那里的数据。
"""

from __future__ import annotations

import pytest

# ------------------------------------------------------------------
# 夹具
# ------------------------------------------------------------------


@pytest.fixture()
def app_db(client):
    """与 `client` 同库的会话（端点用例必须用这个）。

    用例结束后删掉本模块造出来的行（订单号前缀 `ORD-THREE-`），
    避免污染共享的 session 级 client 库。
    """
    from app.core.db import SessionLocal
    from app.models.entities import ExamOrder

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        try:
            session.query(ExamOrder).filter(ExamOrder.order_no.like("ORD-THREE-%")).delete(
                synchronize_session=False
            )
            session.commit()
        except Exception:
            session.rollback()


@pytest.fixture()
def order_factory(app_db):
    """建一个检查单 + 推理结果，返回 order。"""

    def _make(order_no: str, *, dr_grade: int = 2, lesions=None, with_findings=True):
        from app.models.entities import (
            ExamOrder,
            ExamStatus,
            InferenceResult,
            Patient,
        )

        patient = Patient(
            empi_hash=f"p-{order_no}",
            name_enc="enc-test",
            id_card_enc=None,
        )
        app_db.add(patient)
        app_db.flush()

        order = ExamOrder(
            order_no=order_no,
            patient_id=patient.id,
            status=ExamStatus.SIGNED if with_findings else ExamStatus.CREATED,
            metadata_json={},
        )
        app_db.add(order)
        app_db.flush()

        if with_findings:
            app_db.add(
                InferenceResult(
                    order_id=order.id,
                    image_id=f"img-{order_no}",
                    model_version="m1",
                    kb_version="k1",
                    engine="heuristic",
                    dr_grade=dr_grade,
                    lesions=lesions if lesions is not None else [],
                    latency_ms=10,
                )
            )
        app_db.commit()
        return order

    return _make


# ------------------------------------------------------------------
# demo
# ------------------------------------------------------------------


class TestThreeDemo:
    def test_demo_returns_scene(self, client, auth):
        r = client.get("/api/v1/three/demo/2", headers=auth)
        assert r.status_code == 200
        assert isinstance(r.json(), dict)

    def test_demo_validates_grade_range(self, client, auth):
        """分级越界 -> 422。

        分级只有 0..4。越界不能「就近取整」——
        那会让报告里的分级和三维视图对不上。
        """
        for bad in (-1, 5, 99):
            r = client.get(f"/api/v1/three/demo/{bad}", headers=auth)
            assert r.status_code == 422, bad

    def test_demo_accepts_boundary_grades(self, client, auth):
        """0 和 4 都是合法边界。"""
        for good in (0, 4):
            r = client.get(f"/api/v1/three/demo/{good}", headers=auth)
            assert r.status_code == 200, good

    def test_demo_is_public(self, client):
        """**demo 端点不要求鉴权** —— 它返回的是**合成演示数据**，不含任何患者信息。

        这与 `/three/order/{id}`（真实病例）不同：
        后者必须鉴权。

        这里显式记录这个区分，避免以后有人「顺手」给 demo
        也加上鉴权，导致产品演示页打不开。
        """
        r = client.get("/api/v1/three/demo/2")
        assert r.status_code == 200
        body = r.json()
        assert body["is_demo"] is True
        # 演示数据必须明确标注为非真实病例
        assert "非真实病例" in body["watermark"]


# ------------------------------------------------------------------
# order scene
# ------------------------------------------------------------------


class TestThreeOrderScene:
    def test_missing_order_returns_404(self, client, auth):
        r = client.get("/api/v1/three/order/nonexistent-order", headers=auth)
        assert r.status_code == 404

    def test_order_without_findings_returns_409(self, client, auth, order_factory):
        """**没有推理结果的检查单 -> 409**，不是 404、也不是空场景。

        404 的语义是「不存在」，409 是「存在但状态不允许」。
        检查单确实存在，只是还没推理完 —— 用 409 才不会让前端
        误以为单子丢了而重新开单。
        """
        order = order_factory("ORD-THREE-409", with_findings=False)
        r = client.get(f"/api/v1/three/order/{order.id}", headers=auth)
        assert r.status_code == 409

    def test_scene_carries_watermark(self, client, auth, order_factory):
        """**必须带「不用于诊断与测量」标识**。

        这是合规护栏（PRD §18.7）——
        三维示意视图绝不能被当成诊断依据。
        """
        order = order_factory(
            "ORD-THREE-WM",
            dr_grade=2,
            lesions=[{"type": "MA", "x": 0.5, "y": 0.5, "w": 0.1, "h": 0.1}],
        )
        r = client.get(f"/api/v1/three/order/{order.id}", headers=auth)
        assert r.status_code == 200
        body = r.json()
        assert body["watermark"] == "示意可视化，不用于诊断与测量"
        assert body["is_demo"] is False
        assert body["dr_grade"] == 2

    def test_scene_does_not_return_diagnosis(self, client, auth, order_factory):
        """**3D 响应里不得含诊断结论字段**。

        PRD §18.7：3D 模块无诊断输出接口。
        只给可视化数据与患教文案。
        """
        order = order_factory("ORD-THREE-NODIAG", dr_grade=3)
        r = client.get(f"/api/v1/three/order/{order.id}", headers=auth)
        assert r.status_code == 200
        body = r.json()
        # 允许分级与病灶（可视化所需），但**不允许**诊断/建议字段
        for forbidden in ("diagnosis", "recommendation", "advice", "conclusion"):
            assert forbidden not in body, f"3D 响应含诊断类字段: {forbidden}"

    def test_scene_uses_worst_grade(self, client, auth, app_db, order_factory):
        """**多只眼时取最重的一侧**。

        双眼分级不一致时，报告与三维视图必须口径一致 ——
        否则医生会看到「右眼 1 级」的示意图，
        而报告结论写的是「双眼 3 级」。
        """
        from app.models.entities import InferenceResult

        order = order_factory("ORD-THREE-WORST", dr_grade=1)

        # 再加一只眼，分级更重
        app_db.add(
            InferenceResult(
                order_id=order.id,
                image_id="img-ORD-THREE-WORST-2",
                model_version="m1",
                kb_version="k1",
                engine="heuristic",
                dr_grade=4,
                lesions=[],
                latency_ms=10,
            )
        )
        app_db.commit()

        r = client.get(f"/api/v1/three/order/{order.id}", headers=auth)
        assert r.status_code == 200
        assert r.json()["dr_grade"] == 4

    def test_scene_writes_audit(self, client, auth, app_db, order_factory):
        """**查看 3D 视图必须留审计痕迹**。

        审计员要能回答「谁在什么时候看了哪个患者的影像」。
        """
        from app.models.entities import AuditLog

        order = order_factory("ORD-THREE-AUDIT", dr_grade=1)
        r = client.get(f"/api/v1/three/order/{order.id}", headers=auth)
        assert r.status_code == 200

        logs = app_db.query(AuditLog).filter(AuditLog.action == "three.view").all()
        assert logs, "3D 视图未写入审计日志"
        assert any(log.resource_id == order.id for log in logs)

    def test_scene_requires_auth(self, client, order_factory):
        order = order_factory("ORD-THREE-NOAUTH", dr_grade=1)
        r = client.get(f"/api/v1/three/order/{order.id}")
        assert r.status_code in (401, 403)


# ------------------------------------------------------------------
# lesion explain
# ------------------------------------------------------------------


class TestThreeLesionExplain:
    def test_explain_returns_answer(self, client, auth):
        """病灶解释走 RAG，返回答案与引用。"""
        r = client.get("/api/v1/three/lesion/MA/explain", headers=auth)
        assert r.status_code == 200
        body = r.json()
        assert body["lesion_type"] == "MA"
        assert "answer" in body
        assert "citations" in body

    def test_explain_accepts_audience(self, client, auth):
        """面向患者的文案与面向医生的不同。"""
        r = client.get("/api/v1/three/lesion/MA/explain?audience=patient", headers=auth)
        assert r.status_code == 200
        assert r.json()["lesion_type"] == "MA"

    def test_explain_requires_auth(self, client):
        r = client.get("/api/v1/three/lesion/MA/explain")
        assert r.status_code in (401, 403)
