"""患者敏感字段列宽 256 -> 512

`patients.name_enc` / `patients.id_card_enc` 存的是 **hex 编码的密文**。
hex 让长度翻倍，再加 12 字节 nonce 与 16 字节 GCM tag：

    密文字符数 = 2 * (len(明文 utf-8 字节) + 12 + 16)

64 字中文姓名 = 192 字节明文 → 440 字符密文，**放不进 VARCHAR(256)**。

## 为什么这是个真问题而不是理论问题

- **PostgreSQL**：超长直接报错 —— 至少会炸得响。
- **SQLite**：**静默截断** —— 截掉的正是密文尾部，
  解密时 `InvalidTag` → `decrypt_field` 走 except 分支返回原始十六进制串 →
  医师端列表和患者端脱敏拿到的都是乱码。
  全程不报错、不告警。

同一个 bug 还有一个更隐蔽的表现：`encrypt_field` 的旧实现
把 `AESGCM.encrypt()` 的返回值直接 `.hex()` 存储，而 `AESGCM.encrypt`
**不包含 nonce**（只返回 `ciphertext || tag`）。
于是历史上写入的所有密文**根本解不开**，一律显示为十六进制串。
这已在 `app/core/security.py` 修复（显式拼接 nonce）。

## 为什么两种方言都要处理

`ALTER TABLE ... ALTER COLUMN ... TYPE VARCHAR(512)` 在 PostgreSQL 上是
元数据操作，不重写数据、不加锁表。

SQLite 不支持 `ALTER COLUMN`，但 SQLite **忽略** VARCHAR 长度
（只做类型亲和性检查），所以这张表本来就存得下 440 字符。
不过 SQLite 的**列类型元数据**里记着 256 ——
schema 漂移检查比对的是 `Base.metadata` 与实际库里的列类型，
不改就会被判为漂移，CI 的守门用例会红。

所以用 `batch_alter_table`：PG 直接发 ALTER，SQLite 重建表改列宽。

Revision ID: 0003_patient_enc_width
Revises: 0002_kb_vector_entries
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003_patient_enc_width"
down_revision: str | None = "0002_kb_vector_entries"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("patients") as batch:
        batch.alter_column(
            "name_enc", type_=sa.String(512), existing_type=sa.String(256)
        )
        batch.alter_column(
            "id_card_enc", type_=sa.String(512), existing_type=sa.String(256)
        )


def downgrade() -> None:
    # 降级会**截断**超长密文，导致这些行的密文不可解。
    # 这是降级的固有代价（VARCHAR(256) 装不下 440 字符密文），
    # 所以降级不是无损操作 —— 升级回 0003 即可恢复。
    with op.batch_alter_table("patients") as batch:
        batch.alter_column(
            "name_enc", type_=sa.String(256), existing_type=sa.String(512)
        )
        batch.alter_column(
            "id_card_enc", type_=sa.String(256), existing_type=sa.String(512)
        )
