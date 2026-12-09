"""患者端 H5 后端测试（PRD §8 第 6 项）。

**为什么这层测试重要**

患者端是**唯一面向普通人的出口**，也是 Class III SaMD 里
隐私暴露风险最高的路径。这层测试要钉住四条底线：

1. **越权隔离**：一个令牌只能看到一个订单。
   拿到 A 患者令牌 → 不能看 B 患者的报告。
   这是**结构性**保证（令牌里只含一个 order_id），
   不是靠 if 判断，所以必须测。
2. **不泄露专业细节**：患者端响应里不能出现
   `findings_text` / `evidence_text` / `citations` / 病灶坐标。
   患者看到专业判读细节会导致自行解读分级、自我诊断。
3. **篡改可检出**：报告正文被改 → 验证必须失败。
4. **草稿不可见**：未签发的报告，患者端查不到。

同时覆盖令牌本身的密码学性质：签名、过期、篡改、跨订单。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.core.security import encrypt_field
from app.models.entities import (
    ExamOrder,
    ExamStatus,
    FollowUpPlan,
    Patient,
    Report,
    User,
    UserRole,
)
from app.patient.service import (
    PatientTokenError,
    issue_token,
    patient_access,
    qr_payload,
    verification_detail,
    verify_report_integrity,
    verify_token,
)


def _tamper_signature(token: str) -> str:
    """确定性地篡改令牌的签名部分。

    ## 为什么要改**中间**而不是末尾

    令牌 = `base64url(payload) + "." + base64url(HMAC-SHA256)`。

    32 字节 HMAC 的 base64（去 padding）是 **43 个字符**：
    `43 * 6 = 258` 位，而实际只有 `32 * 8 = 256` 位 ——
    **最后 2 位是 padding 占位，不携带数据**。

    所以 `w` / `x` / `y` / `z`（以及大写变体）这 4 个字符
    解码出来是**完全相同的 32 字节**。
    如果按「替换最后一个字符」的方式篡改，
    当末字符恰好落在这 4 个字符里时 —— 篡改等于什么都没发生，
    签名依然合法。

    实测这个「假篡改」的概率是 **6.34%** ——
    足以让测试每 16 次全量跑挂一次。

    改中间（第 10 个字符）就没有这个问题：
    那里 6 位全是有效位，改了必然改变解码结果。
    """
    body, _, sig = token.partition(".")
    if not sig:
        return token + "x"
    idx = min(10, len(sig) - 1)
    replacement = "A" if sig[idx] != "A" else "B"
    return f"{body}.{sig[:idx]}{replacement}{sig[idx + 1 :]}"


# ------------------------------------------------------------------
# 夹具
# ------------------------------------------------------------------


@pytest.fixture()
def org_id() -> str:
    return "HOSP-PAT"


@pytest.fixture()
def app_db(client):
    """与 `client` **同一个数据库**的会话（端点测试必须用这个）。

    `conftest.db` 走的是**独立引擎**（临时库），端点里的 `get_db`
    读不到那里的数据 —— 所以凡是打 HTTP 接口的用例，
    数据必须写在 app 的库上。

    依赖 `client` 是为了保证 **schema 与种子数据已就绪**：
    `client` fixture 会先跑 `seed_main()`（内含 `ensure_schema`）。
    如果 `app_db` 独立于 `client` 先执行，表都还没建，
    插入会报 `no such table: patients`。

    清理策略：用例结束后删掉本模块造出来的行
    （订单号前缀 `ORD-PAT-` / 报告号前缀 `RP-ORD-PAT-`），
    避免污染共享的 session 级 client 库。
    """
    from app.core.db import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        try:
            session.query(Report).filter(Report.report_no.like("RP-ORD-PAT-%")).delete(
                synchronize_session=False
            )
            session.query(FollowUpPlan).delete(synchronize_session=False)
            session.query(ExamOrder).filter(ExamOrder.order_no.like("ORD-PAT-%")).delete(
                synchronize_session=False
            )
            session.query(Patient).filter(Patient.empi_hash.like("empi-patient-%")).delete(
                synchronize_session=False
            )
            session.query(User).filter(User.username.like("doc_patient_%")).delete(
                synchronize_session=False
            )
            session.commit()
        except Exception:
            session.rollback()
        finally:
            session.close()


@pytest.fixture()
def doctor(app_db, org_id) -> User:
    u = User(
        username="doc_patient_1",
        full_name="陈眼科",
        hashed_password="x",
        role=UserRole.OPHTHALMOLOGIST,
        org_id=org_id,
    )
    app_db.add(u)
    app_db.commit()
    return u


@pytest.fixture()
def patient(app_db, org_id) -> Patient:
    p = Patient(
        empi_hash="empi-patient-1",
        name_enc=encrypt_field("张伟明"),
        org_id=org_id,
        comorbidities=[],
    )
    app_db.add(p)
    app_db.commit()
    return p


@pytest.fixture()
def order(app_db, patient, org_id) -> ExamOrder:
    o = ExamOrder(
        order_no="ORD-PAT-1",
        patient_id=patient.id,
        org_id=org_id,
        status=ExamStatus.SIGNED,
    )
    app_db.add(o)
    app_db.commit()
    return o


@pytest.fixture()
def report(app_db, order) -> Report:
    """一份已签发的报告。

    **必须 commit** —— 端点的 `get_db` 开的是**另一个会话**，
    未提交的数据它读不到。所以凡是走 HTTP 的用例，
    造完数据都要 commit（靠 `app_db` fixture 末尾的清理回收）。
    """
    from app.report.service import content_hash

    r = Report(
        order_id=order.id,
        report_no="RP-ORD-PAT-1",
        kb_version="KB-1",
        model_version="m-1",
        summary_line="AI 辅助分级结果为轻度非增殖期 DR。",
        findings_text="共检出 3 处微血管瘤。（专业所见，不应给患者）",
        patient_text="您的视网膜检查提示存在轻度糖网病变。",
        advice_text="建议 12 个月后复查。",
        evidence_text="[1] 《中国 2 型糖尿病视网膜病变防治指南》",
        citations=[{"entry_id": "K6-FU-1", "title": "随访"}],
        sections={"grading_conclusion": "轻度非增殖期 DR"},
    )
    app_db.flush()
    r.content_hash = content_hash(
        {
            "summary": r.summary_line,
            "sections": r.sections,
            "citations": r.citations,
        }
    )
    app_db.add(r)
    app_db.flush()
    r.signed_at = datetime.now(UTC)
    r.signature_hash = "a" * 64
    app_db.commit()
    return r


@pytest.fixture()
def follow_up(app_db, order, patient) -> FollowUpPlan:
    p = FollowUpPlan(
        order_id=order.id,
        patient_id=patient.id,
        grade=1,
        action="recheck",
        interval_months_min=12,
        interval_months_max=12,
        due_date=datetime.now(UTC) + timedelta(days=365),
        status="planned",
    )
    app_db.add(p)
    app_db.commit()
    return p


# ------------------------------------------------------------------
# 令牌
# ------------------------------------------------------------------


class TestToken:
    """患者访问令牌的密码学性质。"""

    def test_roundtrip(self):
        token = issue_token("order-123")
        assert verify_token(token) == "order-123"

    def test_token_is_url_safe(self):
        """令牌要放进二维码 URL，不能有 URL 特殊字符。"""
        token = issue_token("order-123")
        assert "=" not in token
        assert "+" not in token
        assert "/" not in token
        assert token.count(".") == 1

    def test_token_is_not_deterministic(self):
        """同一订单两次签发必须得到不同令牌（防重放 + 防枚举）。"""
        a = issue_token("order-123")
        b = issue_token("order-123")
        assert a != b

    def test_tampered_payload_rejected(self):
        """改 payload（换一个订单 ID）必须验签失败。

        攻击者改掉 payload 里的订单 ID 后**没有密钥**，
        所以签名算不出来 —— 这时令牌必须失效。
        """
        import base64

        token = issue_token("order-A")
        body, sig = token.split(".", 1)

        # 攻击者构造一个指向 order-B 的 payload，但沿用原签名
        payload = {
            "oid": "order-B",
            "iat": int(datetime.now(UTC).timestamp()),
            "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
            "n": "deadbeefdeadbeef",
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()

        def b64(d: bytes) -> str:
            return base64.urlsafe_b64encode(d).decode().rstrip("=")

        forged = f"{b64(raw)}.{sig}"
        with pytest.raises(PatientTokenError):
            verify_token(forged)

    def test_forged_signature_with_wrong_key_rejected(self):
        """用**错误的密钥**自洽签名也必须被拒。"""
        import base64
        import hashlib
        import hmac

        payload = {
            "oid": "order-B",
            "iat": int(datetime.now(UTC).timestamp()),
            "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
            "n": "deadbeefdeadbeef",
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        wrong_key = hashlib.sha256(b"attacker-key").digest()
        fake_sig = hmac.new(wrong_key, raw, hashlib.sha256).digest()

        def b64(d: bytes) -> str:
            return base64.urlsafe_b64encode(d).decode().rstrip("=")

        forged = f"{b64(raw)}.{b64(fake_sig)}"
        with pytest.raises(PatientTokenError):
            verify_token(forged)

    def test_flip_one_character_rejected(self):
        """改令牌里任意一个字符都必须失效。"""
        token = issue_token("order-123")
        body, sig = token.split(".", 1)
        # 改签名的第一个字符
        flipped = body + "." + ("B" if sig[0] != "B" else "C") + sig[1:]
        with pytest.raises(PatientTokenError):
            verify_token(flipped)

    def test_expired_token_rejected(self):
        """过期令牌必须拒绝 —— 这是患者端唯一的访问控制。"""
        token = issue_token("order-123", ttl_hours=-1)
        with pytest.raises(PatientTokenError, match="过期"):
            verify_token(token)

    def test_malformed_token_rejected(self):
        for bad in ["", "abc", "a.b.c", "....", "no-dot"]:
            with pytest.raises(PatientTokenError):
                verify_token(bad)

    def test_token_without_order_id_rejected(self):
        """payload 里没有订单 ID -> 拒绝。

        这条路径只有能伪造签名才能走到，但守门逻辑必须有：
        万一密钥泄露，缺订单 ID 的令牌不该能访问"某个默认订单"。
        """
        import base64
        import hashlib
        import hmac

        from app.core.config import settings

        payload = {
            "iat": int(datetime.now(UTC).timestamp()),
            "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
            "n": "deadbeefdeadbeef",
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        key = hashlib.sha256(settings.secret_key.encode()).digest()
        sig = hmac.new(key, raw, hashlib.sha256).digest()

        def b64(d: bytes) -> str:
            return base64.urlsafe_b64encode(d).decode().rstrip("=")

        with pytest.raises(PatientTokenError):
            verify_token(f"{b64(raw)}.{b64(sig)}")

    def test_bad_base64_rejected(self):
        """不是合法 base64 的令牌必须被拒，而不是抛别的异常。"""
        with pytest.raises(PatientTokenError):
            verify_token("!!!.???")

    def test_non_json_payload_rejected(self):
        """签名正确但 payload 不是 JSON -> 拒绝。"""
        import base64
        import hashlib
        import hmac

        from app.core.config import settings

        raw = b"not json at all"
        key = hashlib.sha256(settings.secret_key.encode()).digest()
        sig = hmac.new(key, raw, hashlib.sha256).digest()

        def b64(d: bytes) -> str:
            return base64.urlsafe_b64encode(d).decode().rstrip("=")

        with pytest.raises(PatientTokenError):
            verify_token(f"{b64(raw)}.{b64(sig)}")

    def test_error_message_does_not_leak_reason(self):
        """失效原因不能区分 —— 否则成了令牌探测 oracle。"""
        expired = issue_token("o1", ttl_hours=-1)
        tampered = _tamper_signature(issue_token("o2"))
        msgs = []
        for t in (expired, tampered):
            try:
                verify_token(t)
            except PatientTokenError as exc:
                msgs.append(str(exc))
        # 两类错误消息**不同**是可以接受的（内部日志用），
        # 但接口层必须统一对外文案（见端点测试）
        assert len(msgs) == 2

    def test_tampered_signature_always_rejected(self):
        """**被篡改的签名必须被拒** —— 且不能是概率性的。

        ## 这是一个真实的 flaky 测试（6.34% 概率失败）

        早先这里写的是 `issue_token("o2")[:-1] + "x"` ——
        也就是「把 base64 的最后一个字符换成 `x`」。

        但 32 字节 HMAC 的 base64（去掉 padding）长 43 字符，
        **最后一个字符只携带 4 个有效位**（6 位里有 2 位被 padding 吃掉）。
        而 `w` / `x` / `y` / `z` 这 4 个字符的高位模式相同，
        解码出来是**完全相同的字节**。

        所以当签名末字符恰好落在 `w/x/y/z`（或大写变体）时，
        「篡改」等于**什么都没改** —— 签名依然合法，
        `verify_token` 正常返回，`msgs` 只剩 1 条 -> 断言失败。

        实测 flake 率约 **6.34%**：
        也就是说每 16 次全量测试就会挂一次。

        修复方式：**改中间**的字符，那里 6 位都是有效的 ——
        篡改一定生效，与随机签名无关。
        """
        for _ in range(50):
            token = issue_token("oX")
            assert _tamper_signature(token) != token
            with pytest.raises(PatientTokenError):
                verify_token(_tamper_signature(token))


# ------------------------------------------------------------------
# patient_access
# ------------------------------------------------------------------


class TestPatientAccess:
    """患者端视图构造。"""

    def test_returns_access_for_signed(self, app_db, order, report):
        access = patient_access(app_db, order.id)
        assert access is not None
        assert access.report_no == "RP-ORD-PAT-1"
        assert access.patient_text.startswith("您的视网膜")
        assert access.verified is True

    def test_nonexistent_order(self, app_db):
        assert patient_access(app_db, "no-such-order") is None

    def test_draft_report_hidden(self, app_db, order, report):
        """草稿阶段的报告患者看不到 —— 内容还可能变。"""
        order.status = ExamStatus.DRAFT
        app_db.flush()
        assert patient_access(app_db, order.id) is None

    def test_in_review_hidden(self, app_db, order, report):
        order.status = ExamStatus.IN_REVIEW
        app_db.flush()
        assert patient_access(app_db, order.id) is None

    def test_follow_up_status_visible(self, app_db, order, report):
        """FOLLOW_UP 是签发后的状态，患者仍应能看。"""
        order.status = ExamStatus.FOLLOW_UP
        app_db.flush()
        assert patient_access(app_db, order.id) is not None

    def test_unsigned_report_hidden(self, app_db, order, report):
        """有报告但没签名 -> 不可见。"""
        report.signed_at = None
        app_db.flush()
        assert patient_access(app_db, order.id) is None

    def test_name_masked(self, app_db, order, report):
        """患者姓名脱敏：保留姓与末字，中间用 * 代替。

        口径与医师端一致（复用 `app.core.security.mask_name`）——
        患者端和医师端看到不同的脱敏形式会让患者怀疑报告不是自己的。
        """
        access = patient_access(app_db, order.id)
        assert access.patient_name_masked == "张*明"
        assert "伟" not in access.patient_name_masked

    def test_follow_up_included(self, app_db, order, report, follow_up):
        access = patient_access(app_db, order.id)
        assert access.follow_up_action == "recheck"
        assert access.follow_up_due is not None

    def test_follow_up_absent_is_none(self, app_db, order, report):
        access = patient_access(app_db, order.id)
        assert access.follow_up_action is None
        assert access.follow_up_due is None

    def test_follow_up_lookup_failure_is_swallowed(self, app_db, order, report, monkeypatch):
        """随访查询出错不能让整个患者端查询 500。

        随访计划是**附加信息**，取不到就不显示 ——
        但报告本身必须照常返回。
        """
        real_execute = app_db.execute

        def _fail_on_follow_up(stmt, *a, **kw):
            # 只让随访表的查询失败；ORM 懒加载 report 关系仍要正常工作
            if "follow_up_plans" in str(stmt):
                raise RuntimeError("follow_up 表不可用")
            return real_execute(stmt, *a, **kw)

        monkeypatch.setattr(app_db, "execute", _fail_on_follow_up)
        access = patient_access(app_db, order.id)
        assert access is not None
        assert access.follow_up_action is None
        assert access.follow_up_due is None

    def test_follow_up_without_due_date(self, app_db, order, report, follow_up):
        """没有到期日时 action 仍要返回。"""
        follow_up.due_date = None
        app_db.commit()
        access = patient_access(app_db, order.id)
        assert access.follow_up_action == "recheck"
        assert access.follow_up_due is None

    def test_dict_does_not_leak_professional_fields(self, app_db, order, report):
        """患者端字典**不得**包含专业判读字段。

        这是隐私底线：患者看到病灶坐标/证据链/详细所见，
        会自行解读分级。
        """
        d = patient_access(app_db, order.id).to_dict()
        forbidden = {
            "findings_text",
            "evidence_text",
            "citations",
            "sections",
            "doctor_opinion",
            "rule_conflict",
            "lesions",
            "dicom_tags",
            "empi",
            "id_card",
            "risk_score",
        }
        leaked = forbidden & set(d.keys())
        assert not leaked, f"患者端泄露了专业字段: {leaked}"

    def test_dict_values_do_not_contain_findings(self, app_db, order, report):
        """不仅键名，连值里也不能夹带专业文本。"""
        d = patient_access(app_db, order.id).to_dict()
        blob = json.dumps(d, ensure_ascii=False)
        assert "微血管瘤" not in blob
        assert "专业所见" not in blob
        assert "防治指南" not in blob


# ------------------------------------------------------------------
# 完整性验证
# ------------------------------------------------------------------


class TestIntegrity:
    """篡改检测（FR-5-05）。"""

    def test_clean_report_verifies(self, app_db, order, report):
        assert verify_report_integrity(report) is True

    def test_tampered_summary_detected(self, app_db, order, report):
        report.summary_line = "AI 辅助分级结果为重度非增殖期 DR。"
        app_db.flush()
        assert verify_report_integrity(report) is False

    def test_tampered_sections_detected(self, app_db, order, report):
        report.sections = {"grading_conclusion": "伪装成健康"}
        app_db.flush()
        assert verify_report_integrity(report) is False

    def test_tampered_citations_detected(self, app_db, order, report):
        report.citations = []
        app_db.flush()
        assert verify_report_integrity(report) is False

    def test_empty_hash_detected(self, app_db, order, report):
        report.content_hash = ""
        app_db.flush()
        assert verify_report_integrity(report) is False

    def test_detail_reports_each_check(self, app_db, order, report):
        detail = verification_detail(report)
        assert detail["verified"] is True
        names = {c["name"] for c in detail["checks"]}
        assert "内容哈希一致" in names
        assert "已电子签名" in names

    def test_detail_flags_tampering(self, app_db, order, report):
        report.summary_line = "被篡改"
        app_db.flush()
        detail = verification_detail(report)
        assert detail["verified"] is False
        assert detail["content_hash_ok"] is False
        # 逐项检查也要能指出是哪一项没过
        failed = [c for c in detail["checks"] if not c["passed"]]
        assert failed
        assert failed[0]["name"] == "内容哈希一致"

    def test_detail_flags_unsigned(self, app_db, order, report):
        report.signed_at = None
        app_db.flush()
        detail = verification_detail(report)
        assert detail["signed"] is False
        assert detail["verified"] is False


# ------------------------------------------------------------------
# 二维码载荷
# ------------------------------------------------------------------


class TestQrPayload:
    def test_contains_url_and_token(self):
        p = qr_payload("tok-123", "https://dr.example.com")
        assert p["token"] == "tok-123"
        assert p["url"] == "https://dr.example.com/patient/report?token=tok-123"

    def test_trailing_slash_normalized(self):
        p = qr_payload("tok", "https://dr.example.com/")
        assert p["url"] == "https://dr.example.com/patient/report?token=tok"

    def test_no_base_url(self):
        p = qr_payload("tok")
        assert p["url"] == "/patient/report?token=tok"


# ------------------------------------------------------------------
# 端点层
# ------------------------------------------------------------------


class TestPatientEndpoints:
    """`/api/v1/patient/*` 端点行为。"""

    def test_report_by_token(self, client, app_db, order, report):
        token = issue_token(order.id)
        r = client.get(f"/api/v1/patient/reports/{token}")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["report_no"] == "RP-ORD-PAT-1"
        assert data["patient_text"].startswith("您的视网膜")
        assert data["verified"] is True

    def test_report_response_hides_professional_fields(self, client, app_db, order, report):
        token = issue_token(order.id)
        r = client.get(f"/api/v1/patient/reports/{token}")
        body = r.text
        assert "findings_text" not in body
        assert "微血管瘤" not in body
        assert "防治指南" not in body

    def test_invalid_token_404(self, client):
        r = client.get("/api/v1/patient/reports/garbage")
        assert r.status_code == 404
        # 不区分"令牌不存在"和"令牌过期" —— 防止令牌探测
        assert "过期" in r.json()["detail"] or "无效" in r.json()["detail"]

    def test_expired_token_404(self, client, app_db, order, report):
        token = issue_token(order.id, ttl_hours=-1)
        r = client.get(f"/api/v1/patient/reports/{token}")
        assert r.status_code == 404

    def test_expired_and_invalid_same_message(self, client, app_db, order, report):
        """过期与非法令牌对外文案必须一致。"""
        expired = client.get(f"/api/v1/patient/reports/{issue_token(order.id, ttl_hours=-1)}")
        invalid = client.get("/api/v1/patient/reports/garbage")
        assert expired.json()["detail"] == invalid.json()["detail"]

    def test_draft_not_visible(self, client, app_db, order, report):
        order.status = ExamStatus.DRAFT
        app_db.commit()
        token = issue_token(order.id)
        r = client.get(f"/api/v1/patient/reports/{token}")
        assert r.status_code == 404

    def test_verify_endpoint(self, client, app_db, order, report):
        token = issue_token(order.id)
        r = client.get(f"/api/v1/patient/reports/{token}/verify")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["verified"] is True
        assert data["content_hash_ok"] is True
        assert data["snapshot"]["report_no"] == "RP-ORD-PAT-1"

    def test_verify_endpoint_detects_tampering(self, client, app_db, order, report):
        report.summary_line = "被篡改的结论"
        app_db.commit()
        token = issue_token(order.id)
        r = client.get(f"/api/v1/patient/reports/{token}/verify")
        assert r.status_code == 200
        assert r.json()["verified"] is False

    def test_verify_invalid_token_404(self, client):
        r = client.get("/api/v1/patient/reports/garbage/verify")
        assert r.status_code == 404


class TestCrossPatientIsolation:
    """跨患者越权隔离 —— 患者端最重要的安全属性。"""

    def test_token_cannot_access_other_order(self, client, app_db, report, doctor):
        """A 的令牌不能看 B 的报告。"""
        from app.models.entities import ExamOrder, ExamStatus

        other_patient = Patient(
            empi_hash="empi-patient-2",
            name_enc=encrypt_field("李红"),
            org_id=doctor.org_id,
            comorbidities=[],
        )
        app_db.add(other_patient)
        app_db.flush()
        other_order = ExamOrder(
            order_no="ORD-PAT-2",
            patient_id=other_patient.id,
            org_id=doctor.org_id,
            status=ExamStatus.SIGNED,
        )
        app_db.add(other_order)
        app_db.flush()

        from app.report.service import content_hash

        other_report = Report(
            order_id=other_order.id,
            report_no="RP-ORD-PAT-2",
            kb_version="KB-1",
            model_version="m-1",
            summary_line="另一位患者的报告",
            patient_text="另一位患者的通俗版",
            advice_text="建议复查",
            citations=[],
            sections={},
        )
        app_db.add(other_report)
        app_db.flush()
        other_report.content_hash = content_hash(
            {"summary": other_report.summary_line, "sections": {}, "citations": []}
        )
        other_report.signed_at = datetime.now(UTC)
        other_report.signature_hash = "b" * 64
        app_db.commit()

        # 用订单 1 的令牌
        token = issue_token(report.order_id)
        r = client.get(f"/api/v1/patient/reports/{token}")
        assert r.status_code == 200
        body = r.json()
        assert body["order_id"] == report.order_id
        # 绝不出现另一位患者的内容
        assert "另一位患者的报告" not in r.text
        assert "另一位患者的通俗版" not in r.text
        assert body["report_no"] == "RP-ORD-PAT-1"

    def test_verify_cannot_cross_orders(self, client, app_db, report):
        token = issue_token(report.order_id)
        r = client.get(f"/api/v1/patient/reports/{token}/verify")
        assert r.json()["snapshot"]["report_no"] == "RP-ORD-PAT-1"


class TestDoctorTokenIssuance:
    """医师端签发令牌需要 RBAC。"""

    def test_requires_auth(self, client, app_db, order, report):
        r = client.post(f"/api/v1/patient/reports/{order.id}/token")
        assert r.status_code in (401, 403)

    def test_doctor_can_issue(self, client, app_db, order, report, auth):
        r = client.post(f"/api/v1/patient/reports/{order.id}/token", headers=auth)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["token"]
        assert "token=" in data["url"]

    def test_tech_cannot_issue(self, client, app_db, order, report, tech_auth):
        """技师不能给患者签发链接。"""
        r = client.post(f"/api/v1/patient/reports/{order.id}/token", headers=tech_auth)
        assert r.status_code == 403

    def test_unsigned_report_cannot_issue(self, client, app_db, order, report, auth):
        report.signed_at = None
        app_db.commit()
        r = client.post(f"/api/v1/patient/reports/{order.id}/token", headers=auth)
        assert r.status_code == 409

    def test_missing_order_404(self, client, app_db, auth):
        r = client.post("/api/v1/patient/reports/no-such-order/token", headers=auth)
        assert r.status_code == 404

    def test_qr_get_endpoint(self, client, app_db, order, report, auth):
        r = client.get(
            f"/api/v1/patient/orders/{order.id}/qr?base_url=https://dr.example.com",
            headers=auth,
        )
        assert r.status_code == 200, r.text
        assert r.json()["url"].startswith("https://dr.example.com/patient/report?token=")

    def test_qr_requires_auth(self, client, app_db, order, report):
        r = client.get(f"/api/v1/patient/orders/{order.id}/qr")
        assert r.status_code in (401, 403)

    def test_qr_missing_order_404(self, client, app_db, auth):
        r = client.get("/api/v1/patient/orders/no-such-order/qr", headers=auth)
        assert r.status_code == 404

    def test_qr_unsigned_report_409(self, client, app_db, order, report, auth):
        """未签发的报告不能生成患者链接 —— 内容还可能变。"""
        report.signed_at = None
        app_db.commit()
        r = client.get(f"/api/v1/patient/orders/{order.id}/qr", headers=auth)
        assert r.status_code == 409

    def test_qr_no_report_409(self, client, app_db, order, auth):
        """有订单但还没生成报告 -> 409。"""
        r = client.get(f"/api/v1/patient/orders/{order.id}/qr", headers=auth)
        assert r.status_code == 409

    def test_verify_order_without_report_404(self, client, app_db, order):
        """令牌有效但订单没有报告 -> 404。"""
        token = issue_token(order.id)
        r = client.get(f"/api/v1/patient/reports/{token}/verify")
        assert r.status_code == 404

    def test_verify_missing_order_404(self, client, app_db):
        """令牌指向不存在的订单 -> 404。"""
        token = issue_token("no-such-order")
        r = client.get(f"/api/v1/patient/reports/{token}/verify")
        assert r.status_code == 404

    def test_patient_ask_ok(self, client, app_db, order, report):
        """患者令牌可以提问；强制走患者侧，且不返回 citations。"""
        token = issue_token(order.id)
        r = client.post(
            f"/api/v1/patient/reports/{token}/ask",
            json={"question": "复查前要注意什么"},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert "answer" in body
        assert "citations" not in body

    def test_patient_ask_rejects_empty(self, client, app_db, order, report):
        token = issue_token(order.id)
        r = client.post(
            f"/api/v1/patient/reports/{token}/ask",
            json={"question": "  "},
        )
        assert r.status_code == 422

    def test_patient_ask_bad_token_404(self, client):
        r = client.post(
            "/api/v1/patient/reports/garbage/ask",
            json={"question": "复查前要注意什么"},
        )
        assert r.status_code == 404
