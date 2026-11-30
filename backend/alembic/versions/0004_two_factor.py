"""二次验证：TOTP 密钥表 + 登录挑战表

对应 FR-10-05 二次验证。

这两张表解决的是 `User.must_2fa` 字段「**声明了但从未被实现**」的问题 ——
字段从建表起就存在，种子数据也给 ADMIN 置了 True，
但登录流程从未读过它。

- `two_factor_secrets` —— 用户绑定的 TOTP 密钥（AES-256-GCM 密文）
- `login_challenges` —— 密码已过、二次验证未过的中间态挑战令牌

两张表都**不建外键级联删除**：用户被删除时密钥应一并删除，
但 `users.id` 的外键约束在 SQLite 上需要 PRAGMA foreign_keys=ON 才生效，
跨方言的行为不一致。所以用普通外键（默认 NO ACTION），
由 `app.core.twofactor.revoke` 显式停用。

Revision ID: 0004_two_factor
Revises: 0003_patient_enc_width
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004_two_factor"
down_revision: str | None = "0003_patient_enc_width"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "two_factor_secrets",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        # 密文（hex）。TOTP 密钥必须能**重算**，所以不能像密码那样只存哈希。
        sa.Column("secret_enc", sa.String(length=512), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        # 防重放：已消费的最大 TOTP 时间步计数器
        sa.Column("last_used_counter", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_two_factor_secrets_user_id", "two_factor_secrets", ["user_id"], unique=False
    )

    op.create_table(
        "login_challenges",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("challenge_token", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        # 一次性：验过即置 True
        sa.Column("used", sa.Boolean(), nullable=False),
        sa.Column("client_ip", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("challenge_token"),
    )
    op.create_index("ix_login_challenges_user_id", "login_challenges", ["user_id"], unique=False)
    op.create_index(
        "ix_login_challenges_expires_at", "login_challenges", ["expires_at"], unique=False
    )
    op.create_index(
        "ix_login_challenges_challenge_token",
        "login_challenges",
        ["challenge_token"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_login_challenges_challenge_token", table_name="login_challenges")
    op.drop_index("ix_login_challenges_expires_at", table_name="login_challenges")
    op.drop_index("ix_login_challenges_user_id", table_name="login_challenges")
    op.drop_table("login_challenges")
    op.drop_index("ix_two_factor_secrets_user_id", table_name="two_factor_secrets")
    op.drop_table("two_factor_secrets")
