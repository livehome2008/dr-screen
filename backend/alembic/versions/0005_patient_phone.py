"""患者手机号加密列

随访联系（FR-8-06）需要患者手机号 ——
没有它，失访预警只能变成一条躺在待办清单里的死记录，
因为**没有任何办法联系到患者**。

## 为什么加密存储

手机号是**个人信息**（PIPL 意义上的敏感个人信息）。
和姓名/身份证一样，用 `encrypt_field`（AES-256-GCM）存密文。

列宽 512：hex 编码让密文长度翻倍，
11 位手机号 -> 11 字节明文 + 12 字节 nonce + 16 字节 tag
-> 39 字节 -> 78 个 hex 字符。给 512 是为了与 `name_enc` 保持同一量级
（中文姓名更长）。

Revision ID: 0005_patient_phone
Revises: 0004_two_factor
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005_patient_phone"
down_revision: str | None = "0004_two_factor"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("patients") as batch:
        batch.add_column(sa.Column("phone_enc", sa.String(512), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("patients") as batch:
        batch.drop_column("phone_enc")
