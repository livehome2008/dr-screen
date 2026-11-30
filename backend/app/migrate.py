"""数据库迁移命令行入口。

    python -m app.migrate status      # 当前 revision / head
    python -m app.migrate upgrade      # 升到 head
    python -m app.migrate downgrade -1 # 回退一级
    python -m app.migrate check        # 检测模型与迁移的漂移（CI 用）
    python -m app.migrate revision -m "..."  # 生成新迁移（需先改模型）

`check` 是 CI 的守门命令：模型改了但忘了写迁移时它会非零退出。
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
    from app.core.migrations import current_revision, head_revision, is_up_to_date

    current = current_revision()
    head = head_revision()
    _print_json(
        {
            "current_revision": current,
            "head_revision": head,
            "up_to_date": is_up_to_date(),
        }
    )
    return 0


def cmd_upgrade(args: argparse.Namespace) -> int:
    from app.core.migrations import upgrade

    upgrade(args.revision)
    return 0


def cmd_downgrade(args: argparse.Namespace) -> int:
    from app.core.migrations import downgrade

    downgrade(args.revision)
    return 0


def cmd_check(_args: argparse.Namespace) -> int:
    """检测模型定义与迁移之间的漂移。

    退出码：

    - 0 —— 无漂移
    - 1 —— 有漂移（模型改了但没写迁移，或迁移写了但模型没跟上）
    """
    from app.core.migrations import schema_drift

    result = schema_drift()
    _print_json(result)
    if result["has_drift"]:
        print(
            "\n检测到 schema 漂移：模型定义与数据库实际结构不一致。\n"
            '请执行 `python -m app.migrate revision -m "..."` 生成迁移。',
            file=sys.stderr,
        )
        return 1
    return 0


def cmd_revision(args: argparse.Namespace) -> int:
    """基于当前模型生成新迁移（autogenerate）。"""
    from alembic import command
    from app.core.migrations import _alembic_config

    cfg = _alembic_config()
    command.revision(cfg, message=args.message, autogenerate=True, rev_id=args.rev_id)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="app.migrate", description="DR-Screen 数据库迁移工具")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看当前 revision 与 head").set_defaults(func=cmd_status)

    up = sub.add_parser("upgrade", help="升级到 head 或指定 revision")
    up.add_argument("revision", nargs="?", default="head")
    up.set_defaults(func=cmd_upgrade)

    down = sub.add_parser("downgrade", help="降级到指定 revision")
    down.add_argument("revision", nargs="?", default="-1")
    down.set_defaults(func=cmd_downgrade)

    sub.add_parser("check", help="检测 schema 漂移（CI 守门）").set_defaults(func=cmd_check)

    rev = sub.add_parser("revision", help="基于模型生成新迁移")
    rev.add_argument("-m", "--message", required=True, help="迁移描述")
    rev.add_argument("--rev-id", default=None, help="指定 revision id（默认随机）")
    rev.set_defaults(func=cmd_revision)

    return p


def main(argv: list[str] | None = None) -> int:
    # 日志走 stderr —— stdout 只放 JSON，方便 `| jq` 解析
    configure_logging(stream=sys.stderr)
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
