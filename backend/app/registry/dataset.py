"""注册数据集的清单解析与校验。

对应 PRD FR-10-04「模型版本可完整复现」与「注册数据集」。

一个注册数据集由 `datasets/manifest.json` 声明，数据集实体是**标注文件**（JSONL），
每行一条样本：

    {"image": "train/0001.jpg", "eye": "R", "dr_grade": 2, "dme_level": "none",
     "lesions": [{"type": "HE", "x": 100, "y": 200, "w": 8, "h": 6}],
     "patient_id": "p0001"}

本模块负责：
1. 解析清单与标注文件；
2. **校验**（这是本模块的价值所在）：
   - 标签取值范围（dr_grade ∈ 0..4，eye ∈ R/L/U）
   - 划分泄漏：同一 patient_id 出现在多个划分 —— 训练/验证/测试必须按**患者**隔离
   - 图像文件是否真实存在
   - 图像是否重复（sha256 去重，跨划分重复同样算泄漏）
3. 数据集摘要统计（分级分布、referable 率、眼别分布），用于建立评测基线。

**只做校验与统计，不做数据增强、不做训练**。训练是另一条链路。
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger
from app.registry.weights import file_sha256

logger = get_logger(__name__)

#: 合法划分名
SPLITS: tuple[str, ...] = ("train", "val", "test")

#: 合法 DR 分级（0..4）
VALID_GRADES: tuple[int, ...] = (0, 1, 2, 3, 4)

#: 合法眼别
VALID_EYES: tuple[str, ...] = ("R", "L", "U")

#: 需要转诊的分级阈值（≥ 中度 NPDR）
REFERABLE_GRADE = 2


class DatasetError(RuntimeError):
    """数据集清单/标注存在结构性问题（配置事故，必须显式暴露）。"""


@dataclass
class Sample:
    """一条标注样本。"""

    image: str
    eye: str = "U"
    dr_grade: int | None = None
    dme_level: str | None = None
    lesions: list[dict[str, Any]] = field(default_factory=list)
    patient_id: str | None = None
    split: str = ""
    dataset: str = ""
    sha256: str | None = None

    @property
    def referable(self) -> bool:
        return self.dr_grade is not None and self.dr_grade >= REFERABLE_GRADE


@dataclass
class Dataset:
    """一个注册数据集。"""

    name: str
    version: str
    root: Path
    splits: dict[str, list[Sample]] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def size(self) -> int:
        return sum(len(v) for v in self.splits.values())

    def samples(self, *splits: str) -> list[Sample]:
        if not splits:
            return [s for v in self.splits.values() for s in v]
        return [s for sp in splits for s in self.splits.get(sp, [])]

    def summary(self) -> dict[str, Any]:
        """数据集摘要（分级分布 / referable 率 / 眼别分布）。"""
        all_samples = self.samples()
        grade_hist = Counter(s.dr_grade for s in all_samples if s.dr_grade is not None)
        eye_hist = Counter(s.eye for s in all_samples)
        referable = sum(1 for s in all_samples if s.referable)
        graded = sum(1 for s in all_samples if s.dr_grade is not None)
        return {
            "name": self.name,
            "version": self.version,
            "size": self.size,
            "graded_samples": graded,
            "splits": {k: len(v) for k, v in self.splits.items()},
            "grade_histogram": {str(k): v for k, v in sorted(grade_hist.items())},
            "referable_count": referable,
            "referable_rate": round(referable / graded, 4) if graded else 0.0,
            "eye_histogram": dict(eye_hist),
            "with_lesion_annotations": sum(1 for s in all_samples if s.lesions),
            "meta": self.meta,
        }


@dataclass
class ValidationIssue:
    """一条校验问题。"""

    code: str
    severity: str  # error | warning
    message: str
    sample: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "sample": self.sample,
        }


@dataclass
class ValidationResult:
    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def errors(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def ok(self) -> bool:
        """没有 error 才算通过。warning 不阻断。"""
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "issues": [i.to_dict() for i in self.issues],
        }


def _load_labels(path: Path, *, dataset: str, split: str) -> list[Sample]:
    """读取 JSONL 标注文件。"""
    samples: list[Sample] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DatasetError(f"标注文件第 {lineno} 行不是合法 JSON: {path} ({exc})") from exc
            if not isinstance(item, dict):
                raise DatasetError(f"标注文件第 {lineno} 行不是对象: {path}")
            image = str(item.get("image", "")).strip()
            if not image:
                raise DatasetError(f"标注文件第 {lineno} 行缺少 image 字段: {path}")
            grade = item.get("dr_grade")
            samples.append(
                Sample(
                    image=image,
                    eye=str(item.get("eye", "U")).upper(),
                    dr_grade=int(grade) if grade is not None else None,
                    dme_level=item.get("dme_level"),
                    lesions=list(item.get("lesions") or []),
                    patient_id=(
                        str(item["patient_id"]) if item.get("patient_id") is not None else None
                    ),
                    split=split,
                    dataset=dataset,
                    sha256=str(item["sha256"]).lower() if item.get("sha256") else None,
                )
            )
    return samples


def load_dataset(name: str, spec: dict[str, Any], *, root: Path) -> Dataset:
    """按清单条目加载一个数据集。"""
    version = str(spec.get("version", "unversioned"))
    ds_root = Path(str(spec.get("root", ".")))
    if not ds_root.is_absolute():
        ds_root = root / ds_root

    raw_splits = spec.get("splits")
    if not isinstance(raw_splits, dict) or not raw_splits:
        raise DatasetError(f"数据集 {name} 缺少 splits 配置")

    splits: dict[str, list[Sample]] = {}
    for split, label_rel in raw_splits.items():
        if split not in SPLITS:
            raise DatasetError(f"数据集 {name} 的划分 {split!r} 非法，应为 {SPLITS} 之一")
        label_path = Path(str(label_rel))
        if not label_path.is_absolute():
            label_path = ds_root / label_path
        if not label_path.is_file():
            raise DatasetError(f"数据集 {name} 的标注文件不存在: {label_path}")
        splits[split] = _load_labels(label_path, dataset=name, split=split)

    return Dataset(
        name=name,
        version=version,
        root=ds_root,
        splits=splits,
        meta=dict(spec.get("meta") or {}),
    )


def load_all(path: Path | None = None) -> dict[str, Dataset]:
    """加载清单中登记的全部数据集。"""
    mpath = path or settings.dataset_manifest
    if not mpath.is_file():
        logger.info("dataset_manifest_absent", path=str(mpath))
        return {}

    try:
        raw = json.loads(mpath.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DatasetError(f"数据集清单不是合法 JSON: {mpath} ({exc})") from exc

    if not isinstance(raw, dict) or "datasets" not in raw:
        raise DatasetError(f"数据集清单缺少 'datasets' 字段: {mpath}")

    raw_datasets = raw["datasets"]
    if not isinstance(raw_datasets, list):
        raise DatasetError(f"数据集清单 'datasets' 必须是数组: {mpath}")

    root = mpath.parent
    out: dict[str, Dataset] = {}
    for spec in raw_datasets:
        if not isinstance(spec, dict):
            raise DatasetError(f"数据集清单存在非对象条目: {mpath}")
        name = str(spec.get("name", "")).strip()
        if not name:
            raise DatasetError(f"数据集清单存在缺少 name 的条目: {mpath}")
        if name in out:
            raise DatasetError(f"数据集清单存在重名数据集 {name}: {mpath}")
        out[name] = load_dataset(name, spec, root=root)
    return out


def validate_dataset(ds: Dataset, *, check_files: bool = True) -> ValidationResult:
    """校验数据集：标签合法性、划分泄漏、图像存在性与重复。"""
    result = ValidationResult()
    all_samples = ds.samples()

    if not all_samples:
        result.issues.append(
            ValidationIssue("empty_dataset", "error", f"数据集 {ds.name} 没有任何样本")
        )
        return result

    # ---- 1. 标签合法性 ----
    for s in all_samples:
        if s.dr_grade is None:
            result.issues.append(
                ValidationIssue("missing_grade", "warning", "样本缺少 dr_grade 标签", s.image)
            )
        elif s.dr_grade not in VALID_GRADES:
            result.issues.append(
                ValidationIssue(
                    "invalid_grade",
                    "error",
                    f"dr_grade={s.dr_grade} 非法，应为 0..4",
                    s.image,
                )
            )
        if s.eye not in VALID_EYES:
            result.issues.append(
                ValidationIssue("invalid_eye", "error", f"eye={s.eye!r} 非法", s.image)
            )
        for les in s.lesions:
            if not isinstance(les, dict) or not les.get("type"):
                result.issues.append(
                    ValidationIssue("invalid_lesion", "warning", "病灶标注缺少 type", s.image)
                )

    # ---- 2. 划分泄漏：同一患者跨划分 ----
    patient_splits: dict[str, set[str]] = {}
    for s in all_samples:
        if s.patient_id:
            patient_splits.setdefault(s.patient_id, set()).add(s.split)
    for pid, splits in patient_splits.items():
        if len(splits) > 1:
            result.issues.append(
                ValidationIssue(
                    "split_leakage_patient",
                    "error",
                    f"患者 {pid} 同时出现在划分 {sorted(splits)}，训练/验证/测试必须按患者隔离",
                )
            )

    # ---- 3. 图像存在性与内容重复 ----
    content_hash: dict[str, list[str]] = {}
    for s in all_samples:
        ipath = Path(s.image)
        if not ipath.is_absolute():
            ipath = ds.root / ipath
        if check_files and not ipath.is_file():
            result.issues.append(
                ValidationIssue("image_missing", "error", f"图像文件不存在: {ipath}", s.image)
            )
            continue
        if s.sha256:
            content_hash.setdefault(s.sha256, []).append(s.image)
        elif check_files and ipath.is_file():
            try:
                content_hash.setdefault(file_sha256(ipath), []).append(s.image)
            except OSError:
                result.issues.append(
                    ValidationIssue(
                        "image_unreadable", "warning", f"图像无法读取: {ipath}", s.image
                    )
                )

    for images in content_hash.values():
        if len(images) > 1:
            result.issues.append(
                ValidationIssue(
                    "duplicate_image",
                    "error",
                    f"内容重复的图像出现在 {len(images)} 处: {images[:5]}",
                )
            )

    # ---- 4. 划分完整性 ----
    if "test" not in ds.splits or not ds.splits["test"]:
        result.issues.append(
            ValidationIssue("missing_test_split", "error", "数据集缺少 test 划分，无法做无偏评测")
        )
    if "train" not in ds.splits or not ds.splits["train"]:
        result.issues.append(
            ValidationIssue("missing_train_split", "warning", "数据集缺少 train 划分")
        )

    # ---- 5. 分级分布过偏提示 ----
    summary = ds.summary()
    if summary["graded_samples"] and summary["referable_rate"] == 0.0:
        result.issues.append(
            ValidationIssue(
                "no_referable_samples",
                "warning",
                "数据集中没有任何 referable（≥中度 NPDR）样本，无法评估漏诊率",
            )
        )

    return result


def manifest_health(path: Path | None = None) -> dict[str, Any]:
    """数据集清单健康度快照。"""
    mpath = path or settings.dataset_manifest
    if not mpath.is_file():
        return {"manifest_present": False, "manifest_path": str(mpath), "datasets": []}
    datasets = load_all(mpath)
    entries = []
    for name, ds in datasets.items():
        v = validate_dataset(ds)
        entries.append(
            {
                "name": name,
                "version": ds.version,
                "summary": ds.summary(),
                "validation": v.to_dict(),
            }
        )
    return {
        "manifest_present": True,
        "manifest_path": str(mpath),
        "datasets": entries,
    }
