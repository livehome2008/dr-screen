"""权重清单（manifest）驱动的模型登记与加载。

对应 PRD §11.2 与 FR-10-04 的"模型版本可完整复现"。

设计要点：
1. **权重不是靠猜文件名加载的**，而是由 `models/manifest.json` 显式登记：
   任务、相对路径、sha256、框架、类别映射、版本号。没有登记 = 不存在。
2. **完整性校验**：sha256 不匹配时拒绝加载该权重（回退到启发式），
   避免"权重被替换/截断但仍按旧版本号上报"这类审计事故。
3. **清单缺失 = 全部回退**，不报错。清单存在但格式错误 = 显式失败，
   因为那是配置事故而不是"环境不具备条件"，两者不能混为一谈。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

#: 支持的任务类型（与 ModelRegistry.task 对齐）
TASKS: tuple[str, ...] = ("detect", "grade", "segment", "iqa")

#: 框架 -> 加载器类型
FRAMEWORKS: tuple[str, ...] = ("ultralytics", "onnx", "torchscript", "pytorch")


class ManifestError(RuntimeError):
    """清单存在但格式非法 —— 属于配置事故，必须显式暴露。"""


@dataclass
class WeightEntry:
    """一条已登记的权重。"""

    task: str
    name: str
    version: str
    path: Path
    framework: str
    sha256: str | None = None
    #: 检测任务的类别映射：模型类别 id -> PRD 病灶类型（MA/HE/EX/SE/IRMA/NV）
    class_map: dict[int, str] = field(default_factory=dict)
    #: 模型原生类别名（用于报告展示）
    class_names: dict[int, str] = field(default_factory=dict)
    #: 额外元数据（输入尺寸、标签集版本等）
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def exists(self) -> bool:
        return self.path.is_file()

    @property
    def verified(self) -> bool:
        """sha256 校验是否通过（未登记 sha256 时视为通过）。

        文件不存在时返回 False —— 不能在文件缺失时去读它算哈希。
        """
        if not self.sha256 or not settings.verify_weight_checksum:
            return True
        if not self.exists:
            return False
        try:
            return file_sha256(self.path) == self.sha256.lower()
        except OSError:
            return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "name": self.name,
            "version": self.version,
            "path": str(self.path),
            "framework": self.framework,
            "sha256": self.sha256,
            "exists": self.exists,
            "verified": self.verified,
            "class_map": {str(k): v for k, v in self.class_map.items()},
            "meta": self.meta,
        }


def file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """流式计算文件 sha256（大权重文件不能一次性读入内存）。"""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def _parse_class_map(raw: Any) -> dict[int, str]:
    """解析类别映射。

    支持两种写法：
      {"0": "MA", "1": "HE"}       —— 显式 id 映射
      {"MA": 0, "HE": 1}            —— 反向（类别名 -> id）
    """
    out: dict[int, str] = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        try:
            key_int = int(key)
        except (TypeError, ValueError):
            # 反向写法：类别名 -> id
            try:
                out[int(value)] = str(key).upper()
            except (TypeError, ValueError):
                continue
            continue
        out[key_int] = str(value).upper()
    return out


@dataclass
class WeightManifest:
    """权重清单。"""

    entries: list[WeightEntry] = field(default_factory=list)
    manifest_path: Path | None = None

    def for_task(self, task: str) -> WeightEntry | None:
        """取某任务登记的权重。

        同一任务允许登记多个版本，取**最后登记**的一条作为当前生效版本
        （清单顺序即优先级，越靠后越新）。
        """
        matched = [e for e in self.entries if e.task == task]
        return matched[-1] if matched else None

    def all_for_task(self, task: str) -> list[WeightEntry]:
        return [e for e in self.entries if e.task == task]

    @property
    def loaded(self) -> bool:
        return self.manifest_path is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_path": str(self.manifest_path) if self.manifest_path else None,
            "entries": [e.to_dict() for e in self.entries],
        }


def load_manifest(path: Path | None = None) -> WeightManifest:
    """加载权重清单。

    - 清单文件不存在 -> 返回空清单（所有任务走回退）
    - 清单文件存在但非法 -> 抛 ManifestError
    """
    mpath = path or settings.weights_manifest
    if not mpath.is_file():
        logger.info("weights_manifest_absent", path=str(mpath))
        return WeightManifest(entries=[], manifest_path=None)

    try:
        raw = json.loads(mpath.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ManifestError(f"权重清单不是合法 JSON: {mpath} ({exc})") from exc

    if not isinstance(raw, dict):
        raise ManifestError(f"权重清单根节点必须是对象: {mpath}")

    raw_entries = raw.get("weights")
    if raw_entries is None:
        raise ManifestError(f"权重清单缺少 'weights' 字段: {mpath}")
    if not isinstance(raw_entries, list):
        raise ManifestError(f"权重清单 'weights' 必须是数组: {mpath}")

    model_dir = mpath.parent
    entries: list[WeightEntry] = []
    for idx, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            raise ManifestError(f"权重清单第 {idx} 项不是对象: {mpath}")

        task = str(item.get("task", "")).strip()
        if task not in TASKS:
            raise ManifestError(
                f"权重清单第 {idx} 项 task={task!r} 非法，应为 {TASKS} 之一: {mpath}"
            )

        rel = str(item.get("path", "")).strip()
        if not rel:
            raise ManifestError(f"权重清单第 {idx} 项缺少 path: {mpath}")

        framework = str(item.get("framework", "onnx")).strip()
        if framework not in FRAMEWORKS:
            raise ManifestError(
                f"权重清单第 {idx} 项 framework={framework!r} 非法，应为 {FRAMEWORKS} 之一: {mpath}"
            )

        wpath = Path(rel)
        if not wpath.is_absolute():
            wpath = model_dir / wpath

        entry = WeightEntry(
            task=task,
            name=str(item.get("name") or task),
            version=str(item.get("version") or "unversioned"),
            path=wpath,
            framework=framework,
            sha256=(str(item["sha256"]).lower() if item.get("sha256") else None),
            class_map=_parse_class_map(item.get("class_map")),
            class_names={
                int(k): str(v)
                for k, v in (item.get("class_names") or {}).items()
                if str(k).lstrip("-").isdigit()
            },
            meta=item.get("meta") or {},
        )
        entries.append(entry)

    logger.info("weights_manifest_loaded", path=str(mpath), count=len(entries))
    return WeightManifest(entries=entries, manifest_path=mpath)


def resolve(task: str, manifest: WeightManifest | None = None) -> WeightEntry | None:
    """解析出**可用**的权重：文件存在且 sha256 校验通过。

    校验失败时返回 None 并记录告警 —— 调用方据此回退到启发式实现，
    同时 `engines()` 如实上报实际生效的引擎，不允许"文件名对了就用"。
    """
    mf = manifest if manifest is not None else load_manifest()
    entry = mf.for_task(task)
    if entry is None:
        return None
    if not entry.exists:
        logger.info("weight_file_missing", task=task, path=str(entry.path))
        return None
    if not entry.verified:
        logger.warning(
            "weight_checksum_mismatch",
            task=task,
            path=str(entry.path),
            expected=entry.sha256,
            actual=file_sha256(entry.path),
        )
        return None
    return entry


def resolve_all(manifest: WeightManifest | None = None) -> dict[str, WeightEntry]:
    """解析所有任务下可用的权重。"""
    mf = manifest if manifest is not None else load_manifest()
    out: dict[str, WeightEntry] = {}
    for task in TASKS:
        entry = resolve(task, mf)
        if entry is not None:
            out[task] = entry
    return out


def manifest_health(manifest: WeightManifest | None = None) -> dict[str, Any]:
    """权重清单健康度快照（供 /health 与运维端点使用）。"""
    mf = manifest if manifest is not None else load_manifest()
    entries = []
    for e in mf.entries:
        d = e.to_dict()
        d["usable"] = bool(e.exists and e.verified)
        if not e.exists:
            d["problem"] = "file_missing"
        elif not e.verified:
            d["problem"] = "sha256_mismatch"
        else:
            d["problem"] = None
        entries.append(d)
    return {
        "manifest_present": mf.loaded,
        "manifest_path": str(mf.manifest_path) if mf.manifest_path else None,
        "entries": entries,
        "usable_tasks": sorted({e["task"] for e in entries if e["usable"]}),
    }
