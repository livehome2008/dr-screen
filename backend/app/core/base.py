"""SQLAlchemy 声明式基类。

**单独成模块**是刻意的 —— `app.core.db` 会创建引擎，而创建引擎需要
目标数据库的 DBAPI 驱动（如 `psycopg`）。迁移环境（`alembic/env.py`）
只需要 `Base.metadata`，不需要连库：

    alembic upgrade head --sql   # 离线生成 PostgreSQL DDL

如果 `env.py` 从 `app.core.db` 导入 `Base`，在没有装驱动（或生成的是
另一种方言的 SQL）时就会 `ModuleNotFoundError` 直接崩掉。
"""

from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """所有 ORM 实体的声明式基类。"""
