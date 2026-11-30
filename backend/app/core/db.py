"""数据库会话与引擎。

schema 管理由 **Alembic 独占**（见 `alembic/versions/`）。

这里**不再**提供 `create_all` 入口 —— `Base.metadata.create_all` 会静默建出
"迁移里没有"的表，导致 `alembic revision --autogenerate` 再也检测不到漂移，
迁移基线从此失真。需要建表请执行 `alembic upgrade head`。

注意：声明式基类在 `app.core.base` —— 迁移环境只需要 metadata，
不需要这里的引擎（创建引擎要求目标数据库的驱动已安装）。
"""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.core.base import Base
from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


def _connect_args() -> dict:
    """按数据库类型给出连接参数。

    ## SQLite 的并发写

    SQLite 是**库级**写锁：同一时刻只允许一个写事务。
    后台 worker 与 API 请求并发写时，默认 5 秒的 busy timeout
    偶尔会超时，表现为 `sqlite3.OperationalError: database is locked`。

    `timeout=30` 把等待时间放宽到 30 秒 —— 在单机低并发场景下，
    这足以让写事务依次完成。

    **但这只是缓解，不是根治**：
    - 生产环境应当用 PostgreSQL（见 `.env.example` 的 `DR_DATABASE_URL`），
      它有 MVCC，行级锁，不存在库级写锁。
    - 需要更高并发时，`journal_mode=WAL` 能让读不阻塞写。
    """
    if not settings.database_url.startswith("sqlite"):
        return {}
    return {
        "check_same_thread": False,  # worker 线程要能用同一个引擎
        "timeout": 30,  # 库级写锁的等待上限（秒）
    }


engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    future=True,
    connect_args=_connect_args(),
)


if settings.database_url.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _record) -> None:
        """开启 WAL 模式。

        WAL（Write-Ahead Logging）让**读不阻塞写**、**写不阻塞读** ——
        这是 SQLite 支持多读一写并发的关键。

        默认的 rollback journal 模式下，读事务会阻塞写事务，
        后台 worker 与 API 请求并发时容易出现 `database is locked`。

        WAL 需要数据库文件在支持它的文件系统上（本地磁盘没问题，
        网络文件系统不一定）—— 失败时静默降级回默认模式。
        """
        try:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()
        except Exception:  # pragma: no cover - 某些文件系统不支持 WAL
            logger.warning("sqlite_wal_unavailable", url=settings.database_url)


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

__all__ = ["Base", "SessionLocal", "engine", "get_db"]


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
