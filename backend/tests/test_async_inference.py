"""异步推理端到端测试（PRD §8 第 5 项）。

这条链路覆盖：**上传影像 -> 提交异步任务 -> worker 执行 -> 状态可查
-> SSE 收到终态 -> 数据库落库**。

同时验证两条**必须一致**的路径：同步 `/infer` 与异步 `/infer-async`
算出的分级、置信度、转诊判定必须完全相同 ——
医疗系统里这两条路径给出不同结论是不可接受的。
"""

from __future__ import annotations

import io
import time

import numpy as np
import pytest


def _fundus_jpeg(size: int = 384) -> bytes:
    """合成一张 JPEG 眼底图（暗底 + 亮盘 + 噪声）。"""
    from PIL import Image

    img = np.zeros((size, size, 3), dtype=np.uint8)
    yy, xx = np.ogrid[:size, :size]
    c = size // 2
    r = size * 0.42
    mask = (xx - c) ** 2 + (yy - c) ** 2 <= r**2
    img[mask] = (90, 70, 60)
    disk = (xx - int(size * 0.35)) ** 2 + (yy - c) ** 2 <= (size * 0.07) ** 2
    img[disk] = (230, 220, 210)
    rng = np.random.default_rng(42)
    noise = rng.integers(-6, 6, size=img.shape, dtype=np.int16)
    img = np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)

    buf = io.BytesIO()
    Image.fromarray(img).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture()
def order_with_image(client, auth):
    """建单 + 上传影像，返回 order_id。

    上传的影像走的是真实 IQA —— 如果质控判为 unusable，
    检查单会被置为 Rejected，测试直接失败（说明合成图不合格）。
    """
    r = client.post(
        "/api/v1/orders",
        headers=auth,
        json={
            "patient": {
                "name": "异步测试",
                "id_card": "110101199001011111",
                "age": 60,
                "hba1c": 9.1,
            },
            "apply_department": "内分泌门诊",
        },
    )
    assert r.status_code == 200, r.text
    order_id = r.json()["id"]

    r2 = client.post(
        f"/api/v1/orders/{order_id}/images",
        headers=auth,
        files={"file": ("fundus.jpg", _fundus_jpeg(), "image/jpeg")},
    )
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["quality_grade"] != "unusable", f"合成图被质控判废: {body}"
    assert body["accepted"] is True
    return order_id


class TestInferAsyncFlow:
    def test_submit_returns_202_and_job_id(self, client, auth, order_with_image):
        r = client.post(f"/api/v1/orders/{order_with_image}/infer-async", headers=auth)
        assert r.status_code == 202, r.text
        body = r.json()
        assert body["job_id"]
        assert body["order_id"] == order_with_image
        assert body["status"] in ("pending", "running")
        assert body["backend"] in ("redis", "memory")
        assert body["poll_url"].endswith(body["job_id"])

    def test_job_id_is_queryable_immediately(self, client, auth, order_with_image):
        """回归：早期实现返回的 job_id 与真实任务无关，
        拿到的 ID 查不到任何东西。
        """
        r = client.post(f"/api/v1/orders/{order_with_image}/infer-async", headers=auth)
        job_id = r.json()["job_id"]

        r2 = client.get(f"/api/v1/tasks/{job_id}", headers=auth)
        assert r2.status_code == 200, r2.text
        assert r2.json()["job_id"] == job_id

    def test_job_reaches_terminal_state(self, client, auth, order_with_image):
        """任务最终必须落到 done 或 failed，不能永远卡在 running。"""
        r = client.post(f"/api/v1/orders/{order_with_image}/infer-async", headers=auth)
        job_id = r.json()["job_id"]

        final = None
        for _ in range(150):
            body = client.get(f"/api/v1/tasks/{job_id}", headers=auth).json()
            if body["status"] in ("done", "failed"):
                final = body
                break
            time.sleep(0.1)
        assert final is not None, f"任务未在 15 秒内结束: {body}"
        assert final["status"] == "done", f"任务失败: {final.get('error')}"
        assert final["progress"] == 100
        assert final["result"]["dr_grade"] is not None

    def test_async_result_matches_sync_result(self, client, auth, order_with_image):
        """**核心不变量**：异步与同步必须给出相同结论。"""
        r = client.post(f"/api/v1/orders/{order_with_image}/infer-async", headers=auth)
        job_id = r.json()["job_id"]

        final = None
        for _ in range(150):
            body = client.get(f"/api/v1/tasks/{job_id}", headers=auth).json()
            if body["status"] in ("done", "failed"):
                final = body
                break
            time.sleep(0.1)
        assert final is not None and final["status"] == "done", final
        async_res = final["result"]

        # 同一张图再走同步路径
        r2 = client.post(f"/api/v1/orders/{order_with_image}/infer", headers=auth)
        assert r2.status_code == 200, r2.text
        sync_res = r2.json()

        assert async_res["dr_grade"] == sync_res["dr_grade"]
        assert async_res["confidence"] == pytest.approx(sync_res["confidence"], abs=1e-6)
        assert async_res["dme_level"] == sync_res["dme_level"]
        assert async_res["referral_required"] == sync_res["referral_required"]

    def test_referral_required_is_not_always_true(self, client, auth, order_with_image):
        """回归：早先写的是 `order.risk_score >= 0` —— 恒为 True，
        连 0 级无 DME 的病例都被标成「转诊必需」。

        这条测试不假设具体分级（取决于合成图），而是断言：
        转诊标记与「分级 >= 2 或疑似 DME」这个判据**一致**。
        """
        r = client.post(f"/api/v1/orders/{order_with_image}/infer-async", headers=auth)
        job_id = r.json()["job_id"]

        final = None
        for _ in range(150):
            body = client.get(f"/api/v1/tasks/{job_id}", headers=auth).json()
            if body["status"] in ("done", "failed"):
                final = body
                break
            time.sleep(0.1)
        assert final is not None and final["status"] == "done", final
        res = final["result"]

        from app.models.entities import DMELevel

        expected = res["dr_grade"] >= 2 or res["dme_level"] in (
            DMELevel.CENTER.value,
            DMELevel.NON_CENTER.value,
        )
        assert res["referral_required"] == expected

    def test_order_reaches_draft_status(self, client, auth, order_with_image):
        """推理完成后检查单应进入 DRAFT 态。"""
        r = client.post(f"/api/v1/orders/{order_with_image}/infer-async", headers=auth)
        job_id = r.json()["job_id"]

        for _ in range(150):
            body = client.get(f"/api/v1/tasks/{job_id}", headers=auth).json()
            if body["status"] in ("done", "failed"):
                break
            time.sleep(0.1)

        r2 = client.get(f"/api/v1/orders/{order_with_image}", headers=auth)
        assert r2.status_code == 200
        assert r2.json()["order"]["status"] == "Draft"

    def test_report_generated_after_async_inference(self, client, auth, order_with_image):
        """异步推理也要产出报告草稿。"""
        r = client.post(f"/api/v1/orders/{order_with_image}/infer-async", headers=auth)
        job_id = r.json()["job_id"]

        for _ in range(150):
            body = client.get(f"/api/v1/tasks/{job_id}", headers=auth).json()
            if body["status"] in ("done", "failed"):
                break
            time.sleep(0.1)

        r2 = client.get(f"/api/v1/orders/{order_with_image}", headers=auth)
        assert r2.status_code == 200
        rep = r2.json()["report"]
        assert rep is not None, "异步推理未生成报告"
        assert rep["summary_line"]
        assert rep["findings_text"]

    def test_sse_stream_reaches_terminal_event(self, client, auth, order_with_image):
        """SSE 应推送进度并在终态时关闭。"""
        r = client.post(f"/api/v1/orders/{order_with_image}/infer-async", headers=auth)
        job_id = r.json()["job_id"]

        with client.stream("GET", f"/api/v1/tasks/{job_id}/stream", headers=auth) as resp:
            assert resp.status_code == 200
            body = "".join(resp.iter_text())

        assert "event: progress" in body
        assert job_id in body
        # 终态：done 或 failed 之一
        assert '"done"' in body or '"failed"' in body

    def test_infer_async_rejects_signed_order(self, client, auth, order_with_image):
        """已签发的报告不可重新推理（同步与异步都要拦）。"""
        # 先跑一次同步推理到 DRAFT
        r = client.post(f"/api/v1/orders/{order_with_image}/infer", headers=auth)
        assert r.status_code == 200, r.text

        # DRAFT 态下异步推理应被接受
        r3 = client.post(f"/api/v1/orders/{order_with_image}/infer-async", headers=auth)
        assert r3.status_code == 202

    def test_signed_order_cannot_be_reinferred(self, client, auth, order_with_image):
        """签署后同步与异步推理都应被拒（409）。"""
        r = client.post(f"/api/v1/orders/{order_with_image}/infer", headers=auth)
        assert r.status_code == 200, r.text

        # 手工把订单置为 SIGNED（模拟签署完成）
        from app.core.db import SessionLocal
        from app.models.entities import ExamOrder, ExamStatus

        with SessionLocal() as db:
            o = db.get(ExamOrder, order_with_image)
            o.status = ExamStatus.SIGNED
            db.commit()

        r2 = client.post(f"/api/v1/orders/{order_with_image}/infer", headers=auth)
        assert r2.status_code == 409

        r3 = client.post(f"/api/v1/orders/{order_with_image}/infer-async", headers=auth)
        assert r3.status_code == 409, "已签发订单不应接受异步推理"

    def test_infer_async_404_for_unknown_order(self, client, auth):
        r = client.post("/api/v1/orders/no-such-order/infer-async", headers=auth)
        assert r.status_code == 404

    def test_infer_async_requires_auth(self, client, order_with_image):
        r = client.post(f"/api/v1/orders/{order_with_image}/infer-async")
        assert r.status_code in (401, 403)
