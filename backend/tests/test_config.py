"""配置解析测试。

重点是**相对路径的解析** —— 这是容器环境下踩到的坑：

`.env` 里写 `DR_KB_ROOT=./knowledge`，但容器的 WORKDIR 是
`/app/backend`（不是仓库根 `/app`），于是 `./knowledge` 解析成
`/app/backend/knowledge` —— 不存在。

后果特别隐蔽：应用**照样启动成功**，只是知识库索引是空的
（日志里一行 `knowledge_empty`），检索返回空结果，
而**所有健康检查都是绿的**。
"""

from __future__ import annotations

from pathlib import Path

from app.core.config import PROJECT_ROOT, Settings


def test_relative_kb_root_resolves_against_project_root():
    """相对路径必须相对**仓库根**解析，不受 WORKDIR 影响。"""
    s = Settings(kb_root="./knowledge")
    assert s.kb_root.is_absolute()
    assert s.kb_root == (PROJECT_ROOT / "knowledge").resolve()


def test_relative_storage_root_resolves_against_project_root():
    s = Settings(storage_root="./data")
    assert s.storage_root.is_absolute()
    assert s.storage_root == (PROJECT_ROOT / "data").resolve()


def test_relative_model_dir_resolves_against_project_root():
    s = Settings(model_dir="./models")
    assert s.model_dir.is_absolute()
    assert s.model_dir == (PROJECT_ROOT / "models").resolve()


def test_absolute_paths_are_preserved():
    """绝对路径原样保留 —— 挂载卷等场景需要。"""
    s = Settings(kb_root="/data/knowledge")
    assert s.kb_root == Path("/data/knowledge")


def test_default_paths_are_absolute():
    """默认值必须是绝对路径。"""
    s = Settings()
    for name in ("kb_root", "storage_root", "model_dir", "dataset_root"):
        assert getattr(s, name).is_absolute(), f"{name} 不是绝对路径"


def test_kb_root_points_at_real_corpus():
    """默认配置下必须能真的找到语料文件 —— 否则索引是空的。"""
    s = Settings()
    corpus = s.kb_root / "entries.jsonl"
    assert corpus.is_file(), f"语料文件不存在: {corpus}"


def test_path_resolution_is_workdir_independent(tmp_path, monkeypatch):
    """换个 WORKDIR 也必须解析到同一个地方。

    这正是容器里的场景 —— 进程的 cwd 和仓库根不是一回事。
    """
    monkeypatch.chdir(tmp_path)
    s = Settings(kb_root="./knowledge")
    assert s.kb_root == (PROJECT_ROOT / "knowledge").resolve()
