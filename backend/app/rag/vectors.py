"""向量存储命令行入口。

    python -m app.rag.vectors status   # 查看实际生效的后端与健康状态
    python -m app.rag.vectors sync     # 把当前索引同步到向量库
    python -m app.rag.vectors prune    # 同步并删除库里多余的条目
    python -m app.rag.vectors check    # 校验配置与依赖是否就绪

`status` 会如实显示 **requested** 与 **effective** 两个后端 ——
配置写 pgvector 但连不上库时，effective 会是 memory 且 degraded=true。
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from app.core.logging import configure_logging, get_logger

logger = get_logger(__name__)


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def cmd_status(_args: argparse.Namespace) -> int:
    from app.rag.vectorstore import store_health

    _print_json(store_health())
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    from app.rag.store import knowledge_index

    result = knowledge_index.sync_to_vector_store(prune=args.prune)
    _print_json(result)
    return 0


def cmd_prune(_args: argparse.Namespace) -> int:
    from app.rag.store import knowledge_index

    result = knowledge_index.sync_to_vector_store(prune=True)
    _print_json(result)
    return 0


def cmd_check(_args: argparse.Namespace) -> int:
    """校验配置与依赖是否就绪（退出码非 0 表示未就绪）。

    "就绪"的定义：**实际生效的后端 == 配置的后端**。
    降级到 memory 虽然功能不缺失，但对运维来说"没按配置跑"就是没就绪。
    """
    from app.core.config import settings
    from app.rag.vectorstore import store_health

    health = store_health()
    issues: list[str] = []
    configured = settings.vector_store
    effective = health.get("effective_backend")

    if configured != effective:
        reason = health.get("degraded_reason") or "未知原因"
        issues.append(f"配置后端 {configured} 未生效（实际 {effective}）：{reason}")

    if configured == "pgvector":
        # pgvector 后端走原生 SQL（CAST(:vec AS vector)），
        # **不需要** Python 侧的 pgvector 包；真正的前提是数据库里的
        # `vector` 扩展与 kb_vector_entries 表（由迁移 0002 建立）。
        if effective == "pgvector" and not health.get("available"):
            issues.append("pgvector 已选中但探测失败")
    elif configured == "milvus":
        try:
            import pymilvus  # type: ignore # noqa: F401
        except Exception:
            issues.append("未安装 pymilvus（pip install 'pymilvus>=2.3'）")

    result = {
        "configured_backend": configured,
        "effective_backend": effective,
        "vector_dim": settings.vector_dim,
        "available": health.get("available"),
        "degraded": health.get("degraded"),
        "issues": issues,
        "ready": not issues,
    }
    _print_json(result)
    if issues:
        print("\n向量存储未就绪（检索会退回内存实现，功能不缺失）。", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="app.rag.vectors", description="DR-Screen 向量存储工具")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看实际生效的后端与健康状态").set_defaults(func=cmd_status)
    sub.add_parser("sync", help="把当前索引同步到向量库").set_defaults(func=cmd_sync)
    sub.add_parser("prune", help="同步并删除库里多余的条目").set_defaults(func=cmd_prune)
    sub.add_parser("check", help="校验配置与依赖是否就绪").set_defaults(func=cmd_check)
    return p


def main(argv: list[str] | None = None) -> int:
    # 日志走 stderr —— stdout 只放 JSON，方便 `| jq` 解析
    configure_logging(stream=sys.stderr)
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
