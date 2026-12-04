"""并行执行（pytest-xdist）的自检（meta-test）。

**为什么需要这个文件**

CI runner 只有 2 vCPU，测试套件靠 `-n 2` 并行跑才压得住时间
（本地串行 49 秒 -> 并行 28 秒）。

但并行有个**危险的失败模式**：一旦某处资源是**全局共享**的，
两个 worker 就会互相干扰。这类 bug 的特征极其恶劣：

- 表现是**偶发失败**（同一份代码，CI 这次红下次绿）
- 失败原因看起来与被测代码**毫不相关**
- 串行跑永远是绿的 —— 于是「本地没问题」成了错误的安全感

本文件把「并行安全性」本身变成**会失败的测试**：
一旦有人引入共享资源，这里立刻红。

## 具体的共享资源清单

| 资源 | 危险所在 | 现在的做法 |
|---|---|---|
| 存储目录 | 两个 worker 写同一个目录，文件互相覆盖 | conftest 按 worker id 分目录 |
| 队列命名空间 | 两个 worker 往同一个 Redis 队列塞任务，又互相领走 | 命名空间带 worker id |
| DICOM 端口 | 两个 worker 抢同一个固定端口 -> `Address already in use` | 用 `port=0` 让 OS 分配 |
| 数据库 | 两个 worker 用同一个库文件 | 每个 worker 独立的临时目录 |

## 负向对照

把 `DR_QUEUE_NAMESPACE` 改回写死的 `dr:test`（去掉 worker id），
`test_queue_namespace_is_worker_scoped` 会失败 ——
这说明本测试真的能抓住问题，而不是一个恒为真的断言。
"""

from __future__ import annotations

import os
from pathlib import Path


class TestWorkerScopedResources:
    """每个并行 worker 必须拿到自己的资源。"""

    def test_storage_root_is_worker_scoped(self) -> None:
        """**存储目录必须每个 worker 一份。"""

        storage = os.environ["DR_STORAGE_ROOT"]
        worker = os.environ.get("PYTEST_XDIST_WORKER")

        if worker is None:
            # 串行跑：只有一个进程，一份目录，本来就对。
            assert storage
            return

        # 并行跑：目录名里必须带 worker id，
        # 否则两个 worker 会往同一个目录里写文件。
        assert worker in storage, (
            f"存储目录没有按 worker 隔离：worker={worker} storage={storage}。"
            "两个 worker 写同一个目录会互相覆盖文件。"
        )

    def test_database_url_is_worker_scoped(self) -> None:
        """**数据库文件必须每个 worker 一份。**"""
        url = os.environ["DR_DATABASE_URL"]
        worker = os.environ.get("PYTEST_XDIST_WORKER")

        if worker is None:
            assert url
            return

        assert worker in url, (
            f"数据库没有按 worker 隔离：worker={worker} url={url}。"
            "两个 worker 用同一个库文件必然互相污染。"
        )

    def test_queue_namespace_is_worker_scoped(self) -> None:
        """**队列命名空间必须每个 worker 一份。**

        这是最容易漏掉的一个 —— 队列命名空间在配置里，
        不像路径那样一眼能看出是不是共享的。
        """
        namespace = os.environ["DR_QUEUE_NAMESPACE"]
        worker = os.environ.get("PYTEST_XDIST_WORKER")

        if worker is None:
            assert namespace == "dr:test"
            return

        assert worker in namespace, (
            f"队列命名空间没有按 worker 隔离：worker={worker} namespace={namespace}。"
            "两个 worker 共享一个 Redis 队列，会互相领走对方的任务 —— "
            "表现为偶发失败，且失败原因看起来毫不相关。"
        )

    def test_storage_root_is_not_the_project_data_dir(self) -> None:
        """存储目录**绝不能**是仓库里的 `data/`。

        否则测试会往工作区里写文件 —— 弄脏 git 状态，
        而且和真实数据混在一起。
        """
        storage = Path(os.environ["DR_STORAGE_ROOT"]).resolve()
        project_data = Path(__file__).resolve().parents[2] / "data"
        assert storage != project_data.resolve(), (
            f"存储目录指向了仓库内的 data/ 目录：{storage}。测试会把文件写进工作区。"
        )


class TestNoFixedPorts:
    """DICOM 测试**不能**用固定端口。

    固定端口在并行时必然撞车：`OSError: Address already in use`。
    """

    #: 历史上用过的固定端口（都应当消失）
    LEGACY_PORTS = (11112, 11113, 11114, 11115, 11116, 11117)

    def test_dicom_tests_do_not_hardcode_ports(self) -> None:
        """扫一遍测试源码，确认没有写死的 DICOM 端口。"""
        here = Path(__file__).resolve().parent
        offenders: list[str] = []

        for py in here.glob("test_*.py"):
            text = py.read_text(encoding="utf-8")
            for port in self.LEGACY_PORTS:
                if f"port={port}" in text:
                    offenders.append(f"{py.name}: port={port}")

        assert not offenders, (
            "DICOM 测试里仍有写死的端口：" + ", ".join(offenders) + "。"
            "并行跑时两个 worker 会抢同一个端口。"
            "改成 port=0 让操作系统分配，并用 scp.bound_port 拿真实端口。"
        )
