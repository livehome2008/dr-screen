"""移除 login_challenges 上重复的唯一约束

迁移 0004 建表时给 `challenge_token` 同时建了**唯一约束**和**唯一索引**，
但模型声明是 `unique=True, index=True` —— 在 SQLAlchemy 里这两个参数
组合只会生成一个**唯一索引**，不会额外产生 UniqueConstraint。

## 为什么是漂移

`python -m app.migrate check` 用 alembic 的 `compare_metadata` 拿模型定义
和数据库实际结构对比，期望的是「只有唯一索引」，实际数据库里多了一个
唯一约束，于是报 remove_constraint 漂移。

## 为什么必须修而不是忽略

漂移校验是**守门条件**：schema 和模型不一致时服务拒绝启动。
生产环境跑 `migrate` 会直接 exit 1，api / worker / web 全部起不来。

## 为什么选删约束而不是改模型

项目的既有约定是「唯一性靠唯一索引表达」（见 0001：`patients.empi_hash`、
`users.username`、`exam_orders.order_no` 等都是
`batch_op.create_index(..., unique=True)`，没有独立的 UniqueConstraint）。
所以对齐到约定、删掉冗余约束是正确的方向。

唯一索引还在，唯一性保证不受影响，只是消除重复结构。

## 为什么迁移要分方言

冗余约束在两个数据库里的**形态不同**：

- PostgreSQL：未命名唯一约束被自动命名为 `<table>_<column>_key`，
  即 `login_challenges_challenge_token_key`，可以直接 drop。
- SQLite：`UNIQUE (challenge_token)` 是**未命名**约束，
  反射出来的 name 是 None，alembic 的 drop_constraint 直接按名字找不到，
  会抛 `ValueError: No such constraint`。
  这里给 batch_alter_table 挂一个 naming_convention，让它在重建表的
  过程中给这个未命名约束套上一个确定的名字，然后再删。

Revision ID: 0006_drop_login_challenge_uq
Revises: 0005_patient_phone
Create Date: 2026-12-02

注意：revision id 必须**不超过 32 个字符**。
    alembic_version.version_num 列是 VARCHAR(32)，超长会直接
    DataError: value too long for type character varying(32)。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0006_drop_login_challenge_uq"
down_revision: str | None = "0005_patient_phone"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: PostgreSQL 里未命名唯一约束的默认命名：<table>_<column>_key
PG_CONSTRAINT_NAME = "login_challenges_challenge_token_key"

#: SQLite 路径下由 naming_convention 赋予的名字
SQLITE_CONSTRAINT_NAME = "uq_login_challenges_challenge_token"

#: batch_alter_table 重建表时用来给未命名约束套名字的命名约定
SQLITE_NAMING_CONVENTION = {
    "uq": "uq_%(table_name)s_%(column_0_name)s",
}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.drop_constraint(PG_CONSTRAINT_NAME, "login_challenges", type_="unique")
        return

    # SQLite（及其他不支持直接 DROP CONSTRAINT 的方言）：
    # batch 模式会重建表，naming_convention 让未命名约束获得确定名字。
    with op.batch_alter_table(
        "login_challenges", naming_convention=SQLITE_NAMING_CONVENTION
    ) as batch:
        batch.drop_constraint(SQLITE_CONSTRAINT_NAME, type_="unique")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.create_unique_constraint(PG_CONSTRAINT_NAME, "login_challenges", ["challenge_token"])
        return

    with op.batch_alter_table(
        "login_challenges", naming_convention=SQLITE_NAMING_CONVENTION
    ) as batch:
        batch.create_unique_constraint(SQLITE_CONSTRAINT_NAME, ["challenge_token"])
