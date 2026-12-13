"""pytest 共享 fixture。

注意：**不要在模块顶层 import app.core.db**。
环境变量切换（数据库 / 存储根目录 / 知识库根目录）必须发生在
`app.core.db` 被导入**之前**，否则引擎会用错配置创建，导致测试之间串库。
因此这里在 conftest 模块层只设置环境变量，所有 app.* 的 import
一律延迟到 fixture 内部。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

# ---- 环境变量：必须在导入 app.core.* 之前生效 ----
#
# ## 为什么目录名里要带 worker id
#
# pytest-xdist 并行跑时，每个 worker 是**独立进程**，
# 但 `mkdtemp()` 只保证「随机且唯一」—— 它唯一，却**不是 worker 作用域**。
#
# 这两者的区别很重要：
# - 随机唯一 -> 两个 worker 的目录**不会撞**（这就够了，不撞就行）
# - worker 作用域 -> 从目录名就能**看出**它是哪个 worker 的
#
# 我们要的是后者：把 worker id 编进目录名，
# 一眼就能确认「并行时各 worker 各用各的」。
# `tests/test_parallel_isolation.py` 就是靠这个断言来守这条线的。
#
# 串行跑时没有 `PYTEST_XDIST_WORKER`，前缀退化成 `drscreen-test-`，
# 与之前完全一致。
_XDIST_WORKER = os.environ.get("PYTEST_XDIST_WORKER")
_TMP_ROOT = tempfile.mkdtemp(
    prefix=f"drscreen-test-{_XDIST_WORKER}-" if _XDIST_WORKER else "drscreen-test-"
)

# 默认用 SQLite（零依赖，跑得快）。
#
# 但**有些行为只有在 PostgreSQL 上才测得到** —— 比如行锁
# （SQLite 不支持 `SELECT ... FOR UPDATE`），以及真实的事务隔离语义。
# 用 `DR_TEST_DATABASE_URL` 可以切到 PostgreSQL：
#
#     DR_TEST_DATABASE_URL=postgresql+psycopg://user:pass@host:5432/db \
#         pytest tests/
#
# 注意这里用的是**独立的**环境变量名，而不是复用 DR_DATABASE_URL ——
# 否则任何人误设 DR_DATABASE_URL 就会让本地测试连到生产库。
if os.environ.get("DR_TEST_DATABASE_URL"):
    os.environ["DR_DATABASE_URL"] = os.environ["DR_TEST_DATABASE_URL"]
else:
    os.environ["DR_DATABASE_URL"] = f"sqlite:///{_TMP_ROOT}/test.db"

os.environ["DR_STORAGE_ROOT"] = _TMP_ROOT
os.environ["DR_KB_ROOT"] = str(Path(__file__).resolve().parents[2] / "knowledge")
os.environ["DR_SECRET_KEY"] = "test-secret-key-for-unit-tests-32bytes"
# 队列命名空间与线上隔离。
#
# 测试里提交的任务（很多是 order_id="o1" 这种假数据）不能进到
# 共享的 `dr:` 队列里 —— 否则跑着的应用实例的 worker 会把它们领走，
# 报「检查单不存在」，污染真实用例的结果。
#
# ## 为什么还要带上 worker id
#
# pytest-xdist 并行跑时，**每个 worker 是一个独立进程**，
# 而它们共享同一个 Redis 实例。如果命名空间是写死的 `dr:test`，
# 两个 worker 会往同一个队列里塞任务、又互相领走对方的任务 ——
# 表现为「测试偶发失败」，且失败原因看起来毫不相关
# （某个 worker 领到的 order_id 在它的库里根本不存在）。
#
# 加上 `PYTEST_XDIST_WORKER`（gw0 / gw1 …）之后，
# 每个 worker 有自己的队列，互不干扰。
# 串行跑时这个变量不存在，命名空间退化成 `dr:test`，
# 与之前完全一致。
os.environ["DR_QUEUE_NAMESPACE"] = f"dr:test:{_XDIST_WORKER}" if _XDIST_WORKER else "dr:test"
# bcrypt 工作因子：测试环境调到最低。
#
# ## 为什么
#
# 默认 12（生产值）时，一次哈希约 0.25 秒 —— 而全量测试要跑
# **57 次**（31 次 hash + 26 次 verify），光这一项就是十几秒；
# 在 CI 的 2 核 runner 上更慢，是后端 CI 耗时的大头之一。
#
# 调到 4 之后每次只要 1 毫秒 —— 省下的是**测试时间**，
# 而**被测代码的逻辑一个字都没变**：
# 密码哈希/校验的路径、bcrypt 的算法与格式全都照跑，
# 只是「算得慢一点」而不是「算得不一样」。
#
# ## 为什么安全
#
# 这是**测试环境专用**的配置（`DR_BCRYPT_ROUNDS` 只在这里设），
# 生产默认值仍是 12。测试里用的都是假密码（"admin123"、"u2fa123"），
# 不存在需要保护的凭据。
#
# ## 为什么不用 mock 掉哈希
#
# mock 掉 bcrypt 就等于**不再测试密码验证本身** ——
# 「错误的密码必须被拒绝」这条断言会退化成
# 「mock 返回 False 时接口返回 401」，那就什么都测不到了。
# 降成本因子是**真跑 bcrypt**，只是跑得便宜。
os.environ["DR_BCRYPT_ROUNDS"] = "4"
# 测试不打 Langfuse（避免连本机 3100 拖慢 / 污染自建数据）。
os.environ["DR_LANGFUSE_ENABLED"] = "false"

# 迁移时关掉 SQLite 的 fsync。
#
# ## 为什么
#
# SQLite 默认 `synchronous=FULL` —— **每次事务提交都要 fsync 到磁盘**。
# 而基线迁移里有 30 处 `batch_alter_table`（SQLite 上每处都是
# 「建临时表 -> 拷数据 -> 删旧表 -> 改名」的**整表重建**），
# 加上 20 张表的 CREATE —— 一次迁移要触发几十次 fsync。
#
# 实测：本地一次迁移 0.3 秒，CI 的 2 核 runner 上要 **20 秒** ——
# **70 倍差距**，而 CPU 只解释得了 4 倍。剩下的是 fsync。
#
# ## 为什么安全
#
# `synchronous=OFF` 不保证断电后的一致性 —— 迁移中途崩溃可能留下
# 半迁移的库。**生产绝对不能这么干**，所以：
#
# - 这个开关由 `DR_SQLITE_FAST_MIGRATION` 控制，**默认关**
# - 只有这里（测试环境）会打开
# - 测试用的库是用完就删的临时文件 —— 崩溃最多让这次测试失败，
#   不可能损坏任何生产数据
#
# 它**只影响迁移引擎**（`alembic/env.py`）；应用自己的连接
# （`app/core/db.py`）始终是 `synchronous=NORMAL`。
os.environ["DR_SQLITE_FAST_MIGRATION"] = "1"


@pytest.fixture(scope="session")
def client() -> Iterator:
    """共享的 TestClient（整个测试会话共用一个应用与数据库）。

    建表 + 种子数据只做一次，避免每个测试文件各建一份。
    schema 由 Alembic 建立（与生产路径一致），而不是 `create_all` ——
    否则测试永远覆盖不到迁移脚本的问题。
    """
    from fastapi.testclient import TestClient

    from app.main import app
    from app.seed import main as seed_main

    seed_main()
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="session")
def _migrated_db_template() -> Path:
    """建一次表，存成模板文件。

    ## 为什么要有这个模板

    `db_session` 原来每次都要跑一遍完整的 `alembic upgrade head`
    （建全部表），在 CI 的 2 核 runner 上要 **12~14 秒**。
    1100+ 个用例各建一次，光这一项就占了后端 CI 三分之二的时间。

    改成 session 作用域（建表只做一次）会带来**跨用例数据污染** ——
    而用事务回滚隔离行不通：有 58 处测试自己调 `db.commit()`，
    预开的外层事务会与它们冲突
    （`A transaction is already begun on this Session`）；
    改用「清表」也会撞 SQLite 的 `database is locked`
    （清表要开新连接，而 session 自己的连接还持有未提交事务）。

    所以走第三条路：**建表一次，存成模板；每个用例复制一份模板**。

    好处：
    - 每个用例仍是**独立的库文件** —— 完全隔离，与原来一样干净
    - 不再重复跑迁移 —— 建表成本摊到整个 session 一次
    - 不碰事务语义 —— 测试怎么 commit 都行

    ## 谁在用

    - `db_session`（本文件）—— 模型注册等写库测试
    - `tests/test_migrations.py` 的 `migrated_db` —— 迁移/漂移测试
    """
    from sqlalchemy import create_engine

    from app.core.migrations import upgrade

    tmpdir = Path(tempfile.mkdtemp(prefix="drscreen-template-"))
    template = tmpdir / "template.db"
    url = f"sqlite:///{template}"
    upgrade("head", url=url)
    # upgrade 之后连接可能还开着 —— 显式 dispose 掉，
    # 让模板文件能被正常复制。
    engine = create_engine(url, future=True)
    engine.dispose()
    return template


@pytest.fixture()
def db_session(_migrated_db_template: Path) -> Iterator:
    """独立的临时 SQLite 会话（用于模型注册等需要写库的测试）。

    使用**独立引擎**，不与共享的 client 数据库共享，避免用例互相污染。

    每个用例一份**独立的库文件**（从模板复制）——
    隔离性与原来的 function 作用域完全一致，
    但不用每次重跑 `alembic upgrade head`。
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    tmpdir = Path(tempfile.mkdtemp(prefix="drscreen-registry-"))
    dbfile = tmpdir / "registry.db"
    shutil.copyfile(_migrated_db_template, dbfile)
    engine = create_engine(f"sqlite:///{dbfile}", future=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.fixture()
def db(db_session) -> Iterator:
    """写库测试用的会话（用例之间数据隔离）。

    每个用例一份独立库文件，隔离由 `db_session` 保证；
    这里只做事务层面的收尾 —— 回滚未提交的改动。
    """
    yield db_session
    db_session.rollback()


def _login(client, username: str, password: str) -> dict:
    """登录并返回 Authorization 头。

    ## 为什么这里要处理二次验证

    种子数据里 ADMIN 账号是 `must_2fa=True` —— 这是**策略**，
    意味着管理员登录必须走二次验证。

    而 `/auth/login` 在需要 2FA 时**不会**返回访问令牌
    （否则跳过第二步就等于没开 2FA）。所以这里必须走完整流程：

        login -> 2fa/setup（拿密钥）-> 2fa/verify（用算出的码换令牌）

    这样测试用的就是**和真实前端完全一样的路径** ——
    如果这条路径坏了，测试会红，而不是被 fixture 里的后门绕过。

    ## 为什么有一个重试分支

    同一个 30 秒窗口内，**同一账号只能登录一次** ——
    第二次的码与第一次完全相同，被防重放逻辑拒绝。

    这是防重放的固有代价（见 `app.core.twofactor.verify_code`）。
    session 级的 `admin_auth` 与 `auditor_auth` 两个 fixture
    用的**是同一个 admin 账号**，所以会在同一窗口内登录两次。

    重试时必须**重新登录拿新挑战** —— 挑战令牌在验证失败时已被消费
    （一个挑战只允许一次尝试，这是防暴力破解的设计）。
    """
    from app.core.totp import time_counter, totp_at

    for _attempt in range(3):
        r = client.post("/api/v1/auth/login", json={"username": username, "password": password})
        assert r.status_code == 200, r.text
        body = r.json()
        if body.get("status") != "2fa_required":
            return {"Authorization": f"Bearer {body['access_token']}"}

        # ---- 二次验证分支 ----
        challenge = body["challenge_token"]
        setup = client.post("/api/v1/auth/2fa/setup", json={"challenge_token": challenge})
        assert setup.status_code == 200, setup.text
        secret = setup.json()["secret"]

        verify = client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge, "code": totp_at(secret, time_counter())},
        )
        if verify.status_code == 200:
            return {"Authorization": f"Bearer {verify.json()['access_token']}"}

        # 码被判定为重放 -> 等下一个时间步，**重新登录**拿新挑战
        if "已使用过" not in verify.text:
            assert False, f"2FA 验证失败: {verify.text}"
        target = time_counter() + 1
        while time_counter() < target:
            time.sleep(0.2)

    raise AssertionError("2FA 登录重试 3 次仍失败")


@pytest.fixture(scope="session")
def auth(client) -> dict:
    """眼科复核医师。"""
    return _login(client, "ophth", "ophth123")


@pytest.fixture(scope="session")
def auditor_auth(client) -> dict:
    """审计员账号 —— 审计相关端点只对 AUDITOR / ADMIN 开放。"""
    return _login(client, "admin", "admin123")


@pytest.fixture(scope="session")
def tech_auth(client) -> dict:
    """技师账号 —— 权限最低，用于验证越权被拒。"""
    return _login(client, "tech", "tech123")


@pytest.fixture(scope="session")
def admin_auth(client) -> dict:
    """管理员账号 —— 模型注册 / 标定等治理端点用。"""
    return _login(client, "admin", "admin123")


@pytest.fixture(scope="session")
def keeper_auth(client) -> dict:
    """知识管理员 —— 知识库录入与发布角色。"""
    return _login(client, "keeper", "keeper123")


@pytest.fixture(scope="session")
def ophth2_auth(client) -> dict:
    """第二位眼科医师 —— 双人复核的第二位审批人。"""
    return _login(client, "ophth2", "ophth123")
