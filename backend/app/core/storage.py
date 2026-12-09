"""对象存储抽象（本地盘 / S3 兼容，含 MinIO）。

## 为什么要抽象

影像上传、DICOM 落盘、worker 推理读图，以前都直接写本地路径。
`config.py` 里早就有 `s3_*`，compose 里也有 MinIO，但**没有任何运行时调用** ——
等于对象存储永远接不上。

抽象之后：
- 没配 S3 → 行为与以前完全一样（写 `DR_STORAGE_ROOT`）
- 配了 S3 → api / worker 通过同一套 URI 读写，**不再依赖共享卷**

## URI 约定

| 形态 | 含义 |
|---|---|
| `local://images/xxx.jpg` | 本地相对 `storage_root` 的对象 |
| `s3://bucket/key` | S3/MinIO 对象 |
| 绝对路径（历史数据） | 兼容旧库里的 `storage_uri` |

## 推理路径的特殊要求

`pipeline.run` / OpenCV / Pillow 要**本地文件路径**。
`materialize(uri)` 对本地直接返回路径；对 S3 下载到临时文件，
调用方用完后由上下文管理器清理。
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlparse

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

LOCAL_SCHEME = "local://"
S3_SCHEME = "s3://"


class StorageError(RuntimeError):
    """对象存储读写失败。"""


def _normalize_key(key: str) -> str:
    return key.lstrip("/").replace("\\", "/")


class ObjectStore:
    """对象存储接口。"""

    backend: str

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        raise NotImplementedError

    def get(self, uri: str) -> bytes:
        raise NotImplementedError

    def exists(self, uri: str) -> bool:
        raise NotImplementedError

    def delete(self, uri: str) -> None:
        raise NotImplementedError

    @contextlib.contextmanager
    def materialize(self, uri: str, *, suffix: str = "") -> Iterator[Path]:
        """拿到一个可被 OpenCV/Pillow 打开的本地路径。"""
        raise NotImplementedError


class LocalObjectStore(ObjectStore):
    """本地目录实现（默认）。"""

    backend = "local"

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path_for_key(self, key: str) -> Path:
        key = _normalize_key(key)
        path = (self.root / key).resolve()
        # 防止 `../` 跳出 storage_root
        if not str(path).startswith(str(self.root.resolve())):
            raise StorageError(f"非法对象键: {key}")
        return path

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        path = self._path_for_key(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return f"{LOCAL_SCHEME}{_normalize_key(key)}"

    def get(self, uri: str) -> bytes:
        return self._resolve(uri).read_bytes()

    def exists(self, uri: str) -> bool:
        try:
            return self._resolve(uri).is_file()
        except StorageError:
            return False

    def delete(self, uri: str) -> None:
        path = self._resolve(uri)
        with contextlib.suppress(FileNotFoundError):
            path.unlink()

    @contextlib.contextmanager
    def materialize(self, uri: str, *, suffix: str = "") -> Iterator[Path]:
        yield self._resolve(uri)

    def _resolve(self, uri: str) -> Path:
        if uri.startswith(LOCAL_SCHEME):
            return self._path_for_key(uri[len(LOCAL_SCHEME) :])
        # 历史绝对路径（orders 上传曾写 str(dest)）
        p = Path(uri)
        if p.is_absolute():
            return p
        return self._path_for_key(uri)


class S3ObjectStore(ObjectStore):
    """S3 兼容实现（AWS S3 / MinIO / 其他）。

    boto3 是**可选依赖**：配了 S3 但没装 boto3 时明确报错，
    而不是静默退回本地 —— 否则运维以为已经上了对象存储，
    实际还在写本地盘，多副本部署时 worker 读不到图。
    """

    backend = "s3"

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
    ) -> None:
        try:
            import boto3
            from botocore.client import Config
        except ImportError as exc:  # pragma: no cover - 环境缺包
            raise StorageError(
                "已配置 DR_S3_ENDPOINT，但未安装 boto3。"
                "请执行: pip install 'dr-screen-backend[storage]'"
            ) from exc

        self.bucket = bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(signature_version="s3v4"),
        )
        self._ensure_bucket()

    def _ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except Exception:
            try:
                self._client.create_bucket(Bucket=self.bucket)
                logger.info("s3_bucket_created", bucket=self.bucket)
            except Exception as exc:
                # 并发创建或已存在 —— 下次 put 时再暴露真正的错误
                logger.warning("s3_bucket_ensure_failed", bucket=self.bucket, error=str(exc))

    def put(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        key = _normalize_key(key)
        extra: dict = {}
        if content_type:
            extra["ContentType"] = content_type
        try:
            self._client.put_object(Bucket=self.bucket, Key=key, Body=data, **extra)
        except Exception as exc:
            raise StorageError(f"S3 put 失败: {exc}") from exc
        return f"{S3_SCHEME}{self.bucket}/{key}"

    def get(self, uri: str) -> bytes:
        bucket, key = self._parse(uri)
        try:
            obj = self._client.get_object(Bucket=bucket, Key=key)
            return obj["Body"].read()
        except Exception as exc:
            raise StorageError(f"S3 get 失败: {exc}") from exc

    def exists(self, uri: str) -> bool:
        bucket, key = self._parse(uri)
        try:
            self._client.head_object(Bucket=bucket, Key=key)
            return True
        except Exception:
            return False

    def delete(self, uri: str) -> None:
        bucket, key = self._parse(uri)
        with contextlib.suppress(Exception):
            self._client.delete_object(Bucket=bucket, Key=key)

    @contextlib.contextmanager
    def materialize(self, uri: str, *, suffix: str = "") -> Iterator[Path]:
        data = self.get(uri)
        fd, name = tempfile.mkstemp(suffix=suffix or Path(uri).suffix or ".bin")
        path = Path(name)
        try:
            os.write(fd, data)
            os.close(fd)
            yield path
        finally:
            with contextlib.suppress(Exception):
                path.unlink()

    def _parse(self, uri: str) -> tuple[str, str]:
        if uri.startswith(S3_SCHEME):
            rest = uri[len(S3_SCHEME) :]
            bucket, _, key = rest.partition("/")
            if not bucket or not key:
                raise StorageError(f"非法 S3 URI: {uri}")
            return bucket, key
        # 允许传入裸 key（用默认 bucket）
        return self.bucket, _normalize_key(uri)


_store: ObjectStore | None = None


def reset_store() -> None:
    """测试用：清掉单例，下次按当前配置重建。"""
    global _store
    _store = None


def get_store() -> ObjectStore:
    """按配置返回对象存储单例。"""
    global _store
    if _store is not None:
        return _store

    endpoint = (settings.s3_endpoint or "").strip()
    access = (settings.s3_access_key or "").strip()
    secret = (settings.s3_secret_key or "").strip()
    if endpoint and access and secret:
        _store = S3ObjectStore(
            endpoint=endpoint,
            bucket=settings.s3_bucket,
            access_key=access,
            secret_key=secret,
        )
        logger.info(
            "object_store_ready",
            backend="s3",
            endpoint=endpoint,
            bucket=settings.s3_bucket,
        )
    else:
        _store = LocalObjectStore(settings.storage_root)
        logger.info("object_store_ready", backend="local", root=str(settings.storage_root))
    return _store


def put_bytes(key: str, data: bytes, *, content_type: str | None = None) -> str:
    return get_store().put(key, data, content_type=content_type)


def get_bytes(uri: str) -> bytes:
    return resolve_store_for(uri).get(uri)


def exists(uri: str) -> bool:
    return resolve_store_for(uri).exists(uri)


@contextlib.contextmanager
def materialize(uri: str, *, suffix: str = "") -> Iterator[Path]:
    with resolve_store_for(uri).materialize(uri, suffix=suffix) as path:
        yield path


def resolve_store_for(uri: str) -> ObjectStore:
    """按 URI 形态选存储后端。

    历史绝对路径与 `local://` 永远走本地；
    `s3://` 走 S3；其余按当前默认后端。
    """
    if uri.startswith(S3_SCHEME):
        store = get_store()
        if not isinstance(store, S3ObjectStore):
            # 库里已是 s3 URI，但当前没配 S3 —— 这是配置错误
            raise StorageError(
                f"对象 URI 是 S3（{uri[:32]}…），但当前未配置 DR_S3_ENDPOINT"
            )
        return store
    if uri.startswith(LOCAL_SCHEME) or Path(uri).is_absolute():
        return LocalObjectStore(settings.storage_root)
    return get_store()


def image_key(order_id: str, filename: str) -> str:
    return f"{settings.image_dir}/{order_id}/{filename}"


def dicom_key(patient: str, study: str, sop: str) -> str:
    return f"dicom/{patient}/{study}/{sop}.dcm"


def storage_backend_name() -> str:
    return get_store().backend


def is_s3_uri(uri: str) -> bool:
    return uri.startswith(S3_SCHEME)


def parse_s3_uri(uri: str) -> tuple[str, str]:
    parsed = urlparse(uri)
    if parsed.scheme != "s3":
        raise StorageError(f"不是 S3 URI: {uri}")
    return parsed.netloc, parsed.path.lstrip("/")
