"""二次验证（FR-10-05）的单元测试。

分两层测：

1. **算法层**（`app.core.totp`）—— 纯函数，对着 RFC 4226 的
   **官方测试向量**测。这是最硬的证据：不是"我们自己算的和自己算的一致"，
   而是"和我们算的和标准一致"。
2. **状态层**（`app.core.twofactor` + 端点）—— 绑定、挑战、防重放、
   一次性令牌、审计留痕。

## 这套测试防的是什么

`User.must_2fa` 字段从建表起就存在，种子数据也给 ADMIN 置了 True，
但登录流程**从来没读过它** —— 系统"声明"了管理员必须二次验证，
实际上一行代码都没实现。

这类问题的特点是：**不测试就等于不存在，而且看起来一切正常**。

## 为什么用独立测试账号而不是 admin

`client` fixture 是 **session 级共享**的，测试库里 admin 的 2FA 状态
会被这个文件里的用例改掉（启用密钥、消费计数器），
进而影响其他测试文件对 admin 的假设。

所以这里建一个**专属账号**（`must_2fa=True`），用例结束删掉。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

from app.core import totp
from app.core.totp import (
    TOTP_DIGITS,
    TOTP_PERIOD,
    generate_secret,
    provisioning_uri,
    time_counter,
    totp_at,
    totp_now,
    verify_totp,
)

# =====================================================================
# 算法层：RFC 4226 官方测试向量
# =====================================================================


class TestRfcVectors:
    """RFC 4226 Appendix D 的 HOTP 测试向量。

    密钥是 ASCII `"12345678901234567890"`，
    base32 编码后是 `"GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"`。

    期望值来自 RFC 4226 原文：
        0 -> 755224
        1 -> 287082
        ...
        9 -> 109428
    """

    SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    EXPECTED = [
        "755224",
        "287082",
        "359152",
        "969429",
        "338314",
        "254676",
        "287922",
        "162583",
        "399871",
        "520489",
    ]

    @pytest.mark.parametrize("counter,expected", list(enumerate(EXPECTED)))
    def test_hotp_matches_rfc4226(self, counter: int, expected: str) -> None:
        assert totp_at(self.SECRET, counter) == expected

    def test_rfc4226_secret_decodes_to_ascii(self) -> None:
        assert totp.decode_secret(self.SECRET) == b"12345678901234567890"

    def test_totp_is_hotp_over_time_counter(self) -> None:
        """TOTP 就是 HOTP，时间步计数器 = 时间戳 // 周期。"""
        at = 59_000_000  # 整数边界，便于手算
        assert time_counter(at) == at // TOTP_PERIOD
        assert totp_at(self.SECRET, time_counter(at)) == totp_at(self.SECRET, at // TOTP_PERIOD)


class TestTotpBasics:
    def test_secret_has_no_padding(self) -> None:
        """base32 不能带 `=` —— 多数验证器 App 不认带 padding 的密钥。"""
        secret = generate_secret()
        assert "=" not in secret
        assert len(secret) == 32  # 20 字节 -> 32 个 base32 字符

    def test_secret_is_random(self) -> None:
        assert generate_secret() != generate_secret()

    def test_secret_roundtrip(self) -> None:
        secret = generate_secret()
        assert len(totp.decode_secret(secret)) == 20

    def test_code_is_six_digits(self) -> None:
        secret = generate_secret()
        code = totp_now(secret)
        assert len(code) == TOTP_DIGITS
        assert code.isdigit()

    def test_code_leading_zero_is_padded(self) -> None:
        """`004512` 不能变成 `4512` —— 位数不对验证器会拒。"""
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        found = None
        for counter in range(10000):
            code = totp_at(secret, counter)
            if code.startswith("0"):
                found = code
                break
        assert found is not None, "没找到以 0 开头的码（概率极低，但用例会失败）"
        assert len(found) == TOTP_DIGITS

    def test_decode_secret_tolerates_lowercase_and_spaces(self) -> None:
        raw = totp.decode_secret("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")
        assert totp.decode_secret("gezdgnbvgy3tqojqgezdgnbvgy3tqojq") == raw
        assert totp.decode_secret("GEZD GNBV GY3T QOJQ GEZD GNBV GY3T QOJQ") == raw

    def test_decode_secret_empty_raises(self) -> None:
        with pytest.raises(ValueError):
            totp.decode_secret("")


class TestVerifyTotp:
    def test_valid_code_verifies(self) -> None:
        secret = generate_secret()
        assert verify_totp(secret, totp_now(secret)) is not None

    def test_wrong_code_rejected(self) -> None:
        secret = generate_secret()
        code = totp_now(secret)
        wrong = "000000" if code != "000000" else "111111"
        assert verify_totp(secret, wrong) is None

    def test_code_of_other_secret_rejected(self) -> None:
        assert verify_totp(generate_secret(), totp_now(generate_secret())) is None

    def test_window_allows_one_step_drift(self) -> None:
        """手机时钟偏移几十秒是常态 —— 窗口为 0 会把合法用户挡在门外。"""
        secret = generate_secret()
        at = time.time()
        code = totp_at(secret, time_counter(at) - 1)
        assert verify_totp(secret, code, at=at) is not None

    def test_window_rejects_two_step_drift(self) -> None:
        """窗口不能开太大 —— 否则一个码的有效期被拉长到几分钟。"""
        secret = generate_secret()
        at = time.time()
        code = totp_at(secret, time_counter(at) - 2)
        assert verify_totp(secret, code, at=at) is None

    def test_non_numeric_rejected(self) -> None:
        secret = generate_secret()
        assert verify_totp(secret, "abcdef") is None

    def test_wrong_length_rejected(self) -> None:
        secret = generate_secret()
        assert verify_totp(secret, "12345") is None
        assert verify_totp(secret, "1234567") is None

    def test_empty_rejected(self) -> None:
        secret = generate_secret()
        assert verify_totp(secret, "") is None
        assert verify_totp("", "123456") is None

    def test_returns_matched_counter(self) -> None:
        """返回值供防重放使用，必须是**匹配到的**那个计数器。"""
        secret = generate_secret()
        at = time.time()
        code = totp_at(secret, time_counter(at) - 1)
        assert verify_totp(secret, code, at=at) == time_counter(at) - 1

    def test_whitespace_stripped(self) -> None:
        secret = generate_secret()
        assert verify_totp(secret, f"  {totp_now(secret)}  ") is not None


class TestProvisioningUri:
    def test_uri_has_expected_shape(self) -> None:
        uri = provisioning_uri("admin", "ABCDEFGHIJKLMNOP")
        assert uri.startswith("otpauth://totp/")
        assert "secret=ABCDEFGHIJKLMNOP" in uri
        assert "issuer=DR-Screen" in uri
        assert "digits=6" in uri
        assert "period=30" in uri

    def test_username_is_urlencoded(self) -> None:
        """用户名里的特殊字符必须编码 —— 否则带 `/` 的用户名会破坏 URI 结构。"""
        uri = provisioning_uri("a/b c", "ABCDEFGHIJKLMNOP")
        assert "a%2Fb%20c" in uri

    def test_issuer_customizable(self) -> None:
        uri = provisioning_uri("u", "ABCDEFGHIJKLMNOP", issuer="My Hospital")
        assert "issuer=My%20Hospital" in uri


# =====================================================================
# 状态层
# =====================================================================


@pytest.fixture()
def app_db(client):
    """与 `client` **同一个数据库**的会话。

    端点用例必须用这个 —— `conftest.db` 走独立引擎，
    端点里的 `get_db` 读不到那里的数据。
    """
    from app.core.db import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()


@pytest.fixture()
def twofa_user(app_db):
    """一个专用的、需要二次验证的账号。

    刻意**不用** admin：admin 是 session 级共享的，
    改它的 2FA 状态会污染其他测试文件。
    """
    from app.core.security import hash_password
    from app.models.entities import User

    username = "u2fa_test"
    user = User(
        username=username,
        full_name="二次验证测试",
        hashed_password=hash_password("u2fa123"),
        must_2fa=True,
        is_active=True,
    )
    app_db.add(user)
    app_db.commit()
    try:
        yield user
    finally:
        app_db.rollback()
        from app.models.entities import LoginChallenge, TwoFactorSecret

        app_db.query(LoginChallenge).filter(LoginChallenge.user_id == user.id).delete()
        app_db.query(TwoFactorSecret).filter(TwoFactorSecret.user_id == user.id).delete()
        app_db.query(User).filter(User.username == username).delete()
        app_db.commit()


def _login(client, username: str = "u2fa_test", password: str = "u2fa123"):
    """登录并返回响应体。需要 2FA 时 body 里没有 access_token。"""
    r = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def _bind(client, challenge: str) -> str:
    """走 setup 拿到密钥（不消费挑战）。"""
    setup = client.post("/api/v1/auth/2fa/setup", json={"challenge_token": challenge})
    assert setup.status_code == 200, setup.text
    return setup.json()["secret"]


class TestLoginWith2FA:
    """`must_2fa` 的账号**必须**走二次验证。"""

    def test_login_returns_challenge_not_token(self, client, twofa_user) -> None:
        """关键断言：需要 2FA 时**不返回访问令牌**。

        如果这里返回了令牌，"跳过第二步"就等于没开 2FA。
        """
        body = _login(client)
        assert body["status"] == "2fa_required"
        assert "access_token" not in body
        assert body["challenge_token"]
        assert body["expires_in"] > 0

    def test_non_2fa_user_gets_token_directly(self, client) -> None:
        """没被要求 2FA 的账号不受影响 —— 不能把所有人拦在门外。"""
        r = client.post("/api/v1/auth/login", json={"username": "ophth", "password": "ophth123"})
        assert r.status_code == 200
        body = r.json()
        assert body["access_token"]
        assert "challenge_token" not in body

    def test_challenge_token_cannot_be_used_as_access_token(self, client, twofa_user) -> None:
        """挑战令牌**不能**当访问令牌用。"""
        challenge = _login(client)["challenge_token"]
        resp = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {challenge}"})
        assert resp.status_code == 401

    def test_wrong_password_still_401(self, client, twofa_user) -> None:
        r = client.post("/api/v1/auth/login", json={"username": "u2fa_test", "password": "wrong"})
        assert r.status_code == 401

    def test_setup_returns_secret_without_consuming_challenge(self, client, twofa_user) -> None:
        """setup **不能**消费挑战 —— 否则后面 verify 就没有挑战可用了。"""
        challenge = _login(client)["challenge_token"]
        secret = _bind(client, challenge)
        assert secret
        setup = client.post("/api/v1/auth/2fa/setup", json={"challenge_token": challenge})
        assert setup.json()["qr_payload"].startswith("otpauth://totp/")

        # 挑战仍然可用
        verify = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": totp_now(secret)},
        )
        assert verify.status_code == 200

    def test_setup_with_bad_challenge_401(self, client, twofa_user) -> None:
        resp = client.post("/api/v1/auth/2fa/setup", json={"challenge_token": "nope"})
        assert resp.status_code == 401

    def test_verify_with_wrong_code_401(self, client, twofa_user) -> None:
        challenge = _login(client)["challenge_token"]
        _bind(client, challenge)
        resp = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": "000000"},
        )
        assert resp.status_code == 401

    def test_verify_with_correct_code_returns_token(self, client, twofa_user) -> None:
        challenge = _login(client)["challenge_token"]
        secret = _bind(client, challenge)
        resp = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": totp_now(secret)},
        )
        assert resp.status_code == 200
        assert resp.json()["access_token"]

    def test_verify_binds_on_first_use(self, client, twofa_user, app_db) -> None:
        """验过即完成绑定 —— 管理员第一次登录不用走两轮。"""
        from app.core.twofactor import get_status

        challenge = _login(client)["challenge_token"]
        secret = _bind(client, challenge)
        resp = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": totp_now(secret)},
        )
        assert resp.status_code == 200
        app_db.expire_all()
        user = app_db.get(type(twofa_user), twofa_user.id)
        status = get_status(app_db, user)
        assert status.enabled is True

    def test_challenge_token_is_single_use(self, client, twofa_user) -> None:
        """挑战令牌**一次性** —— 重放必须失败。"""
        challenge = _login(client)["challenge_token"]
        secret = _bind(client, challenge)
        first = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": totp_now(secret)},
        )
        assert first.status_code == 200
        second = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": totp_now(secret)},
        )
        assert second.status_code == 401

    def test_expired_challenge_rejected(self, client, twofa_user, app_db) -> None:
        """过期挑战必须被拒 —— 不能因为库里还留着就被接受。"""
        from app.models.entities import LoginChallenge

        challenge = _login(client)["challenge_token"]
        secret = _bind(client, challenge)

        app_db.execute(
            LoginChallenge.__table__.update()
            .where(LoginChallenge.__table__.c.challenge_token == challenge)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        app_db.commit()

        resp = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": totp_now(secret)},
        )
        assert resp.status_code == 401


class TestReplayProtection:
    """同一个 30 秒窗口内的 TOTP 码是**同一个值** —— 必须防重放。"""

    def test_same_code_cannot_be_used_twice(self, client, twofa_user) -> None:
        challenge = _login(client)["challenge_token"]
        secret = _bind(client, challenge)
        code = totp_now(secret)

        first = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": code},
        )
        assert first.status_code == 200

        # 同一个码 + 新的挑战
        challenge2 = _login(client)["challenge_token"]
        second = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge2, "code": code},
        )
        assert second.status_code == 401

    def test_replay_error_message_tells_user_to_wait(self, client, twofa_user) -> None:
        """重放时错误信息要说"等下一个码"。

        笼统地说"验证码错误"会让用户反复重输**同一个码**，
        每次都被拒 —— 他会以为账号坏了。
        """
        challenge = _login(client)["challenge_token"]
        secret = _bind(client, challenge)
        code = totp_now(secret)
        client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": code},
        )

        challenge2 = _login(client)["challenge_token"]
        second = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge2, "code": code},
        )
        assert "已使用过" in second.json()["detail"]
        assert "30" in second.json()["detail"]

    def test_replay_is_audited_with_distinct_reason(self, client, twofa_user, app_db) -> None:
        """重放与"码输错"在审计里必须**可区分**。"""
        from app.models.entities import AuditLog

        challenge = _login(client)["challenge_token"]
        secret = _bind(client, challenge)
        code = totp_now(secret)
        client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": code},
        )
        challenge2 = _login(client)["challenge_token"]
        client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge2, "code": code},
        )
        app_db.expire_all()
        logs = app_db.query(AuditLog).filter(AuditLog.action == "auth.login_2fa_failed").all()
        assert logs
        reasons = {log.detail.get("reason") for log in logs}
        assert "code_replayed" in reasons


class TestServiceLayer:
    """`app.core.twofactor` 的状态层行为。"""

    def test_status_reflects_required_flag(self, app_db, twofa_user) -> None:
        from app.core.twofactor import get_status

        status = get_status(app_db, twofa_user)
        assert status.required is True
        assert status.enabled is False
        assert status.needs_setup is True

    def test_begin_setup_is_idempotent(self, app_db, twofa_user) -> None:
        """重复 setup **不能**换密钥 —— 否则用户扫了码却突然失效。"""
        from app.core.twofactor import begin_setup

        secret1, _ = begin_setup(app_db, twofa_user)
        secret2, _ = begin_setup(app_db, twofa_user)
        assert secret1 == secret2

    def test_confirm_setup_enables_secret(self, app_db, twofa_user) -> None:
        from app.core.twofactor import begin_setup, confirm_setup, get_status

        secret, _ = begin_setup(app_db, twofa_user)
        assert confirm_setup(app_db, twofa_user, totp_now(secret)) is True
        status = get_status(app_db, twofa_user)
        assert status.enabled is True
        assert status.needs_setup is False

    def test_confirm_setup_with_wrong_code_fails(self, app_db, twofa_user) -> None:
        from app.core.twofactor import begin_setup, confirm_setup

        begin_setup(app_db, twofa_user)
        assert confirm_setup(app_db, twofa_user, "000000") is False

    def test_purge_expired_removes_only_expired(self, app_db, twofa_user) -> None:
        from app.core.twofactor import issue_challenge, purge_expired
        from app.models.entities import LoginChallenge

        # 共享库里可能有别的用例留下的过期挑战（登录流程会产生挑战，
        # 5 分钟后自然过期）。所以这里**不能用全局计数**做断言 ——
        # 否则断言的是"全库没有过期挑战"，那是别人的状态，不是本用例的。
        # 正确做法：只看**自己这条**挑战的生死。
        challenge = issue_challenge(app_db, twofa_user)
        app_db.commit()

        purge_expired(app_db)
        assert (
            app_db.query(LoginChallenge)
            .filter_by(challenge_token=challenge.challenge_token)
            .first()
            is not None
        ), "未过期的挑战不应被清理"

        app_db.execute(
            LoginChallenge.__table__.update()
            .where(LoginChallenge.__table__.c.challenge_token == challenge.challenge_token)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        app_db.commit()
        purge_expired(app_db)
        assert (
            app_db.query(LoginChallenge)
            .filter_by(challenge_token=challenge.challenge_token)
            .first()
            is None
        ), "已过期的挑战应被清理"

    def test_secret_is_not_stored_in_plaintext(self, app_db, twofa_user) -> None:
        """TOTP 密钥**明文等价于第二把密码** —— 库里不能有明文。"""
        from app.core.twofactor import begin_setup
        from app.models.entities import TwoFactorSecret

        secret, _ = begin_setup(app_db, twofa_user)
        app_db.commit()
        rows = app_db.query(TwoFactorSecret).filter_by(user_id=twofa_user.id).all()
        assert rows
        for row in rows:
            assert secret not in row.secret_enc
            assert row.secret_enc != secret

    def test_revoke_disables_secret(self, app_db, twofa_user) -> None:
        from app.core.twofactor import begin_setup, confirm_setup, get_status, revoke

        secret, _ = begin_setup(app_db, twofa_user)
        confirm_setup(app_db, twofa_user, totp_now(secret))
        revoke(app_db, twofa_user)
        status = get_status(app_db, twofa_user)
        assert status.enabled is False
        # 策略不变 —— 不会退化成"不需要 2FA"
        assert status.required is True


class TestAuditTrail:
    """2FA 相关动作必须留痕 —— 这是审计要求（FR-10-02）。"""

    def _actions(self, app_db) -> set[str]:
        from app.models.entities import AuditLog

        app_db.expire_all()
        return {row.action for row in app_db.query(AuditLog).all()}

    def test_challenge_issuance_is_audited(self, client, twofa_user, app_db) -> None:
        _login(client)
        assert "auth.login_2fa_challenge" in self._actions(app_db)

    def test_failed_2fa_is_audited(self, client, twofa_user, app_db) -> None:
        challenge = _login(client)["challenge_token"]
        client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": "000000"},
        )
        assert "auth.login_2fa_failed" in self._actions(app_db)

    def test_successful_2fa_login_is_audited(self, client, twofa_user, app_db) -> None:
        challenge = _login(client)["challenge_token"]
        secret = _bind(client, challenge)
        client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": totp_now(secret)},
        )
        actions = self._actions(app_db)
        assert "auth.login_2fa_challenge" in actions
        assert "auth.login" in actions
