"""TOTP 二次验证（RFC 6238 / RFC 4226）。

## 为什么手写而不用 `pyotp`

引入新依赖意味着审计清单要多一项、镜像体积要多一层、供应链面要扩大。
TOTP 的核心只有 30 行（HMAC-SHA1 + 动态截断），依赖标准库就够。
**这里选择可审计性而不是省事。**

## 为什么必须做

`User.must_2fa` 这个字段从建表起就存在，种子数据也给 ADMIN 置了 True，
但登录流程**从来没读过它** —— 也就是说系统声明了"管理员必须二次验证"，
实际上一行代码都没实现。

对 Class III SaMD 而言这不是小事：管理员是唯一能改模型注册表、
导出审计日志、签发患者令牌的角色。它的凭据泄露等于整条链路失守。

## 三个容易做错的地方

1. **base32 不能有 padding。** `base64.b32encode` 默认带 `=`，
   多数验证器（Google Authenticator 等）不认带 padding 的密钥。
2. **验证窗口不能是 0。** 手机时钟偏移几十秒是常态，
   只比对当前 30 秒窗口会把合法用户挡在门外 —— 但窗口也不能开太大，
   否则一个码的有效期被拉长到几分钟。
3. **同一个码不能被用两次。** 同一个 30 秒窗口内的 TOTP 码是**同一个值**，
   攻击者截获后重放就能绕过。必须记录已消费的时间步，
   拒绝**计数器不递增**的码。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import struct
import time
from urllib.parse import quote

#: TOTP 码位数（RFC 6238 建议 6~8 位）
TOTP_DIGITS = 6
#: 时间步长（秒）。RFC 6238 默认 30。
TOTP_PERIOD = 30
#: 允许的时间步漂移窗口（前后各 N 步）。1 -> 容忍 ±30 秒。
TOTP_WINDOW = 1
#: 默认签发者名，会出现在验证器 App 的条目名里。
TOTP_ISSUER = "DR-Screen"


def generate_secret(n_bytes: int = 20) -> str:
    """生成 base32 密钥（无 padding）。

    20 字节 = 160 位，符合 RFC 4226 对 HMAC-SHA1 密钥长度的建议。
    """
    return base64.b32encode(os.urandom(n_bytes)).decode("ascii").rstrip("=")


def decode_secret(secret: str) -> bytes:
    """base32 解码，自动补回 padding 并容忍空格/小写。"""
    cleaned = secret.strip().replace(" ", "").replace("-", "").upper()
    if not cleaned:
        raise ValueError("密钥为空")
    padded = cleaned + "=" * (-len(cleaned) % 8)
    return base64.b32decode(padded, casefold=True)


def totp_at(secret: str, counter: int) -> str:
    """按时间步计数器计算 TOTP 码。"""
    key = decode_secret(secret)
    msg = struct.pack(">Q", int(counter))
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    # RFC 4226 动态截断：取摘要最后一字节的低 4 位作偏移。
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10**TOTP_DIGITS)).zfill(TOTP_DIGITS)


def time_counter(at: float | None = None) -> int:
    """当前时间步计数器。"""
    now = time.time() if at is None else at
    return int(now // TOTP_PERIOD)


def totp_now(secret: str, at: float | None = None) -> str:
    """当前时刻的 TOTP 码。"""
    return totp_at(secret, time_counter(at))


def verify_totp(
    secret: str,
    code: str,
    *,
    at: float | None = None,
    window: int = TOTP_WINDOW,
) -> int | None:
    """校验 TOTP 码。

    返回**匹配到的时间步计数器**（供防重放使用），失败返回 `None`。

    注意这里**不接受**小于 0 的计数器返回值 —— 见 `verify_totp_counter`
    里对重放的说明。
    """
    if not secret or not code:
        return None
    code = code.strip()
    if not code.isdigit() or len(code) != TOTP_DIGITS:
        return None
    current = time_counter(at)
    for drift in range(-window, window + 1):
        counter = current + drift
        if counter < 0:
            continue
        if hmac.compare_digest(totp_at(secret, counter), code):
            return counter
    return None


def provisioning_uri(username: str, secret: str, *, issuer: str = TOTP_ISSUER) -> str:
    """生成 `otpauth://` URI（Google Authenticator / Microsoft Authenticator 通用）。"""
    label = quote(f"{issuer}:{username}", safe="")
    return (
        f"otpauth://totp/{label}"
        f"?secret={secret}"
        f"&issuer={quote(issuer, safe='')}"
        f"&algorithm=SHA1"
        f"&digits={TOTP_DIGITS}"
        f"&period={TOTP_PERIOD}"
    )


def qr_payload(username: str, secret: str, *, issuer: str = TOTP_ISSUER) -> str:
    """给前端扫码用的载荷。

    前端通常用 `qrcode` 库把这段文本渲染成二维码；
    这里只负责把 URI 拼好，不引入后端二维码依赖。
    """
    return provisioning_uri(username, secret, issuer=issuer)
