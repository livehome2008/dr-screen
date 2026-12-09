"""对象存储抽象测试（本地盘 + URI 约定）。

S3 真机联调需要 MinIO / boto3，这里测的是：
- 本地后端的 put/get/materialize
- 历史绝对路径兼容
- 目录穿越防护
- 配置切换（reset_store）
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.storage import (
    LOCAL_SCHEME,
    LocalObjectStore,
    StorageError,
    get_store,
    materialize,
    put_bytes,
    reset_store,
    resolve_store_for,
    storage_backend_name,
)


@pytest.fixture(autouse=True)
def _reset_store_singleton():
    reset_store()
    yield
    reset_store()


class TestLocalObjectStore:
    def test_put_get_roundtrip(self, tmp_path: Path):
        store = LocalObjectStore(tmp_path)
        uri = store.put("images/o1/a.jpg", b"hello-img", content_type="image/jpeg")
        assert uri.startswith(LOCAL_SCHEME)
        assert store.get(uri) == b"hello-img"
        assert store.exists(uri)

    def test_materialize_yields_existing_path(self, tmp_path: Path):
        store = LocalObjectStore(tmp_path)
        uri = store.put("images/o1/b.jpg", b"xyz")
        with store.materialize(uri, suffix=".jpg") as path:
            assert path.is_file()
            assert path.read_bytes() == b"xyz"

    def test_path_traversal_blocked(self, tmp_path: Path):
        store = LocalObjectStore(tmp_path)
        with pytest.raises(StorageError):
            store.put("../outside.jpg", b"x")

    def test_delete(self, tmp_path: Path):
        store = LocalObjectStore(tmp_path)
        uri = store.put("images/o1/c.jpg", b"c")
        store.delete(uri)
        assert not store.exists(uri)


class TestUriCompatibility:
    def test_absolute_path_still_readable(self, tmp_path: Path):
        """历史 storage_uri 是绝对路径 —— 必须还能读。"""
        f = tmp_path / "legacy.jpg"
        f.write_bytes(b"legacy")
        store = resolve_store_for(str(f))
        assert store.get(str(f)) == b"legacy"
        with materialize(str(f)) as path:
            assert path.read_bytes() == b"legacy"

    def test_default_store_is_local_in_tests(self):
        assert storage_backend_name() == "local"
        uri = put_bytes("images/probe/x.jpg", b"probe")
        assert uri.startswith(LOCAL_SCHEME)
        assert get_store().get(uri) == b"probe"


class TestHealthReportsStorage:
    def test_health_includes_storage_backend(self, client):
        r = client.get("/api/v1/health")
        assert r.status_code == 200
        assert r.json()["storage"] == "local"
