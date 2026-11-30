"""认证端点（登录、当前用户）。

## 二次验证的两步流程

```
POST /auth/login          密码正确 + 需要 2FA
  -> 200 {status:"2fa_required", challenge_token:"..."}   # 不给访问令牌

POST /auth/2fa/setup      用挑战令牌换密钥 + 扫码载荷（还没绑定时）
POST /auth/2fa/verify     challenge_token + 6 位码
  -> 200 {access_token:"..."}                             # 挑战令牌一次性
```

已登录用户（已绑定、想换设备）也可以调 `/auth/2fa/setup` 重新绑定。

## 为什么第一步不直接签发访问令牌

因为那样"跳过第二步"就等于没开 2FA。
两步之间必须有一个**不能用于业务访问**的中间凭证，
这里就是 `challenge_token` —— 它只能调 `/auth/2fa/setup` 与 `/auth/2fa/verify`。

## 为什么 `must_2fa` 的账号没绑定密钥时不直接拒绝

直接拒绝会把管理员锁在门外（只能连数据库手改）。
所以这种情况返回 `needs_setup=True`，让前端引导去绑定。
注意：**这条路径不会给访问令牌** —— 绑定前同样进不去系统。

## 为什么绑定与第一次验证是同一个动作

管理员被置 `must_2fa=True` 的那一刻，他手上**没有**密钥。
如果要求"先绑定、再验证"，管理员得走两轮完整流程。
所以 `/auth/2fa/verify` 允许用**待确认**的密钥换取访问令牌，
验过即完成绑定。
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas import (
    LoginRequest,
    TokenResponse,
    TwoFactorCodeRequest,
    TwoFactorRequiredResponse,
    TwoFactorSetupRequest,
    TwoFactorSetupResponse,
    TwoFactorVerifyRequest,
    UserOut,
)
from app.audit.service import record_audit
from app.core.config import settings
from app.core.db import get_db
from app.core.security import create_access_token, get_current_user, verify_password
from app.core.twofactor import (
    CHALLENGE_TTL_SECONDS,
    TwoFactorReplayError,
    begin_setup,
    confirm_setup,
    consume_challenge,
    get_status,
    issue_challenge,
    resolve_challenge,
    verify_code,
)
from app.models.entities import User

router = APIRouter(prefix="/auth", tags=["auth"])


def _client_ip(request: Request) -> str | None:
    """取客户端 IP（尽力而为，取不到就返回 None）。"""
    try:
        return request.client.host if request.client else None
    except Exception:  # pragma: no cover - 极端情况不影响主流程
        return None


@router.post("/login", response_model=TokenResponse | TwoFactorRequiredResponse)
def login(
    payload: LoginRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> TokenResponse | TwoFactorRequiredResponse:
    user = db.execute(select(User).where(User.username == payload.username)).scalar_one_or_none()
    if not user or not verify_password(payload.password, user.hashed_password):
        record_audit(
            db,
            action="auth.login_failed",
            resource_type="user",
            resource_id=payload.username,
            detail={"reason": "invalid_credentials"},
        )
        db.commit()
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="账号已被停用")

    status = get_status(db, user)

    # ---- 需要 2FA：只签发挑战令牌，**不签发访问令牌** ----
    if status.required:
        challenge = issue_challenge(db, user, client_ip=_client_ip(request))
        record_audit(
            db,
            action="auth.login_2fa_challenge",
            resource_type="user",
            resource_id=user.id,
            actor_id=user.id,
            actor_role=user.role.value,
            org_id=user.org_id,
            detail={"needs_setup": status.needs_setup},
        )
        db.commit()
        return TwoFactorRequiredResponse(
            challenge_token=challenge.challenge_token,
            expires_in=CHALLENGE_TTL_SECONDS,
            needs_setup=status.needs_setup,
        )

    user.last_login_at = datetime.now(UTC)
    record_audit(
        db,
        action="auth.login",
        resource_type="user",
        resource_id=user.id,
        actor_id=user.id,
        actor_role=user.role.value,
        org_id=user.org_id,
    )
    db.commit()
    token = create_access_token(user)
    return TokenResponse(
        access_token=token,
        expires_in=settings.access_token_expire_minutes * 60,
        user_id=user.id,
        role=user.role.value,
        full_name=user.full_name,
    )


@router.post("/2fa/setup", response_model=TwoFactorSetupResponse)
def setup_two_factor(
    payload: TwoFactorSetupRequest,
    db: Session = Depends(get_db),
) -> TwoFactorSetupResponse:
    """用挑战令牌换取密钥与扫码载荷。

    这个端点**不需要访问令牌** —— 因为它恰恰是"还没绑定"时的第一步，
    调用者手上只有挑战令牌。

    注意：这里**不消费**挑战（否则后面 `/2fa/verify` 就没有挑战可用了）。
    """
    challenge = resolve_challenge(db, payload.challenge_token)
    if challenge is None:
        raise HTTPException(status_code=401, detail="验证已失效，请重新登录")
    user = db.get(User, challenge.user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="验证已失效，请重新登录")

    secret, qr = begin_setup(db, user)
    db.commit()
    return TwoFactorSetupResponse(secret=secret, qr_payload=qr)


@router.post("/2fa/verify", response_model=TokenResponse)
def verify_two_factor(
    payload: TwoFactorVerifyRequest,
    db: Session = Depends(get_db),
) -> TokenResponse:
    """用挑战令牌 + TOTP 码换访问令牌。"""
    challenge = consume_challenge(db, payload.challenge_token)
    if challenge is None:
        # 令牌不存在 / 已过期 / 已使用 —— 统一 401，不告诉调用方是哪一种。
        raise HTTPException(status_code=401, detail="验证已失效，请重新登录")

    user = db.get(User, challenge.user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="验证已失效，请重新登录")

    try:
        ok = verify_code(db, user, payload.code)
    except TwoFactorReplayError:
        # 重放：**码是对的**，只是这个时间步已经用过了。
        # 错误信息要说清楚"等下一个码"，否则用户会反复重输同一个码。
        record_audit(
            db,
            action="auth.login_2fa_failed",
            resource_type="user",
            resource_id=user.id,
            actor_id=user.id,
            actor_role=user.role.value,
            org_id=user.org_id,
            detail={"reason": "code_replayed"},
        )
        db.commit()
        raise HTTPException(
            status_code=401, detail="该验证码已使用过，请等待下一个验证码（最多 30 秒）"
        ) from None

    if not ok:
        record_audit(
            db,
            action="auth.login_2fa_failed",
            resource_type="user",
            resource_id=user.id,
            actor_id=user.id,
            actor_role=user.role.value,
            org_id=user.org_id,
            detail={"reason": "invalid_code"},
        )
        db.commit()
        raise HTTPException(status_code=401, detail="验证码错误或已失效")

    user.last_login_at = datetime.now(UTC)
    record_audit(
        db,
        action="auth.login",
        resource_type="user",
        resource_id=user.id,
        actor_id=user.id,
        actor_role=user.role.value,
        org_id=user.org_id,
        detail={"two_factor": "passed"},
    )
    db.commit()
    token = create_access_token(user)
    return TokenResponse(
        access_token=token,
        expires_in=settings.access_token_expire_minutes * 60,
        user_id=user.id,
        role=user.role.value,
        full_name=user.full_name,
    )


@router.post("/2fa/rebind", response_model=TwoFactorSetupResponse)
def rebind_two_factor(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> TwoFactorSetupResponse:
    """已登录用户重新绑定（换手机、换验证器 App）。

    旧密钥**不会**被删除，只是停用 —— 保留历史是为了审计追溯，
    而停用保证旧设备上的码立刻失效。
    """
    secret, qr = begin_setup(db, user)
    db.commit()
    return TwoFactorSetupResponse(secret=secret, qr_payload=qr)


@router.post("/2fa/confirm", response_model=TwoFactorSetupResponse)
def confirm_two_factor(
    payload: TwoFactorCodeRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> TwoFactorSetupResponse:
    """用验证器 App 的码确认绑定（已登录用户路径）。"""
    if not confirm_setup(db, user, payload.code):
        db.commit()
        raise HTTPException(status_code=400, detail="验证码错误，绑定未完成")
    secret, qr = begin_setup(db, user)
    db.commit()
    return TwoFactorSetupResponse(secret=secret, qr_payload=qr, confirmed=True)


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)) -> User:
    return user
