"""测试基础设施自身的自检（meta-test）。

**为什么需要这个文件**

`tests/conftest.py` 里的 `db_session` fixture 用「建表一次 + 每个用例复制
一份模板库文件」来替代原来的「每个用例重跑 `alembic upgrade head`」——
CI 上从 16 分 20 秒降到 3 分 45 秒。

但这种优化有个危险：**隔离性被削弱了，测试却依然全绿**。

隔离失效的表现极其隐蔽 —— 用例之间互相看到对方的数据，
结果依赖于执行顺序。这类 bug 往往在「改了某个 fixture」之后
以「某个测试突然失败」的形式出现，而且很难查。

所以这里把「隔离性」本身变成一条**会失败的测试**：
两个用例往同一个库里写数据，第二个用例必须看不到第一个写的东西。

## 为什么不用事务回滚做隔离

有 58 处测试自己调 `db.commit()` —— 预开的外层事务会与它们冲突
（`A transaction is already begun on this Session`）。
所以 conftest 走的是「每个用例独立库文件」这条路。

## 负向对照

把 `db_session` 的作用域改成 `session`（所有用例共享一个库），
本文件里的 `test_b_must_not_see_a` 会失败并明确报「隔离失效」。
这是验证本测试本身有效的依据 —— 没有负向对照的测试，
可能只是在测一个恒为真的断言。
"""

from __future__ import annotations

from app.models.entities import KnowledgeEntry


class TestDbSessionIsolation:
    """`db_session` 的用例间隔离。"""

    def test_a_writes(self, db_session) -> None:
        """第一个用例写入一行数据。"""
        db_session.add(
            KnowledgeEntry(
                id="ISOLATION-PROBE-1",
                domain="K1",
                title="隔离探针",
                content="用于验证用例间隔离",
                source_doc="meta-test",
                version="v1",
                status="draft",
            )
        )
        db_session.commit()
        assert db_session.get(KnowledgeEntry, "ISOLATION-PROBE-1") is not None

    def test_b_must_not_see_a(self, db_session) -> None:
        """第二个用例**必须看不到**第一个用例写的数据。

        顺序有意义：pytest 默认按文件内定义顺序执行，
        `test_a_writes` 先跑并留下数据，`test_b_must_not_see_a` 后跑。
        """
        found = db_session.get(KnowledgeEntry, "ISOLATION-PROBE-1")
        assert found is None, (
            "隔离失效：后一个用例看到了前一个用例写入的数据。"
            "db_session 的隔离机制被破坏了 —— "
            "测试可能只是碰巧全绿，而不是真的正确。"
        )
