"""模型注册命令行入口。

    python -m app.registry weights          # 查看权重清单健康度
    python -m app.registry datasets         # 查看数据集清单与校验结果
    python -m app.registry evaluate <ds>    # 在数据集上跑评测（用当前生效的推理链路）
    python -m app.registry register <ds>    # 评测并注册模型（状态 = shadow）
    python -m app.registry promote <name> <version> <task>   # 提升为 active（复核闸门）
    python -m app.registry disable <name> <version> <task>

设计：`register` 走的是**真实推理链路**（`app.pipeline`），
而不是让使用者手填 y_pred —— 手填的指标没有任何可信度。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.core.db import SessionLocal
from app.core.logging import configure_logging, get_logger

#: **模块级**把日志切到 stderr。
#:
#: 不在 `main()` 里切的话，直接调用 `cmd_xxx()` 的场景
#: （测试、脚本复用）日志仍然会混进 stdout 的 JSON 输出里。
#:
#: 为什么必须在 stderr：stdout 是 JSON 输出通道，
#: `python -m app.registry weights | jq` 依赖 stdout 是**纯 JSON**。
#: 日志混进去会让 jq 解析失败，而报错还指向 jq —— 指不到真正的根因。
#:
#: 这是一个 CLI 专属模块，所以在 import 时配置是安全的
#: （它只会被 CLI 入口导入）。
configure_logging(stream=sys.stderr)

logger = get_logger(__name__)


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def cmd_weights(_args: argparse.Namespace) -> int:
    from app.registry.weights import manifest_health

    _print_json(manifest_health())
    return 0


def cmd_datasets(_args: argparse.Namespace) -> int:
    from app.registry.dataset import manifest_health

    _print_json(manifest_health())
    return 0


def _run_inference_on_dataset(dataset_name: str) -> dict[str, Any]:
    """在数据集的 test 划分上跑当前推理链路，收集预测。

    返回 {"y_true", "y_pred", "confidences", "predictions"}。
    """
    from app.pipeline import pipeline
    from app.registry.dataset import load_all as load_datasets

    datasets = load_datasets()
    ds = datasets.get(dataset_name)
    if ds is None:
        raise SystemExit(f"数据集未登记: {dataset_name}")

    samples = ds.samples("test")
    if not samples:
        raise SystemExit(f"数据集 {dataset_name} 没有 test 划分样本")

    y_true: list[int | None] = []
    y_pred: list[int | None] = []
    confidences: list[float] = []
    predictions: dict[str, list[dict[str, Any]]] = {}

    for s in samples:
        y_true.append(s.dr_grade)
        ipath = Path(s.image)
        if not ipath.is_absolute():
            ipath = ds.root / ipath
        if not ipath.is_file():
            y_pred.append(None)
            confidences.append(0.0)
            continue

        result = pipeline.run(str(ipath))
        if result.blocked or result.decision is None:
            # 质量不可用 -> 不产生预测（这正是"不可用图像不输出无 DR"的红线）
            y_pred.append(None)
            confidences.append(0.0)
            continue

        d = result.decision
        y_pred.append(int(d["dr_grade"]))
        confidences.append(float(d["confidence"]))
        predictions[s.image] = list(d.get("lesions", []))

    return {
        "y_true": y_true,
        "y_pred": y_pred,
        "confidences": confidences,
        "predictions": predictions,
        "dataset": ds,
    }


def cmd_evaluate(args: argparse.Namespace) -> int:
    from app.registry.evaluate import evaluate_calibration, evaluate_detection, evaluate_grading

    run = _run_inference_on_dataset(args.dataset)
    grade = evaluate_grading(run["y_true"], run["y_pred"])
    calib = evaluate_calibration(run["confidences"], run["y_true"], run["y_pred"])
    detection = None
    if any(s.lesions for s in run["dataset"].samples("test")):
        detection = evaluate_detection(run["dataset"].samples("test"), run["predictions"])

    _print_json(
        {
            "dataset": args.dataset,
            "grade_metrics": grade.to_dict(),
            "calibration": calib,
            "detection": detection,
        }
    )
    return 0


def cmd_register(args: argparse.Namespace) -> int:
    from app.registry.service import RegistrationRequest, register_model
    from app.registry.weights import resolve

    entry = resolve(args.task)
    if entry is None:
        raise SystemExit(
            f"任务 {args.task} 没有可用的已登记权重（检查 models/manifest.json 与文件完整性）"
        )

    run = _run_inference_on_dataset(args.dataset)
    ds = run["dataset"]

    with SessionLocal() as db:
        outcome = register_model(
            db,
            RegistrationRequest(
                model_name=args.name or entry.name,
                task=args.task,
                weight=entry,
                dataset=ds,
                y_true=run["y_true"],
                y_pred=run["y_pred"],
                confidences=run["confidences"],
                predictions=run["predictions"],
            ),
            actor_id=None,
            actor_role="cli",
        )
        db.commit()
        _print_json(outcome.to_dict())
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    from app.registry.service import set_status

    with SessionLocal() as db:
        try:
            model = set_status(
                db,
                model_name=args.name,
                version=args.version,
                task=args.task,
                target_status="active",
                actor_role="cli",
                reason=args.reason,
            )
        except LookupError as exc:
            raise SystemExit(str(exc)) from exc
        except ValueError as exc:
            print(f"闸门未通过：{exc}", file=sys.stderr)
            db.rollback()
            return 1
        db.commit()
        _print_json(
            {"model_name": model.model_name, "version": model.version, "status": model.status}
        )
    return 0


def cmd_disable(args: argparse.Namespace) -> int:
    from app.registry.service import set_status

    with SessionLocal() as db:
        try:
            model = set_status(
                db,
                model_name=args.name,
                version=args.version,
                task=args.task,
                target_status="disabled",
                actor_role="cli",
                reason=args.reason,
            )
        except LookupError as exc:
            raise SystemExit(str(exc)) from exc
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        db.commit()
        _print_json(
            {"model_name": model.model_name, "version": model.version, "status": model.status}
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="app.registry", description="模型注册与数据集治理")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("weights", help="查看权重清单健康度").set_defaults(func=cmd_weights)
    sub.add_parser("datasets", help="查看数据集清单与校验结果").set_defaults(func=cmd_datasets)

    pe = sub.add_parser("evaluate", help="在数据集 test 划分上评测当前推理链路")
    pe.add_argument("dataset")
    pe.set_defaults(func=cmd_evaluate)

    pr = sub.add_parser("register", help="评测并注册模型（状态 = shadow）")
    pr.add_argument("dataset")
    pr.add_argument("--task", default="grade", choices=["grade", "detect", "segment", "iqa"])
    pr.add_argument("--name", default=None, help="模型名，默认取权重清单中的 name")
    pr.set_defaults(func=cmd_register)

    pp = sub.add_parser("promote", help="提升模型为 active（复核闸门）")
    pp.add_argument("name")
    pp.add_argument("version")
    pp.add_argument("task")
    pp.add_argument("--reason", default=None)
    pp.set_defaults(func=cmd_promote)

    pd = sub.add_parser("disable", help="停用模型")
    pd.add_argument("name")
    pd.add_argument("version")
    pd.add_argument("task")
    pd.add_argument("--reason", default=None)
    pd.set_defaults(func=cmd_disable)

    return p


def main() -> None:
    # **日志走 stderr** —— stdout 是 JSON 输出通道。
    #
    # 日志混进 stdout 会把 `python -m app.registry weights | jq` 这类用法弄坏：
    # jq 解析失败，报错信息还指向 jq 而不是真正的根因。
    configure_logging(stream=sys.stderr)
    args = build_parser().parse_args()
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
