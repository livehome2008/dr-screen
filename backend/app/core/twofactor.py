"""二次验证的服务层：绑定、挑战签发、校验。

## 分工

- `app/core/totp.py` —— **纯算法**：TOTP 计算与比对，无状态、无数据库。
- `app/core/twofactor.py`（本文件）—— **有状态**：密钥存取、挑战签发、防重放、审计。

把两者分开的原因：算法层可以完全脱离数据库测试，
而状态层要关心并发、过期、一次性这些容易出错的地方。

## 三条硬规则

1. **`must_2fa` 的账号必须先绑定才有码。** 管理员被置 `must_2fa=True`
   但还没绑定密钥时，登录不能直接失败（否则管理员被锁在门外，
   只能靠数据库手改），而是进入"必须先绑定"的引导流程。
2. **挑战令牌一次性。** 验证通过即作废，重放同一个挑战令牌必失败。
3. **TOTP 码不递增即拒绝。** 防重放。
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.security import decrypt_field, encrypt_field
from app.core.totp import (
    TOTP_WINDOW,
    generate_secret,
    qr_payload,
    verify_totp,
)
from app.models.entities import LoginChallenge, TwoFactorSecret, User

logger = get_logger(__name__)

#: 挑战令牌有效期（秒）。5 分钟足够输一个 6 位码，又不至于长期悬空。
CHALLENGE_TTL_SECONDS = 300


class TwoFactorReplayError(Exception):
    """提交的码是**同一个时间步**里已经用过的（重放）。

    单独一个异常类型而不是返回 False，是因为这两种失败的
    **用户动作完全不同**：

    - 码错了 -> 用户该检查一下输的数
    - 重放了   -> 码**是对的**，用户该**等下一个码**（最多 30 秒）

    笼统地说"验证码错误"会让用户反复重输同一个码，
    每次都被拒 —— 他会以为账号坏了。
    """


@dataclass(frozen=True)
class TwoFactorStatus:
    """某用户的 2FA 状态。

    - `required`：策略要求开 2FA（`User.must_2fa`）
    - `enabled`：已经绑定且启用
    - `bound`：已存在密钥记录（可能还没扫码确认）
    """

    required: bool
    enabled: bool
    bound: bool

    @property
    def needs_setup(self) -> bool:
        """需要走绑定流程（已定策略但还没启用）。"""
        return self.required and not self.enabled

    @property
    def needs_verification(self) -> bool:
        """需要走验证码流程（已启用）。"""
        return self.enabled


def get_status(db: Session, user: User) -> TwoFactorStatus:
    """读取用户的 2FA 状态。"""
    enabled = _enabled_secret(db, user.id)
    any_secret = enabled or _pending_secret(db, user.id)
    return TwoFactorStatus(
        required=bool(user.must_2fa),
        enabled=enabled is not None,
        bound=any_secret is not None,
    )


def _enabled_secret(db: Session, user_id: str) -> TwoFactorSecret | None:
    """取用户当前**已启用**的密钥。"""
    return (
        db.execute(
            select(TwoFactorSecret)
            .where(TwoFactorSecret.user_id == user_id, TwoFactorSecret.enabled.is_(True))
            .order_by(TwoFactorSecret.created_at.desc())
        )
        .scalars()
        .first()
    )


def _pending_secret(db: Session, user_id: str) -> TwoFactorSecret | None:
    """取用户**尚未确认**（等待扫码）的密钥。"""
    return (
        db.execute(
            select(TwoFactorSecret)
            .where(TwoFactorSecret.user_id == user_id, TwoFactorSecret.enabled.is_(False))
            .order_by(TwoFactorSecret.created_at.desc())
        )
        .scalars()
        .first()
    )


def _plain_secret(record: TwoFactorSecret) -> str:
    """解密存储的密钥。"""
    return decrypt_field(record.secret_enc) or ""


def begin_setup(db: Session, user: User) -> tuple[str, str]:
    """开始绑定：生成密钥，返回 `(密钥明文, 扫码载荷)`。

    重复调用会**复用同一份密钥**（重新生成会让已扫码的设备失效，
    却又不告诉用户"请重新扫码"，这是很糟的体验）。

    密钥明文只在这一次返回，之后库里只有密文。
    """
    existing = _enabled_secret(db, user.id) or _pending_secret(db, user.id)
    if existing is not None:
        plain = _plain_secret(existing)
        if plain:
            return plain, qr_payload(user.username, plain)

    plain = generate_secret()
    record = TwoFactorSecret(
        user_id=user.id,
        secret_enc=encrypt_field(plain) or "",
        enabled=False,
    )
    db.add(record)
    db.flush()
    logger.info("two_factor_setup_started", user_id=user.id)
    return plain, qr_payload(user.username, plain)


def confirm_setup(db: Session, user: User, code: str) -> bool:
    """确认绑定：用户用验证器 App 扫出的码证明手上有密钥。

    确认成功才把密钥置为 `enabled`。
    确认失败**不**销毁密钥 —— 用户可能只是手滑输错一位。
    """
    record = _enabled_secret(db, user.id) or _pending_secret(db, user.id)
    if record is None:
        return False
    plain = _plain_secret(record)
    counter = verify_totp(plain, code)
    if counter is None:
        logger.info("two_factor_setup_confirm_failed", user_id=user.id)
        return False
    if not record.enabled:
        record.enabled = True
        record.confirmed_at = datetime.now(UTC)
    record.last_used_counter = counter
    db.flush()
    logger.info("two_factor_setup_confirmed", user_id=user.id)
    return True


def issue_challenge(db: Session, user: User, *, client_ip: str | None = None) -> LoginChallenge:
    """签发 2FA 挑战令牌（第一步：密码已通过）。"""
    token = secrets.token_urlsafe(32)
    challenge = LoginChallenge(
        user_id=user.id,
        challenge_token=token,
        expires_at=datetime.now(UTC) + timedelta(seconds=CHALLENGE_TTL_SECONDS),
        used=False,
        client_ip=client_ip,
    )
    db.add(challenge)
    db.flush()
    logger.info("two_factor_challenge_issued", user_id=user.id)
    return challenge


def resolve_challenge(db: Session, token: str) -> LoginChallenge | None:
    """**只读**地校验挑战令牌是否可用（不消费）。

    用于"还没绑定密钥时也要能拿到扫码载荷"这个场景：
    setup 阶段还不能消费挑战，否则后面 verify 就没有挑战可用了。

    返回 `None` 表示令牌无效、已过期或已使用 ——
    **三种情况返回同一个结果**，不告诉调用方是哪一种（避免令牌探测）。
    """
    if not token:
        return None
    challenge = db.execute(
        select(LoginChallenge).where(LoginChallenge.challenge_token == token)
    ).scalar_one_or_none()
    if challenge is None or challenge.used:
        return None
    expires = challenge.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    if expires <= datetime.now(UTC):
        return None
    return challenge


def consume_challenge(db: Session, token: str) -> LoginChallenge | None:
    """校验并**消费**挑战令牌。

    返回 `None` 表示挑战无效、已过期、已使用或不存在 ——
    **四种情况返回同一个结果**，不告诉调用方是哪一种（避免令牌探测）。
    """
    challenge = resolve_challenge(db, token)
    if challenge is None:
        return None
    challenge.used = True
    db.flush()
    return challenge


def verify_code(db: Session, user: User, code: str, *, window: int = TOTP_WINDOW) -> bool:
    """校验 TOTP 码，并做防重放检查。

    ## 两种目标密钥

    - 用户**已启用**密钥：用它校验，并做重放检查。
    - 用户**只有待确认**密钥（刚扫码、还没确认）：用它校验；
      校验通过**顺带把绑定确认掉** —— 这样"绑定"与"验证"是同一个动作，
      管理员第一次登录不用走两轮。

    ## 防重放为什么必须做

    同一个 30 秒窗口内，TOTP 码是**完全相同的值**。
    攻击者截获一次（钓鱼 MITM、shoulder surfing），
    30 秒内重放就能换到访问令牌。

    做法：记录已消费的最大时间步计数器，
    新码的计数器必须**严格大于**它。

    ## 这个约束的代价（必须说清楚）

    **同一个 30 秒窗口内，同一账号不能登录两次。**
    第二次的码与第一次完全相同 -> 被判定为重放 -> 拒绝。

    这是防重放的**固有代价**，不是实现缺陷：
    要允许"同码复用"，就必须放弃重放保护。

    真实影响很小（人不会在 30 秒内登两次），
    但自动化脚本会踩到 —— 所以错误信息要说清楚是"等下一个码"，
    而不是笼统的"验证码错误"。
    """
    record = _enabled_secret(db, user.id) or _pending_secret(db, user.id)
    if record is None:
        return False
    plain = _plain_secret(record)
    counter = verify_totp(plain, code, window=window)
    if counter is None:
        return False

    if record.enabled:
        last = record.last_used_counter
        if last is not None and counter <= last:
            logger.info("two_factor_code_replayed", user_id=user.id, counter=counter)
            raise TwoFactorReplayError
        record.last_used_counter = counter
    else:
        # 待确认密钥：验过即完成绑定
        record.enabled = True
        record.confirmed_at = datetime.now(UTC)
        record.last_used_counter = counter
        logger.info("two_factor_bound_on_first_use", user_id=user.id)
    db.flush()
    return True


def revoke(db: Session, user: User) -> None:
    """关闭 2FA：停用密钥并作废所有未使用的挑战。

    关闭后 `must_2fa` 仍为 True 的账号会重新进入"需要绑定"状态 ——
    **不会**退化成"不需要 2FA"。
    """
    for record in db.execute(
        select(TwoFactorSecret).where(TwoFactorSecret.user_id == user.id)
    ).scalars():
        record.enabled = False
    for challenge in db.execute(
        select(LoginChallenge).where(
            LoginChallenge.user_id == user.id, LoginChallenge.used.is_(False)
        )
    ).scalars():
        challenge.used = True
    db.flush()
    logger.info("two_factor_revoked", user_id=user.id)


def purge_expired(db: Session) -> int:
    """清理过期挑战，返回清理条数。

    过期挑战留着没害处（验的时候会被拒），但会**无限增长**。
    定期清理是必要的 —— 这张表每天都会写入。
    """
    expired = list(
        db.execute(
            select(LoginChallenge).where(LoginChallenge.expires_at <= datetime.now(UTC))
        ).scalars()
    )
    for row in expired:
        db.delete(row)
    db.flush()
    return len(expired)
