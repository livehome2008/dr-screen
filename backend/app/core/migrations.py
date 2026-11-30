"""程序化数据库迁移（`alembic upgrade head` 的 Python 入口）。

设计取舍：**应用启动时是否自动迁移**是一个有后果的部署选择。

- **显式迁移**（`alembic upgrade head` 由运维/CI 执行）：生产环境更安全 ——
  多副本同时启动时自动迁移会争抢 DDL 锁，且 schema 变更不该由应用进程触发。
- **自动迁移**（本模块的 `ensure_schema(auto="auto")`）：部署简单，单副本友好。

因此本模块按配置 `DR_AUTO_MIGRATE` 提供三种模式：

- `off`（生产推荐）：只**校验** schema 是否已是 head，落后则抛错
- `auto`（默认，local/docker 友好）：落后时自动升到 head
- `always`：无条件升级（用于容器的一次性迁移任务）

**校验模式发现 schema 落后时必须显式失败**，而不是继续跑 ——
让应用在旧 schema 上跑起来，比启动失败危险得多。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

#: 不参与 autogenerate 的表（alembic 自己管理 + 纯向量表）
#:
#: `kb_vector_entries` 无 ORM 模型、由 `0002_kb_vector_entries` 手工管理。
#: 必须排除 —— 否则漂移检测会报"库里有这张表但模型里没有"，
#: CI 永远红，且"修法"（生成 DROP TABLE 迁移）会清空生产向量库。
EXCLUDED_TABLES = {"alembic_version", "kb_vector_entries"}


def _alembic_verbose() -> bool:
    """是否输出 Alembic 的 INFO 级细节日志。"""
    return os.environ.get("DR_ALEMBIC_VERBOSE", "").lower() in ("1", "true", "yes")


# Alembic 在 **import 时**就会以 INFO 级别打印 "setup plugin ..."（1.18+ 的插件注册），
# 并在 autogenerate 时打印 "Detected added table ..."。
# 这些噪声会污染 CLI 的 JSON 输出（CI 解析会失败），因此必须在 import alembic **之前**
# 把级别压到 WARNING。需要排查迁移问题时设 DR_ALEMBIC_VERBOSE=1。
if not _alembic_verbose():
    logging.getLogger("alembic").setLevel(logging.WARNING)

from alembic.config import Config  # noqa: E402
from alembic.runtime.migration import MigrationContext  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402

from alembic import command  # noqa: E402

#: backend/ 目录（alembic.ini 与 alembic/ 都在这里）
BACKEND_ROOT = Path(__file__).resolve().parents[2]


class MigrationError(RuntimeError):
    """迁移失败或 schema 落后。"""


def _include_object(obj, name, type_, reflected, compare_to) -> bool:
    """过滤 Alembic 自己的表与纯向量表（与 `alembic/env.py` 保持一致）。

    `kb_vector_entries` 无 ORM 模型、由 `0002` 迁移手工管理 ——
    不排除的话，漂移检测会报"库里有这张表但模型里没有"，
    CI 会永远红，且修法（生成 DROP TABLE 迁移）会清空生产向量库。
    """
    return not (type_ == "table" and name in EXCLUDED_TABLES)


def _alembic_config(url: str | None = None) -> Config:
    """构造 Alembic 配置。

    URL 来自应用配置而不是 `alembic.ini`，这样同一套脚本能跑在任意数据库上。
    """
    ini_path = BACKEND_ROOT / "alembic.ini"
    if not ini_path.is_file():
        raise MigrationError(f"找不到 alembic.ini: {ini_path}")
    cfg = Config(str(ini_path))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    if url:
        cfg.set_main_option("sqlalchemy.url", url)
    else:
        cfg.set_main_option("sqlalchemy.url", settings.database_url)
    # alembic 需要能 import app.*（env.py 依赖 app.core.base / app.models）
    cfg.set_main_option("prepend_sys_path", str(BACKEND_ROOT))
    return cfg


def current_revision(url: str | None = None) -> str | None:
    """当前库上的 revision（未初始化时为 None）。"""
    cfg = _alembic_config(url)
    with create_engine(cfg.get_main_option("sqlalchemy.url")).connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def head_revision(url: str | None = None) -> str | None:
    """代码里最新的 revision。"""
    cfg = _alembic_config(url)
    return ScriptDirectory.from_config(cfg).get_current_head()


def is_up_to_date(url: str | None = None) -> bool:
    """库上的 schema 是否与代码一致。"""
    return current_revision(url) == head_revision(url)


def upgrade(revision: str = "head", url: str | None = None) -> None:
    """升级到指定 revision。"""
    cfg = _alembic_config(url)
    logger.info("alembic_upgrade_start", target=revision)
    command.upgrade(cfg, revision)
    logger.info("alembic_upgrade_done", revision=current_revision(url))


def downgrade(revision: str, url: str | None = None) -> None:
    """降级到指定 revision。"""
    cfg = _alembic_config(url)
    logger.info("alembic_downgrade_start", target=revision)
    command.downgrade(cfg, revision)
    logger.info("alembic_downgrade_done", revision=current_revision(url))


def schema_drift(url: str | None = None) -> dict[str, Any]:
    """检测库上的 schema 与模型定义是否漂移。

    用 Alembic 的 autogenerate 比较当前库与 `Base.metadata`，
    返回差异列表。**这是"模型改了但忘了写迁移"的探针**。
    """
    from alembic.autogenerate import compare_metadata
    from alembic.runtime.migration import MigrationContext

    from app.core.base import Base
    from app.models import entities  # noqa: F401

    cfg = _alembic_config(url)
    engine = create_engine(cfg.get_main_option("sqlalchemy.url"))

    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn,
            opts={
                "compare_type": True,
                "compare_server_default": True,
                "include_object": _include_object,
                "render_as_batch": conn.dialect.name == "sqlite",
            },
        )
        diffs = compare_metadata(context, Base.metadata)

    # 归一化成可读结构
    out: list[dict[str, Any]] = []
    for d in diffs:
        out.append(
            {
                "type": _diff_type(d),
                "object": _describe(d),
            }
        )
    return {"drift_count": len(out), "diffs": out, "has_drift": bool(out)}


def _diff_type(diff: Any) -> str:
    """diff 的操作类型（add_table / remove_column / ...）。"""
    if isinstance(diff, tuple):
        return str(diff[0]) if diff else "unknown"
    return type(diff).__name__


def _describe(diff: Any) -> str:
    """把 diff 对象转成一句人话。

    Alembic 的 diff 是 namedtuple，第一个元素是操作名，其后是操作对象。
    """
    if isinstance(diff, tuple):
        parts = [str(p) for p in diff[1:] if p is not None]
        return ": ".join(parts) if parts else str(diff[0])
    name = getattr(diff, "name", None)
    tablename = getattr(diff, "table_name", None)
    if name and tablename:
        return f"{tablename}.{name}"
    if tablename:
        return tablename
    return str(name or diff)


def ensure_schema(*, auto: str | None = None) -> dict[str, Any]:
    """确保 schema 就绪（应用启动时调用）。

    `auto` 取值：

    - `off` —— 只校验，落后则抛 `MigrationError`（**不自动改生产库**）
    - `auto` —— 落后则自动升级到 head
    - `always` —— 无条件执行 `upgrade head`

    返回本次的处理结果摘要。
    """
    mode = (auto or settings.auto_migrate).lower()
    if mode not in ("off", "auto", "always"):
        raise MigrationError(f"非法 DR_AUTO_MIGRATE 取值: {mode!r}，应为 off/auto/always")

    current = current_revision()
    head = head_revision()

    if mode == "always":
        upgrade("head")
        return {"mode": mode, "action": "upgraded", "from": current, "to": head_revision()}

    if current == head:
        logger.info("schema_up_to_date", revision=current)
        return {"mode": mode, "action": "noop", "revision": current}

    if mode == "off":
        raise MigrationError(
            f"数据库 schema 落后于代码版本：库={current} 代码={head}。"
            f"请执行 `alembic upgrade head` 后再启动（DR_AUTO_MIGRATE={mode}）。"
        )

    # auto
    logger.warning("schema_behind_migrating", current=current, head=head)
    upgrade("head")
    return {"mode": mode, "action": "migrated", "from": current, "to": head_revision()}
