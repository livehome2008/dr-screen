"""知识库治理命令行入口。

    python -m app.kb manifest      # 查看治理清单与语料一致性
    python -m app.kb validate      # 校验语料（未授权来源 / 元数据缺失 / 复审日缺失）
    python -m app.kb governance    # 数据库侧治理现状（双人复核 / 复审到期 / 元数据）
    python -m app.kb due           # 列出到期需复审的条目
    python -m app.kb snapshot      # 创建知识库版本快照（FR-6-07）
    python -m app.kb import        # 把语料导入数据库（走草稿态，需复核后发布）

设计意图：把"知识库正式化"的流程做成**可执行、可审计**的命令，
而不是只写在文档里。医学部与运维都应当能用这些命令自查当前状态。
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from app.core.logging import configure_logging, get_logger

#: **模块级**把日志切到 stderr。
#:
#: 不在 `main()` 里切的话，直接调用 `cmd_xxx()` 的场景
#: （测试、脚本复用）日志仍然会混进 stdout 的 JSON 输出里。
#:
#: 为什么必须在 stderr：stdout 是 JSON 输出通道，
#: `python -m app.kb validate | jq` 依赖 stdout 是**纯 JSON**。
#: 日志混进去会让 jq 解析失败，而报错还指向 jq —— 指不到真正的根因。
#:
#: 这是一个 CLI 专属模块，所以在 import 时配置是安全的
#: （它只会被 CLI 入口导入）。
configure_logging(stream=sys.stderr)

logger = get_logger(__name__)


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def cmd_manifest(_args: argparse.Namespace) -> int:
    from app.kb.manifest import load_manifest

    _print_json(load_manifest().to_dict())
    return 0


def cmd_validate(_args: argparse.Namespace) -> int:
    from app.kb.manifest import validate_corpus

    result = validate_corpus()
    _print_json(result)
    return 0 if result.get("ok") else 1


def cmd_governance(_args: argparse.Namespace) -> int:
    from app.core.db import SessionLocal
    from app.kb.service import governance_report

    with SessionLocal() as db:
        report = governance_report(db)
    _print_json(report)
    return 0


def cmd_due(_args: argparse.Namespace) -> int:
    from app.core.db import SessionLocal
    from app.kb.service import review_due_items

    with SessionLocal() as db:
        items = [d.to_dict() for d in review_due_items(db)]
    _print_json({"count": len(items), "items": items})
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    from app.core.config import settings
    from app.core.db import SessionLocal
    from app.kb.service import create_snapshot
    from app.rag.store import knowledge_index

    with SessionLocal() as db:
        snap = create_snapshot(
            db, kb_version=settings.kb_version, index_hash=knowledge_index.index_hash
        )
        db.commit()
        _print_json(
            {
                "id": snap.id,
                "kb_version": snap.kb_version,
                "entry_count": snap.entry_count,
                "domains": snap.domains,
                "index_hash": snap.index_hash,
            }
        )
    return 0


def cmd_import(_args: argparse.Namespace) -> int:
    """把语料导入数据库（全部为 draft，需走双人复核后才能发布）。"""
    from sqlalchemy import select

    from app.core.db import SessionLocal
    from app.kb.manifest import corpus_path, load_manifest
    from app.kb.service import entry_content_hash
    from app.models.entities import KnowledgeEntry

    mf = load_manifest()
    path = corpus_path(mf)
    if not path.is_file():
        print(f"语料文件不存在: {path}", file=sys.stderr)
        return 1

    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))

    created, skipped = 0, 0
    with SessionLocal() as db:
        for row in rows:
            eid = str(row.get("id") or "").strip()
            if not eid:
                skipped += 1
                continue
            existing = db.execute(
                select(KnowledgeEntry).where(KnowledgeEntry.id == eid)
            ).scalar_one_or_none()
            if existing is None:
                entry = KnowledgeEntry(
                    id=eid,
                    domain=row.get("domain", "K1"),
                    title=row.get("title", ""),
                    content=row.get("content", ""),
                    clause_no=row.get("clause_no"),
                    section_path=row.get("section_path"),
                    source_doc=row.get("source_doc", ""),
                    publisher=row.get("publisher"),
                    version=row.get("version", "v1"),
                    effective_date=row.get("effective_date"),
                    expiry_date=row.get("expiry_date"),
                    evidence_level=row.get("evidence_level"),
                    population=list(row.get("population") or []),
                    access_level=row.get("access_level", "staff"),
                    # 导入一律为 draft：必须经双人复核才能发布
                    status="draft",
                    tags=list(row.get("tags") or []),
                    extra=dict(row.get("extra") or {}),
                    next_review_date=row.get("next_review_date"),
                )
                entry.content_hash = entry_content_hash(entry)
                db.add(entry)
                created += 1
            else:
                # 已存在的条目不覆盖内容与状态 —— 库内状态是权威
                skipped += 1
        db.commit()

    _print_json(
        {
            "corpus": str(path),
            "created": created,
            "unchanged": skipped,
            "note": "导入的条目均为 draft，需双人复核后方可发布（python -m app.kb 不含审批命令）",
        }
    )
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """把**当前内存索引**导出成 JSONL 语料文件。

    ## 用途

    `import` 的逆操作。正常流程里语料文件是**基线**
    （由 `python -m app.seed.knowledge_seed` 生成），
    数据库里已复核发布的条目在启动时**覆盖**同 id 的基线条目。

    这个命令导出的是**合并后的当前状态** —— 也就是
    "如果现在要重建一个语料文件，应该长什么样"。

    ## 为什么要导出**索引**而不是数据库

    导出数据库会带上 `status`（draft/active 等）——
    但语料文件是**基线**，加载时一律当作基线处理，
    状态由数据库决定。导出数据库会把状态写进基线文件，
    下次 `import` 时这些状态就变成了"已存在的条目"而被跳过，
    反而掩盖了"这条是否真的复核过"。

    导出索引（= 基线 + 已发布条目的内容，不含状态）就没有这个问题。

    ## 状态字段被剔除

    导出的条目**不含** `status` —— 与 `knowledge_seed` 生成的格式一致。
    """
    from pathlib import Path

    from app.rag.store import export_entries_jsonl

    out = Path(args.out)
    count = export_entries_jsonl(out)
    _print_json(
        {
            "out": str(out),
            "exported": count,
            "note": "导出的是当前索引（基线 + 已发布条目内容），不含 status 字段",
        }
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="app.kb", description="知识库治理")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("manifest", help="查看治理清单").set_defaults(func=cmd_manifest)
    sub.add_parser("validate", help="校验语料与清单一致性").set_defaults(func=cmd_validate)
    sub.add_parser("governance", help="数据库侧治理现状").set_defaults(func=cmd_governance)
    sub.add_parser("due", help="列出到期需复审的条目").set_defaults(func=cmd_due)
    sub.add_parser("snapshot", help="创建知识库版本快照").set_defaults(func=cmd_snapshot)
    sub.add_parser("import", help="把语料导入数据库（草稿态）").set_defaults(func=cmd_import)
    exp = sub.add_parser("export", help="把当前索引导出成 JSONL 语料文件")
    exp.add_argument("--out", default="knowledge/entries.jsonl", help="输出路径")
    exp.set_defaults(func=cmd_export)
    return p


def main() -> None:
    # **日志走 stderr** —— stdout 是 JSON 输出通道。
    #
    # 日志混进 stdout 会把 `python -m app.kb validate | jq` 这类用法弄坏：
    # jq 解析失败，报错信息还指向 jq 而不是真正的根因。
    configure_logging(stream=sys.stderr)
    args = build_parser().parse_args()
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
