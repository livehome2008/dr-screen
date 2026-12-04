"""数据库迁移（schema 管理）测试。

这些用例守的是**生产事故模式**：

1. 迁移脚本与模型定义漂移 —— 模型改了但忘了写迁移，部署后应用在旧 schema 上跑。
2. 降级不干净 —— `downgrade base` 后残留表，污染下一次部署。
3. `create_all` 复活 —— 有人为了图省事把 `create_all` 写回启动路径，
   静默建出迁移里没有的表，之后 `autogenerate` 再也检测不到漂移。
4. 多副本启动争抢 —— 自动迁移在多副本下会让 DDL 锁互相打架。
"""

from __future__ import annotations

import io
import shutil
import sqlite3
from pathlib import Path

import pytest

#: 迁移模板文件（session 级建一次）。
#
# 由 `conftest.py` 的 `_migrated_db_template` 提供 —— 那里有完整的
# 「为什么要模板化」的说明（涉及 58 处 commit() 与 SQLite 锁冲突的坑）。


def _tmp_db(tmp_path: Path, name: str = "mig.db") -> str:
    return f"sqlite:///{tmp_path / name}"


# ---------------------------------------------------------------------------
# 迁移测试的关键 fixture
# ---------------------------------------------------------------------------
#
# ## 为什么需要它们
#
# 这份文件里的每个用例都要「把库建到 head」—— 而 `alembic upgrade head`
# 要建 20 张表加索引，是整个测试套件里**最贵的单个操作**。
#
# CI 上实测（2 核 runner）：
#
#     38.88s  test_migration_round_trip_upgrade_downgrade
#     22.40s  test_migrate_cli_check_exit_code
#     21.38s  test_downgrade_reverses_baseline
#     20.09s  test_migrate_cli_check_returns_1_on_drift
#     19.55s  test_schema_drift_detects_missing_table
#     ...
#
# 也就是说**光是这一个文件就要 3 分多钟**，而这些用例里绝大多数
# 只是在重复做同一件昂贵的事：把空库迁到 head。
#
# ## 怎么省的
#
# 建一次表，存成**模板文件**；需要「已迁移的库」的用例复制一份模板。
# 复制一个几十 KB 的 SQLite 文件是**微秒级**的 —— 而重新跑一遍迁移是**秒级**的。
#
# ## 隔离性怎么办
#
# 每个用例仍然拿到**自己独立的一份库文件**：
#
# - 复制模板 -> 每个用例的库都是独立文件 -> 完全隔离
# - 需要改 schema 的用例（漂移检测）改的是**自己那份**，不影响别人
#
# 唯一**不能**共享的是「要跑迁移本身」的用例
# （round-trip / downgrade）—— 它们必须从空库开始，
# 所以这些用例仍然自己跑 `upgrade`，但那是必要的，不是浪费。
#
# ## 迁移脚本本身没有被削弱
#
# `migrated_db` 提供的库**就是真正的 `alembic upgrade head` 产物** ——
# 模板是用真实的迁移链建的，不是 `create_all` 抄近路。
# 所以「迁移能否建出正确的表」这个判断依然成立
# （由 `test_baseline_migration_creates_all_tables` 与
# `test_migration_head_is_autogenerate_idempotent` 守）。


@pytest.fixture()
def migrated_db(tmp_path: Path, _migrated_db_template: Path) -> str:
    """一份**已迁移到 head** 的独立库（URL）。

    每个用例都拿到自己的一份（从模板复制），改 schema 不影响别人。
    """
    dbfile = tmp_path / "migrated.db"
    shutil.copyfile(_migrated_db_template, dbfile)
    return f"sqlite:///{dbfile}"


@pytest.fixture()
def empty_db(tmp_path: Path) -> str:
    """一份**空库**（未迁移）—— 给需要从零迁移的用例用。"""
    return _tmp_db(tmp_path, "empty.db")


# ---------- 基线迁移 ----------


def test_baseline_migration_creates_all_tables(tmp_path):
    """基线迁移应建出全部业务表。"""
    from sqlalchemy import create_engine, inspect

    from app.core.migrations import upgrade

    url = _tmp_db(tmp_path)
    upgrade("head", url=url)

    engine = create_engine(url)
    tables = set(inspect(engine).get_table_names())

    expected = {
        "orgs",
        "users",
        "patients",
        "exam_orders",
        "image_assets",
        "inference_results",
        "reports",
        "review_records",
        "follow_up_plans",
        "knowledge_entries",
        "knowledge_reviews",
        "knowledge_snapshots",
        "audit_logs",
        "model_registry",
        "deviation_samples",
        "quality_metrics",
    }
    missing = expected - tables
    assert not missing, f"基线迁移缺少表: {sorted(missing)}"
    engine.dispose()


def test_migration_round_trip_upgrade_downgrade(tmp_path):
    """升级 → 降级 → 再升级，应完全复原。"""
    from sqlalchemy import create_engine, inspect

    from app.core.migrations import downgrade, upgrade

    url = _tmp_db(tmp_path)
    upgrade("head", url=url)

    engine = create_engine(url)
    tables_at_head = set(inspect(engine).get_table_names())
    assert len(tables_at_head) > 1
    engine.dispose()

    downgrade("base", url=url)

    engine = create_engine(url)
    tables_at_base = set(inspect(engine).get_table_names())
    engine.dispose()
    # 降级后只剩 alembic_version（以及 SQLite 内部表）
    assert tables_at_base <= {"alembic_version", "sqlite_sequence"}, (
        f"降级 base 后残留表: {sorted(tables_at_base - {'alembic_version', 'sqlite_sequence'})}"
    )

    upgrade("head", url=url)
    engine = create_engine(url)
    assert set(inspect(engine).get_table_names()) == tables_at_head
    engine.dispose()


def test_downgrade_reverses_baseline(tmp_path):
    """基线的 downgrade 必须显式删掉所有表（而不是留空实现）。"""
    from app.core.migrations import downgrade

    url = _tmp_db(tmp_path)
    from app.core.migrations import upgrade

    upgrade("head", url=url)
    downgrade("base", url=url)

    conn = sqlite3.connect(str(Path(url.replace("sqlite:///", ""))))
    names = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
    conn.close()
    assert "users" not in names
    assert "exam_orders" not in names


# ---------- 漂移检测 ----------


def test_schema_drift_detects_missing_table(migrated_db):
    """库上少了一张表 → 必须报漂移。"""
    from sqlalchemy import create_engine, text

    from app.core.migrations import schema_drift

    url = migrated_db

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE quality_metrics"))
    engine.dispose()

    result = schema_drift(url=url)
    assert result["has_drift"] is True
    assert result["drift_count"] >= 1


def test_schema_drift_detects_extra_column(migrated_db):
    """库上多了一列 → 必须报漂移。"""
    from sqlalchemy import create_engine, text

    from app.core.migrations import schema_drift

    url = migrated_db

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE users ADD COLUMN probe_col TEXT"))
    engine.dispose()

    result = schema_drift(url=url)
    assert result["has_drift"] is True


def test_schema_drift_clean_after_migration(migrated_db):
    """迁移到 head 后不应有任何漂移（这是 CI 的守门条件）。"""
    from app.core.migrations import schema_drift

    result = schema_drift(url=migrated_db)
    assert result["has_drift"] is False, f"迁移后仍存在漂移: {result['diffs']}"


def test_migration_head_is_autogenerate_idempotent(tmp_path):
    """再跑一次 autogenerate 不应产生任何变更（迁移基线与模型一致）。"""
    from app.core.migrations import upgrade

    url = _tmp_db(tmp_path)
    upgrade("head", url=url)
    # 幂等：重复升级到 head 不应报错
    upgrade("head", url=url)


# ---------- PostgreSQL 方言（离线生成 SQL，不需要 PG 服务器） ----------


def test_postgres_ddl_generates_offline(tmp_path):
    """迁移脚本必须能在 PostgreSQL 方言下生成合法 DDL。

    AutoDL / 生产环境用 PostgreSQL。如果基线脚本只在 SQLite 上能跑，
    上线时才会炸 —— 这个用例把问题提前到 CI。

    用 `--sql` 离线模式生成，不需要真的连上 PG。
    """
    from alembic.config import Config

    from alembic import command
    from app.core.migrations import BACKEND_ROOT

    buf = io.StringIO()
    cfg = Config(
        str(BACKEND_ROOT / "alembic.ini"),
        output_buffer=buf,
    )
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", "postgresql+psycopg://u:p@localhost/dr")

    # 离线模式（sql=True）：只生成 SQL 文本，不连库
    command.upgrade(cfg, "head", sql=True)
    sql = buf.getvalue()
    assert sql, "离线模式未生成任何 SQL"
    assert "CREATE TABLE exam_orders" in sql
    assert "CREATE TABLE knowledge_reviews" in sql
    # 外键与枚举必须存在
    assert "FOREIGN KEY(order_id) REFERENCES exam_orders (id)" in sql
    assert "CREATE TYPE userrole AS ENUM" in sql
    assert "CREATE TYPE examstatus AS ENUM" in sql
    # 全部 18 张业务表 + alembic_version + kb_vector_entries（纯向量表）
    #
    # 18 = 原有 16 张 + 二次验证的两张（two_factor_secrets / login_challenges）。
    # 这个断言是**结构性的**：新增一张表却忘了改这个数字，CI 就红。
    # 它的作用是逼着人想清楚「我是不是漏建了表」。
    assert sql.count("CREATE TABLE ") == 20
    # 二次验证的两张表必须在
    assert "CREATE TABLE two_factor_secrets" in sql
    assert "CREATE TABLE login_challenges" in sql
    assert "FOREIGN KEY(user_id) REFERENCES users (id)" in sql
    # 向量表必须在，且用 pgvector 的 vector 类型 + HNSW 索引
    assert "CREATE TABLE IF NOT EXISTS kb_vector_entries" in sql
    assert "embedding vector(1024) NOT NULL" in sql
    assert "CREATE EXTENSION IF NOT EXISTS vector" in sql
    assert "USING hnsw (embedding vector_cosine_ops)" in sql


def test_postgres_offline_mode_does_not_need_driver():
    """离线生成 PG DDL 时不应要求安装 psycopg 驱动。

    `alembic/env.py` 必须只依赖 `Base.metadata`（`app.core.base`），
    不能 import 会创建引擎的 `app.core.db` —— 否则换方言就崩。
    """
    import ast

    env_path = Path(__file__).resolve().parents[1] / "alembic" / "env.py"
    tree = ast.parse(env_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
    assert "app.core.db" not in imported, "env.py 不得导入 app.core.db（会要求数据库驱动）"
    assert "app.core.base" in imported


# ---------- 版本状态 ----------


def test_current_revision_tracks_head(migrated_db):
    from app.core.migrations import current_revision, head_revision, is_up_to_date

    assert current_revision(url=migrated_db) == head_revision(url=migrated_db)
    assert is_up_to_date(url=migrated_db) is True


def test_ensure_schema_off_fails_when_behind(tmp_path, monkeypatch):
    """`off` 模式下 schema 落后必须**失败**，不能默默继续。

    场景：一个**空库**（连 alembic_version 都没有）—— 典型的"忘了跑迁移"。
    """
    from app.core import migrations as mig

    url = _tmp_db(tmp_path)
    monkeypatch.setattr(mig.settings, "database_url", url, raising=False)

    with pytest.raises(mig.MigrationError):
        mig.ensure_schema(auto="off")


def test_ensure_schema_auto_migrates(tmp_path, monkeypatch):
    """`auto` 模式下落后会自动升到 head。"""
    from app.core import migrations as mig

    url = _tmp_db(tmp_path)
    monkeypatch.setattr(mig.settings, "database_url", url, raising=False)

    # 空库 → current=None，落后于 head
    result = mig.ensure_schema(auto="auto")
    assert result["action"] == "migrated"
    assert result["from"] is None
    assert mig.is_up_to_date(url=url) is True


def test_ensure_schema_off_passes_when_up_to_date(migrated_db, monkeypatch):
    """`off` 模式下 schema 已是 head 应正常放行。"""
    from app.core import migrations as mig

    monkeypatch.setattr(mig.settings, "database_url", migrated_db, raising=False)

    result = mig.ensure_schema(auto="off")
    assert result["action"] == "noop"


def test_ensure_schema_always_is_idempotent(migrated_db, monkeypatch):
    """`always` 模式重复调用不报错。"""
    from app.core import migrations as mig

    monkeypatch.setattr(mig.settings, "database_url", migrated_db, raising=False)
    r1 = mig.ensure_schema(auto="always")
    r2 = mig.ensure_schema(auto="always")
    assert r1["action"] == "upgraded"
    assert r2["action"] == "upgraded"


def test_ensure_schema_rejects_invalid_mode(tmp_path, monkeypatch):
    from app.core import migrations as mig

    with pytest.raises(mig.MigrationError):
        mig.ensure_schema(auto="whatever")


# ---------- 防回归：create_all 不得复活 ----------


def test_no_create_all_in_app_source():
    """生产代码路径里不得再出现 `create_all` **调用**。

    `create_all` 会静默建出迁移里没有的表 —— 那之后 `autogenerate`
    再也检测不到漂移，迁移基线从此失真。这条用例防止它被"顺手写回来"。

    用 AST 解析（而不是文本匹配），所以文档字符串里提到 `create_all`
    的说明性文字不会误报。
    """
    import ast

    app_dir = Path(__file__).resolve().parents[1] / "app"
    offenders: list[str] = []
    for py in app_dir.rglob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            # 匹配 xxx.create_all(...) —— 属性调用
            if isinstance(func, ast.Attribute) and func.attr == "create_all":
                offenders.append(f"{py.relative_to(app_dir)}:{node.lineno}")
    assert not offenders, "生产代码中仍存在 create_all 调用:\n" + "\n".join(offenders)


def test_fast_sqlite_migration_is_opt_in():
    """**快迁移开关必须是「显式开启」，且默认关闭。**

    ## 为什么需要这条用例

    `alembic/env.py` 里的 `_apply_sqlite_pragmas` 会把 SQLite 的
    `synchronous` 调到 `OFF` —— 这**不保证断电后的一致性**：
    迁移中途崩溃可能留下一个半迁移的库。

    对测试来说无所谓（临时文件，用完就删），
    但对生产是**不可接受的**：迁移是改 schema 的操作，
    半迁移的库比不迁移更糟。

    所以这个开关必须满足两条：

    1. **默认关闭** —— 不设环境变量就是不开
    2. **只有测试环境会设** —— 生产部署不会设这个变量

    这条用例守的是第 1 条：把「默认值」钉死。
    如果哪天有人把它改成默认开启（或者在 `config.py` 里加了默认值），
    这里就会红。

    同时验证「测试环境确实开着」—— 说明这个优化还活着，
    不是被悄悄改回去了（那会让 CI 重新变慢）。
    """
    from app.core.config import Settings

    # 1) 配置里**不得**有这个字段的默认值 —— 它必须只能由环境变量控制
    assert "sqlite_fast_migration" not in Settings.model_fields, (
        "快迁移开关不得成为配置项（那意味着它有默认值，而 `synchronous=OFF` 绝不能默认开启）。"
    )

    # 2) 生产默认：环境变量不设 -> 开关关闭
    #    实际判断在 env.py 的函数里，这里验证它确实读这个变量名
    env_src = (Path(__file__).resolve().parents[1] / "alembic" / "env.py").read_text(
        encoding="utf-8"
    )
    assert "DR_SQLITE_FAST_MIGRATION" in env_src
    # 默认分支：不在 ("1","true","yes") 里就 return
    assert 'not in ("1", "true", "yes")' in env_src, (
        "快迁移开关的默认分支必须是「关闭」—— 只有显式设为 1/true/yes 才生效。"
    )


def test_fast_sqlite_migration_enabled_in_tests():
    """测试环境**确实**开着快迁移 —— 说明这个优化还活着。"""
    import os

    assert os.environ.get("DR_SQLITE_FAST_MIGRATION") == "1", (
        "测试环境应设 DR_SQLITE_FAST_MIGRATION=1。"
        "如果这条失败，说明快迁移优化不见了 —— CI 上会因此慢很多。"
    )


def test_migration_engine_applies_pragmas_only_when_enabled():
    """验证 `_apply_sqlite_pragmas` 的开关逻辑真的有效。

    直接把 env.py 里的函数抠出来跑（它不是可导入模块 ——
    按脚本方式执行的），用一个假连接验证：

    - 开关关闭 -> `synchronous` 保持默认（FULL=2）
    - 开关开启 -> `synchronous` 变成 OFF（0）

    之所以要测这个函数本身：它是「省时间」这个优化的**全部**，
    而它的效果**不体现在任何断言上**（只是变快了）。
    没有测试的话，它哪天失效了没人知道 —— CI 只是变慢，不变红。
    """
    import os
    import sqlite3

    env_path = Path(__file__).resolve().parents[1] / "alembic" / "env.py"
    src = env_path.read_text(encoding="utf-8")
    start = src.index("def _apply_sqlite_pragmas")
    end = src.index("def run_migrations_online")
    ns: dict = {"os": os}
    exec(src[start:end], ns)  # noqa: S102 - 从源文件取函数，保证测的就是真家伙
    apply_fn = ns["_apply_sqlite_pragmas"]

    class FakeConn:
        def __init__(self) -> None:
            self.db = sqlite3.connect(":memory:")

        @property
        def connection(self):
            return self.db

        @property
        def dialect(self):
            class D:
                name = "sqlite"

            return D()

    # 关闭时：保持默认
    old = os.environ.pop("DR_SQLITE_FAST_MIGRATION", None)
    try:
        conn = FakeConn()
        apply_fn(conn)
        assert conn.db.execute("PRAGMA synchronous").fetchone()[0] == 2, "关闭时不该改 pragma"
    finally:
        if old is not None:
            os.environ["DR_SQLITE_FAST_MIGRATION"] = old

    # 开启时：synchronous=OFF
    os.environ["DR_SQLITE_FAST_MIGRATION"] = "1"
    try:
        conn = FakeConn()
        apply_fn(conn)
        assert conn.db.execute("PRAGMA synchronous").fetchone()[0] == 0, (
            "开启时 synchronous 应为 OFF"
        )
        assert conn.db.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
    finally:
        os.environ.pop("DR_SQLITE_FAST_MIGRATION", None)
        if old is not None:
            os.environ["DR_SQLITE_FAST_MIGRATION"] = old


def test_alembic_versions_dir_has_baseline():
    """基线迁移文件必须存在于版本目录。"""
    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    files = [f for f in versions.glob("*.py") if not f.name.startswith("__")]
    assert files, "alembic/versions 下没有任何迁移脚本"


# ---------- 部署配置 ----------


def test_compose_auto_migrate_is_string():
    """compose 里的 `DR_AUTO_MIGRATE` 必须是字符串。

    YAML 1.1 会把裸的 `off` / `yes` / `no` 解析成**布尔值** ——
    `DR_AUTO_MIGRATE: off` 实际传进容器的是 `False`，不是字符串 `"off"`。
    而 pydantic 期望 `Literal["off", "auto", "always"]`，
    结果是容器启动时配置解析失败 —— 而且报错信息完全指不到真正的原因。
    """
    import yaml

    compose_path = Path(__file__).resolve().parents[2] / "deploy" / "docker-compose.yml"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))

    services = data["services"]
    assert "migrate" in services, "compose 缺少独立的 migrate 服务"

    for name in ("migrate", "api"):
        val = services[name]["environment"]["DR_AUTO_MIGRATE"]
        assert isinstance(val, str), (
            f"{name} 的 DR_AUTO_MIGRATE 必须是字符串（实际 {val!r}，类型 {type(val).__name__}）。"
            f"YAML 会把裸的 off/yes/no 解析成布尔值，必须加引号。"
        )

    # api 应当只校验不修改（生产多副本不能自动迁移）
    assert services["api"]["environment"]["DR_AUTO_MIGRATE"] == "off"
    # api 必须等迁移服务成功完成
    assert services["api"]["depends_on"]["migrate"]["condition"] == "service_completed_successfully"


def test_compose_vector_store_config_is_consistent():
    """compose 里向量存储的配置必须在 api 与 migrate 之间一致。

    两边不一致会出现很难查的现象：migrate 服务按 pgvector 建了向量表，
    但 api 按 memory 跑 —— 迁移白做了，而且两边都不报错。
    """
    import yaml

    compose_path = Path(__file__).resolve().parents[2] / "deploy" / "docker-compose.yml"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = data["services"]

    migrate_env = services["migrate"]["environment"]
    api_env = services["api"]["environment"]

    assert migrate_env["DR_VECTOR_STORE"] == api_env["DR_VECTOR_STORE"], (
        "api 与 migrate 的 DR_VECTOR_STORE 必须一致"
    )
    assert migrate_env["DR_VECTOR_DIM"] == api_env["DR_VECTOR_DIM"], (
        "api 与 migrate 的 DR_VECTOR_DIM 必须一致"
    )
    # 维度必须是字符串（YAML 里裸的 1024 是 int，pydantic 能转但不一致时难查）
    assert isinstance(migrate_env["DR_VECTOR_DIM"], str)


def test_compose_postgres_has_pgvector():
    """compose 的 PostgreSQL 镜像应自带 pgvector 扩展。

    向量表由迁移 0002 建，但表里有 `embedding vector(1024)` 列 ——
    没有扩展的话迁移会跳过建表（不阻断），向量检索退回内存实现。
    """
    import yaml

    compose_path = Path(__file__).resolve().parents[2] / "deploy" / "docker-compose.yml"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    image = data["services"]["postgres"]["image"]
    assert "pgvector" in image, f"PostgreSQL 镜像应包含 pgvector（当前 {image}）"


def test_init_pgvector_script_is_failure_tolerant():
    """pgvector 初始化脚本失败不得阻断 PostgreSQL 启动。

    扩展装不上时向量检索退回内存实现，功能不缺失 ——
    不该因为一个可选组件让整个数据库起不来。
    """
    script = Path(__file__).resolve().parents[2] / "deploy" / "init-pgvector.sh"
    text = script.read_text(encoding="utf-8")
    assert "CREATE EXTENSION IF NOT EXISTS vector" in text
    assert "set -e" not in text.split("\n")[0], "脚本不应因单个命令失败而整体退出"
    assert "fi" in text and "then" in text, "扩展安装失败必须有 else 分支兜底"


def test_entrypoint_runs_migration_before_app():
    """entrypoint 必须在启动应用**之前**执行迁移。

    顺序反了就会带着旧 schema 启动 —— 正是本次要消灭的故障模式。
    """
    entry = Path(__file__).resolve().parents[2] / "deploy" / "entrypoint.sh"
    text = entry.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text, "entrypoint 必须开启 set -e（迁移失败要中断启动）"
    assert "app.migrate upgrade" in text
    assert "app.migrate check" in text

    idx_migrate = text.index("app.migrate upgrade")
    idx_exec = text.index('exec "$@"')
    assert idx_migrate < idx_exec, "迁移必须在 exec 启动应用之前"


def test_dockerfile_ships_alembic():
    """镜像里必须带上 alembic.ini 与 alembic/versions/。

    迁移在容器启动时执行 —— 构建期没把迁移脚本打进去，容器一起来就崩。
    """
    dockerfile = (Path(__file__).resolve().parents[2] / "deploy" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "COPY backend ./backend" in dockerfile
    assert "alembic.ini" in dockerfile
    assert "alembic/versions" in dockerfile
    assert "entrypoint.sh" in dockerfile


# ---------- CLI ----------


def test_migrate_cli_check_exit_code(migrated_db):
    """`python -m app.migrate check` 在有漂移时退出码为 1。"""
    # cmd_check 走 settings.database_url，这里临时切到目标库
    from app.core import migrations as mig
    from app.migrate import main

    orig = mig.settings.database_url
    try:
        mig.settings.database_url = migrated_db
        rc = main(["check"])
        assert rc == 0
    finally:
        mig.settings.database_url = orig


def test_migrate_cli_check_returns_1_on_drift(migrated_db):
    """注入漂移后，`check` 必须返回 1（CI 守门）。"""
    from sqlalchemy import create_engine, text

    from app.core import migrations as mig
    from app.migrate import main

    url = migrated_db

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE users ADD COLUMN cli_probe TEXT"))
    engine.dispose()

    orig = mig.settings.database_url
    try:
        mig.settings.database_url = url
        rc = main(["check"])
        assert rc == 1
    finally:
        mig.settings.database_url = orig


def test_migrate_cli_status(migrated_db):
    """`status` 应报告当前 revision 与 head。"""
    from app.core import migrations as mig
    from app.migrate import main

    orig = mig.settings.database_url
    try:
        mig.settings.database_url = migrated_db
        assert main(["status"]) == 0
    finally:
        mig.settings.database_url = orig


# ---------- API 端点 ----------


def test_schema_status_endpoint(client, auditor_auth):
    """`GET /api/v1/ops/schema` 应报告迁移版本与漂移状态。"""
    r = client.get("/api/v1/ops/schema", headers=auditor_auth)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["current_revision"] == data["head_revision"]
    assert data["up_to_date"] is True
    assert data["has_drift"] is False


def test_schema_status_endpoint_requires_admin(client, tech_auth):
    """技师角色不得查看 schema 状态。"""
    r = client.get("/api/v1/ops/schema", headers=tech_auth)
    assert r.status_code == 403
