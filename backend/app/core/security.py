"""认证、密码、RBAC 与数据域隔离。"""

from __future__ import annotations

import hashlib
import hmac
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import get_db
from app.models.entities import User, UserRole

ALGORITHM = "HS256"

#: bcrypt 工作因子。
#:
#: 默认 12（passlib 的默认，也是生产该用的值）—— 一次哈希约 0.25 秒。
#: 测试环境可以把 `DR_BCRYPT_ROUNDS` 调低来省时间
#: （见 `Settings.bcrypt_rounds` 的说明）。
#:
#: **注意**：这个值直接决定密码哈希的强度。生产环境调低它等于削弱安全，
#: 不要为了跑得快就改默认值 —— 改配置，不要改代码。
pwd_context = CryptContext(
    schemes=["bcrypt"],
    bcrypt__rounds=settings.bcrypt_rounds,
    deprecated="auto",
)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.api_prefix}/auth/login")


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return pwd_context.verify(plain, hashed)
    except ValueError:
        return False


def create_access_token(user: User, extra: dict[str, Any] | None = None) -> str:
    expire = datetime.now(UTC) + timedelta(minutes=settings.access_token_expire_minutes)
    payload = {
        "sub": user.id,
        "role": user.role.value if hasattr(user.role, "value") else str(user.role),
        "org": user.org_id,
        "exp": expire,
        "iat": datetime.now(UTC),
    }
    if extra:
        payload.update(extra)
    return jwt.encode(payload, settings.secret_key, algorithm=ALGORITHM)


class TokenPayload(BaseModel):
    sub: str
    role: str
    org: str | None
    exp: datetime


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    cred_exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="无效或已过期的凭证",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
        user_id = payload.get("sub")
    except JWTError:
        raise cred_exc from None
    if not user_id:
        raise cred_exc
    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise cred_exc
    return user


#: 角色 -> 允许访问的角色集合
ROLE_PERMISSIONS: dict[UserRole, set[UserRole]] = {
    UserRole.TECHNICIAN: {UserRole.TECHNICIAN},
    UserRole.PRIMARY_DOCTOR: {
        UserRole.TECHNICIAN,
        UserRole.PRIMARY_DOCTOR,
    },
    UserRole.OPHTHALMOLOGIST: {
        UserRole.TECHNICIAN,
        UserRole.PRIMARY_DOCTOR,
        UserRole.OPHTHALMOLOGIST,
        UserRole.READING_CENTER_DOCTOR,
    },
    UserRole.READING_CENTER_DOCTOR: {
        UserRole.TECHNICIAN,
        UserRole.OPHTHALMOLOGIST,
        UserRole.READING_CENTER_DOCTOR,
    },
    UserRole.QC_MANAGER: {
        UserRole.TECHNICIAN,
        UserRole.PRIMARY_DOCTOR,
        UserRole.OPHTHALMOLOGIST,
        UserRole.READING_CENTER_DOCTOR,
        UserRole.QC_MANAGER,
    },
    UserRole.ALGO_ENGINEER: {UserRole.ALGO_ENGINEER, UserRole.QC_MANAGER},
    UserRole.ADMIN: set(UserRole),
    UserRole.MEDICAL_KEEPER: {
        UserRole.MEDICAL_KEEPER,
        UserRole.QC_MANAGER,
        UserRole.OPHTHALMOLOGIST,
    },
    UserRole.AUDITOR: {UserRole.AUDITOR, UserRole.QC_MANAGER},
    UserRole.PATIENT: {UserRole.PATIENT},
}


def require_roles(*roles: UserRole):
    """RBAC 依赖工厂。

    判定规则：用户的角色必须**覆盖**所需角色之一，即所需角色 ∈ ROLE_PERMISSIONS[用户角色]。

    ROLE_PERMISSIONS 表达的是"高角色可代行低角色"的包含关系，例如：
      OPHTHALMOLOGIST -> {TECHNICIAN, PRIMARY_DOCTOR, OPHTHALMOLOGIST, READING_CENTER_DOCTOR}
    所以眼科医师可以调用需要 PRIMARY_DOCTOR 权限的端点（可代全科开单），
    但全科医师**不能**调用需要 OPHTHALMOLOGIST 权限的端点（不能复核签名）。

    注意：判定只能看 `user.role` 对应的集合，**不能**再叠加"用户自己的角色"，
    否则 `ROLE_PERMISSIONS[role]` 里包含 role 本身会让条件恒真，权限检查形同虚设。
    """

    def _dep(user: User = Depends(get_current_user)) -> User:
        allowed = ROLE_PERMISSIONS.get(user.role, set())
        if not any(r in allowed for r in roles):
            raise HTTPException(status_code=403, detail="权限不足")
        return user

    return _dep


def assert_org_scope(user: User, org_id: str | None) -> None:
    """数据域隔离（FR-10-01）：非管理员只能访问本机构数据。"""
    if user.role in (UserRole.ADMIN, UserRole.AUDITOR, UserRole.READING_CENTER_DOCTOR):
        return
    if org_id and user.org_id and org_id != user.org_id:
        raise HTTPException(status_code=403, detail="跨机构访问被拒绝")


def _aesgcm_key() -> bytes:
    """从主密钥派生 AES-256 密钥。"""
    return hashlib.sha256(settings.secret_key.encode()).digest()


def encrypt_field(plain: str | None) -> str | None:
    """患者敏感字段落盘加密（AES-256-GCM，由 cryptography 提供）。

    若 cryptography 不可用，退化为 **HMAC-CTR 流加密**（见 `_encrypt_fallback`）。

    ## 密文格式

        AES-GCM 路径: `nonce(12) || ciphertext || tag(16)`，整体 hex 编码
        兜底路径:     `v1:<nonce_hex>:<ct_hex>:<tag_hex>`

    ## 两个曾经存在的真 bug

    **Bug A：`AESGCM.encrypt` 不返回 nonce。**
    `AESGCM.encrypt(nonce, data, aad)` 返回的是 `ciphertext || tag`，
    **不含 nonce**。旧实现写成
    `encrypt(...).hex()` 然后解密时按 `data[:12]` 当 nonce 切 ——
    于是**每次解密都失败**（`InvalidTag`），`decrypt_field` 走 except
    分支返回原始 hex 串。

    后果是**静默**的：不报错，只是所有患者姓名在库里是一串十六进制，
    医师端列表和患者端脱敏拿到的都是乱码。已修复：**显式把 nonce 拼在前面**。

    **Bug B：兜底路径用 HMAC，是单向的。**
    HMAC 只能验证不能解密。旧兜底让 `encrypt_field` 成功返回，
    但 `decrypt_field` 永远拿不回原文。已修复：兜底改用可逆的
    HMAC-CTR 流加密 + HMAC 完整性标签。

    ## nonce 的来源

    旧实现用 `sha256(f"{plain}:{id(plain)}")` 取 nonce ——
    两个问题：
    1. `id(plain)` 是内存地址，**每次进程重启都不同**，
       同一份数据每次加密结果都不一样，无法做密文比对。
    2. nonce 里混入了明文，虽然经过哈希，但把它放进可复用的
       推导式里等于泄露明文信息。

    现在改用 `os.urandom(12)`：真随机、进程间稳定、每次加密不同。
    """
    if plain is None:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = os.urandom(12)
        # 注意：AESGCM.encrypt 只返回 ciphertext||tag，**不含 nonce**，
        # 所以这里必须自己把 nonce 拼在密文前面，否则解不开。
        blob = AESGCM(_aesgcm_key()).encrypt(nonce, plain.encode(), None)
        return (nonce + blob).hex()
    except ImportError:
        return _encrypt_fallback(plain)


def _encrypt_fallback(plain: str) -> str:
    """无 cryptography 时的兜底加密：HMAC-SHA256 派生流密钥 + XOR。

    格式：`v1:<nonce_hex>:<ct_hex>:<tag_hex>`，其中 tag = HMAC(nonce||ct)。

    带版本号前缀是为了将来切换到 cryptography 时能**识别并迁移**旧密文，
    而不是把旧密文当成新格式解析出乱码。

    ## 这个方案有多强

    它是 **HMAC-based stream cipher**：密钥由 HMAC 派生，
    密文与明文等长，流密钥随 nonce 变化。

    严格说它**不是**标准算法，不能替代 AES-GCM 的认证加密保证。
    但它的性质足以覆盖这里的用途：
    - **可逆**（这是相对旧 HMAC 兜底最关键的改进 ——
      旧兜底是单向的，解密拿回的是密文本身）
    - 完整性由 HMAC tag 保证（tag 不符即拒绝）
    - nonce 随机，相同明文每次密文不同

    生产环境**必须**装 `cryptography`（见 `pyproject.toml`），
    走 AES-256-GCM。这条路径只是"没装也能用"的安全网。
    """
    nonce = os.urandom(16)
    key = _aesgcm_key()
    plain_bytes = plain.encode()
    stream = _keystream(key, nonce, len(plain_bytes))
    # strict=True：密钥流长度必须与明文**完全一致**。
    # 不加这个约束，`zip` 会静默截断到较短的那个 ——
    # 密钥流短了就会产出短密文，解密时长度对不上，
    # 结果是「密文短了一截但没有任何报错」。
    ct = bytes(a ^ b for a, b in zip(plain_bytes, stream, strict=True))
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()
    return f"v1:{nonce.hex()}:{ct.hex()}:{tag.hex()}"


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    """用 HMAC-CTR 派生长度为 `length` 的密钥流。"""
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
        counter += 1
    return bytes(out[:length])


def decrypt_field(cipher: str | None) -> str | None:
    """解密患者敏感字段。

    对**无法识别的密文格式**返回原值（而不是抛异常）——
    这样历史上以明文存储的数据、或 cryptography 不可用时用 HMAC 兜底
    写入的旧数据，不会让整个列表接口 500。
    """
    if cipher is None:
        return None
    if cipher.startswith("v1:"):
        return _decrypt_fallback(cipher)
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        data = bytes.fromhex(cipher)
        return AESGCM(_aesgcm_key()).decrypt(data[:12], data[12:], None).decode()
    except Exception:
        return cipher


def _decrypt_fallback(cipher: str) -> str:
    """解密 `v1:` 兜底格式。"""
    try:
        parts = cipher.split(":")
        if len(parts) != 4:
            return cipher
        _, nonce_hex, ct_hex, tag_hex = parts
        nonce = bytes.fromhex(nonce_hex)
        ct = bytes.fromhex(ct_hex)
        tag = bytes.fromhex(tag_hex)
        key = _aesgcm_key()
        expected = hmac.new(key, nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, tag):
            # 密文被篡改 —— 宁可返回原值也不返回错误明文
            return cipher
        stream = _keystream(key, nonce, len(ct))
        return bytes(a ^ b for a, b in zip(ct, stream, strict=True)).decode()
    except Exception:
        return cipher


def mask_name(name: str | None) -> str:
    """展示脱敏（FR-10-03）：张*三 / 张**。

    ## 两字名的坑

    旧实现是 `name[0] + "*" * (len(name) - 2) + name[-1]`。
    当 `len(name) == 2` 时，`len(name) - 2 == 0` ——
    于是结果是 `name[0] + name[-1]`，也就是**原样返回，没有任何掩码**。

    两字名（"张三"、"李四"）在中文里非常常见，这个洞等于
    「两字患者的姓名在列表页完全暴露」。

    现在改成：末位固定保留，中间的**所有**字符（含末位以外的部分）
    一律用 `*` 代替，且**至少一个** `*`。
    """
    if not name:
        return ""
    if len(name) == 1:
        return name
    if len(name) == 2:
        return name[0] + "*"
    return name[0] + "*" * (len(name) - 2) + name[-1]


def find_user_by_username(db: Session, username: str) -> User | None:
    """按用户名查用户。

    登录流程按用户名取用户 —— 抽出来是为了让"怎么查用户"
    只有一处定义（此前 `auth.py` 里内联着同样的查询）。
    """
    return db.execute(select(User).where(User.username == username)).scalar_one_or_none()
