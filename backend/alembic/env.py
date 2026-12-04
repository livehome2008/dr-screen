"""Alembic 迁移环境（schema 管理的唯一来源）。

设计要点：

1. **迁移是 schema 的唯一来源**。`Base.metadata.create_all` 不再用于生产路径 ——
   它会静默建出"迁移里没有"的表，导致 `autogenerate` 再也检测不到漂移，
   迁移基线从此失真。应用启动改为**程序化执行 `upgrade head`**。

2. **URL 来自应用配置**（`DR_DATABASE_URL`），不写在 `alembic.ini` 里 ——
   同一套迁移脚本要能在 SQLite / PostgreSQL 上跑，URL 不该被 ini 锁死。

3. **SQLite 用 batch 模式**。SQLite 不支持大部分 ALTER，用 batch 模式包装
   可以在 SQLite 上做"增列 / 改类型 / 删列"，否则迁移只在 PostgreSQL 上可用。

4. **拒绝空迁移**。`process_revision_directives` 把没有实际变更的
   autogenerate 结果标记为 `--autogenerate` 空转，避免污染版本历史。
"""

from __future__ import annotations

import logging
import os
from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context
from app.core.base import Base
from app.core.config import settings

# 导入所有模型，确保 Base.metadata 完整
from app.models import entities  # noqa: F401

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Alembic 默认在 INFO 级别打印 "Detected added table ..." / "setup plugin ..."。
# 这些噪声会污染 CLI 的 JSON 输出，CI 解析会失败 —— 默认压到 WARNING。
# 需要排查迁移问题时设 DR_ALEMBIC_VERBOSE=1。
if os.environ.get("DR_ALEMBIC_VERBOSE", "").lower() in ("1", "true", "yes"):
    logging.getLogger("alembic").setLevel(logging.INFO)
else:
    logging.getLogger("alembic").setLevel(logging.WARNING)

# URL 来源优先级：
#   1. 调用方显式传入的 URL（如 `app.core.migrations.upgrade(url=...)`）—— ini 占位符已被替换
#   2. 应用配置 `settings.database_url`
# ini 里的 `driver://user:pass@localhost/dbname` 是**占位符**，不是真实 URL。
_URL_PLACEHOLDER = "driver://user:pass@localhost/dbname"
_configured_url = config.get_main_option("sqlalchemy.url", "")
if not _configured_url or _configured_url == _URL_PLACEHOLDER:
    config.set_main_option("sqlalchemy.url", settings.database_url)

target_metadata = Base.metadata

#: 不参与 autogenerate 的表（由 alembic 自己管理）
EXCLUDED_TABLES = {"alembic_version"}

#: 纯向量表（无 ORM 模型），由 `0002_kb_vector_entries` 手工管理。
#: 必须排除在 autogenerate 之外 —— 否则会生成 DROP TABLE 迁移清空生产向量库。
VECTOR_TABLES = {"kb_vector_entries"}


def include_object(obj, name, type_, reflected, compare_to) -> bool:
    """过滤 autogenerate 对象。

    - `alembic_version` 由 Alembic 自己维护，不能被当成业务表迁移
    - `kb_vector_entries` 是**纯向量表**（无 ORM 模型），由 `0002` 迁移手工管理。
      它必须被排除 —— 否则 autogenerate 会认为"数据库里有这张表但模型里没有"，
      生成一个 DROP TABLE 的迁移，把生产向量库清空。
    """
    return not (type_ == "table" and name in (EXCLUDED_TABLES | VECTOR_TABLES))


def process_revision_directives(context, revision, directives) -> None:
    """把空迁移标记为 `empty`（不写入版本历史）。

    没有实际 schema 变更的 autogenerate 结果如果照常提交，
    会让版本历史出现一堆"什么都没做"的噪声 revision。
    """
    if getattr(config.cmd_opts, "autogenerate", False):
        script = directives[0]
        if script.upgrade_ops.is_empty():
            directives[:] = []
            print("autogenerate 结果为空：模型与迁移已一致，无需生成新 revision")


def _configure(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        include_object=include_object,
        process_revision_directives=process_revision_directives,
        # SQLite 不支持大部分 ALTER —— batch 模式包装后可在 SQLite 上迁移
        render_as_batch=connection.dialect.name == "sqlite",
    )


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL，不连库。"""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def _apply_sqlite_pragmas(connection) -> None:
    """给 SQLite 连接设置 PRAGMA —— **仅测试环境生效**。

    ## 为什么需要

    SQLite 默认 `synchronous=FULL` + `journal_mode=DELETE`，
    意味着**每一次事务提交都要 fsync 到磁盘**。
    而基线迁移里有 30 处 `batch_alter_table`（SQLite 上每处都是
    「建临时表 -> 拷数据 -> 删旧表 -> 改名」的**整表重建**），
    加上 20 张表的 CREATE —— 一次迁移要触发**几十次** fsync。

    在 CI 的 2 核 runner 上（磁盘 I/O 慢），实测一次迁移要 **20 秒**；
    本地只要 0.3 秒 —— **70 倍差距**，而 CPU 只解释得了 4 倍。
    剩下的就是 fsync。

    ## 为什么只在测试环境调

    - `synchronous=OFF` **不保证断电后的一致性** ——
      迁移是**改 schema 的操作**，中途崩溃可能留下半迁移的库。
      这在生产上绝对不能接受。
    - 但在**测试**里，库是用完就删的临时文件，
      崩溃最多让这次测试失败，**不可能损坏生产数据**。

    ## 怎么启用

    设环境变量 `DR_SQLITE_FAST_MIGRATION=1`。
    测试的 conftest 会设它；生产**不会** —— 默认是关的。

    注意这**只影响迁移引擎**（`alembic/env.py`），
    应用自己的连接（`app/core/db.py`）始终用 `synchronous=NORMAL`。
    """
    if connection.dialect.name != "sqlite":
        return
    if os.environ.get("DR_SQLITE_FAST_MIGRATION", "").lower() not in ("1", "true", "yes"):
        return
    try:
        # 注意：必须用 `connection.connection` 拿到**底层 DBAPI 连接**。
        # `connection.exec_driver_sql` 会走 SQLAlchemy 的连接池，
        # 而 `synchronous` 是**每连接**生效的设置 ——
        # 在别的连接上设它，对当前这条连接无效。
        raw = connection.connection.cursor()
        raw.execute("PRAGMA synchronous=OFF")
        raw.execute("PRAGMA journal_mode=MEMORY")
        raw.close()
    except Exception:  # pragma: no cover - pragma 设置失败不应阻断迁移
        pass


def run_migrations_online() -> None:
    """在线模式：连库执行迁移。"""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        _apply_sqlite_pragmas(connection)
        _configure(connection)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
