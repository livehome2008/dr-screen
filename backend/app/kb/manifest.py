"""知识库治理清单（`knowledge/manifest.json`）的解析与校验。

对应 `docs/ARCHITECTURE.md` §8 第 2 项"知识库正式化"的**可追溯性**部分。

清单声明三件事：

1. **知识库版本**：`kb_version` —— 报告与 finding 上报的知识库版本标识。
2. **授权来源文档**：`sources` —— 哪些指南/共识/说明书是**获授权可录入**的。
   语料中出现的 `source_doc` 必须在清单内，否则无法证明该条目的版权与
   医学来源合法（PRD §16 R6）。
3. **复审策略**：`review_policy` —— 各域复审周期与到期处理方式。

清单缺失时**不做硬失败**（本地开发仍可跑），但会明确报告"清单缺失"，
而不是让人误以为来源已经过授权登记。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class KBManifestError(RuntimeError):
    """知识库治理清单存在结构性问题（配置事故，必须显式暴露）。"""


@dataclass
class SourceDoc:
    """一份获授权的来源文档。"""

    key: str
    title: str
    publisher: str
    version: str
    #: 是否已取得录入授权（false 时其条目不得发布）
    authorized: bool = True
    #: 版权与授权备注
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "publisher": self.publisher,
            "version": self.version,
            "authorized": self.authorized,
            "note": self.note,
        }


@dataclass
class ReviewPolicy:
    """复审策略。"""

    #: 域 -> 复审周期（月）
    interval_months: dict[str, int] = field(default_factory=dict)
    #: 到期未复核时的处理：exclude（从检索排除）/ warn（仅告警）
    on_overdue: str = "exclude"

    def to_dict(self) -> dict[str, Any]:
        return {
            "interval_months": self.interval_months,
            "on_overdue": self.on_overdue,
        }


@dataclass
class KBManifest:
    """知识库治理清单。"""

    kb_version: str
    corpus_path: str = "entries.jsonl"
    sources: dict[str, SourceDoc] = field(default_factory=dict)
    review_policy: ReviewPolicy = field(default_factory=ReviewPolicy)
    manifest_path: Path | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def loaded(self) -> bool:
        return self.manifest_path is not None

    def is_authorized(self, source_doc: str) -> bool:
        """该来源文档是否已登记授权。

        未登记 = 未授权 —— 默认拒绝，而不是默认放行。
        """
        doc = self.sources.get(source_doc)
        return bool(doc and doc.authorized)

    def unauthorized_sources(self) -> list[str]:
        return [k for k, v in self.sources.items() if not v.authorized]

    def to_dict(self) -> dict[str, Any]:
        return {
            "kb_version": self.kb_version,
            "corpus_path": self.corpus_path,
            "manifest_path": str(self.manifest_path) if self.manifest_path else None,
            "loaded": self.loaded,
            "sources": {k: v.to_dict() for k, v in self.sources.items()},
            "unauthorized_sources": self.unauthorized_sources(),
            "review_policy": self.review_policy.to_dict(),
            "meta": self.meta,
        }


def load_manifest(path: Path | None = None) -> KBManifest:
    """加载治理清单。

    - 清单不存在 -> 返回空清单（不报错，但明确标记 `loaded=False`）
    - 清单存在但非法 -> 抛 KBManifestError
    """
    mpath = path or (settings.kb_root / "manifest.json")
    if not mpath.is_file():
        logger.info("kb_manifest_absent", path=str(mpath))
        return KBManifest(
            kb_version=settings.kb_version,
            manifest_path=None,
        )

    try:
        raw = json.loads(mpath.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise KBManifestError(f"知识库治理清单不是合法 JSON: {mpath} ({exc})") from exc

    if not isinstance(raw, dict):
        raise KBManifestError(f"知识库治理清单根节点必须是对象: {mpath}")

    kb_version = str(raw.get("kb_version") or settings.kb_version)

    sources: dict[str, SourceDoc] = {}
    raw_sources = raw.get("sources") or []
    if not isinstance(raw_sources, list):
        raise KBManifestError(f"治理清单 'sources' 必须是数组: {mpath}")
    for item in raw_sources:
        if not isinstance(item, dict):
            raise KBManifestError(f"治理清单 'sources' 存在非对象条目: {mpath}")
        key = str(item.get("key") or "").strip()
        if not key:
            raise KBManifestError(f"治理清单来源条目缺少 key: {mpath}")
        if key in sources:
            raise KBManifestError(f"治理清单来源条目重复: {key}")
        sources[key] = SourceDoc(
            key=key,
            title=str(item.get("title") or key),
            publisher=str(item.get("publisher") or ""),
            version=str(item.get("version") or ""),
            authorized=bool(item.get("authorized", True)),
            note=item.get("note"),
        )

    policy_raw = raw.get("review_policy") or {}
    if not isinstance(policy_raw, dict):
        raise KBManifestError(f"治理清单 'review_policy' 必须是对象: {mpath}")
    intervals = policy_raw.get("interval_months") or {}
    if not isinstance(intervals, dict):
        raise KBManifestError(f"治理清单 'review_policy.interval_months' 必须是对象: {mpath}")
    on_overdue = str(policy_raw.get("on_overdue") or "exclude")
    if on_overdue not in ("exclude", "warn"):
        raise KBManifestError(
            f"治理清单 'review_policy.on_overdue' 非法: {on_overdue}，应为 exclude/warn"
        )

    logger.info("kb_manifest_loaded", path=str(mpath), sources=len(sources))
    return KBManifest(
        kb_version=kb_version,
        corpus_path=str(raw.get("corpus_path") or "entries.jsonl"),
        sources=sources,
        review_policy=ReviewPolicy(
            interval_months={str(k): int(v) for k, v in intervals.items()},
            on_overdue=on_overdue,
        ),
        manifest_path=mpath,
        meta=dict(raw.get("meta") or {}),
    )


def corpus_path(manifest: KBManifest | None = None) -> Path:
    """语料文件路径。"""
    mf = manifest if manifest is not None else load_manifest()
    p = Path(mf.corpus_path)
    if p.is_absolute():
        return p
    base = mf.manifest_path.parent if mf.manifest_path else settings.kb_root
    return base / p


def validate_corpus(manifest: KBManifest | None = None) -> dict[str, Any]:
    """校验语料与治理清单的一致性。

    检查项：
    - 语料中每条的 `source_doc` 是否已在清单登记（未登记 = 未授权）
    - 清单中标记为未授权的来源，其条目不得处于生效状态
    - 每条是否具备三元组元数据（来源 + 版本 + 生效日期）
    - 复审到期日的存在性
    """
    mf = manifest if manifest is not None else load_manifest()
    path = corpus_path(mf)
    result: dict[str, Any] = {
        "manifest_loaded": mf.loaded,
        "manifest_path": str(mf.manifest_path) if mf.manifest_path else None,
        "corpus_path": str(path),
        "corpus_present": path.is_file(),
        "kb_version": mf.kb_version,
        "total": 0,
        "unregistered_source": [],
        "unauthorized_but_active": [],
        "missing_metadata": [],
        "missing_review_date": [],
        "by_domain": {},
    }
    if not path.is_file():
        return result

    from app.rag.corpus import validate_entry_metadata

    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise KBManifestError(f"语料第 {lineno} 行不是合法 JSON: {path} ({exc})") from exc

    result["total"] = len(rows)
    for row in rows:
        eid = str(row.get("id") or "?")
        src = str(row.get("source_doc") or "")
        result["by_domain"][row.get("domain", "?")] = (
            result["by_domain"].get(row.get("domain", "?"), 0) + 1
        )
        if mf.loaded and src not in mf.sources:
            result["unregistered_source"].append({"id": eid, "source_doc": src})
        elif mf.loaded and not mf.is_authorized(src) and row.get("status") == "active":
            result["unauthorized_but_active"].append({"id": eid, "source_doc": src})
        errs = validate_entry_metadata(row)
        if errs:
            result["missing_metadata"].append({"id": eid, "errors": errs})
        if row.get("status") == "active" and not row.get("next_review_date"):
            result["missing_review_date"].append(eid)

    result["ok"] = not (
        result["unregistered_source"]
        or result["unauthorized_but_active"]
        or result["missing_metadata"]
    )
    return result
