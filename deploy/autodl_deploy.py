"""AutoDL 部署脚本：一键体检 + 启动。

用法：
    python deploy/autodl_deploy.py check     # 环境体检
    python deploy/autodl_deploy.py prepare   # 安装依赖 + 初始化数据
    python deploy/autodl_deploy.py serve     # 启动 API 服务
    python deploy/autodl_deploy.py all       # prepare + serve
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKEND = PROJECT_ROOT / "backend"


def sh(cmd: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    print(f"\n$ {cmd}")
    return subprocess.run(cmd, shell=True, cwd=cwd, check=check)


def check() -> dict:
    """环境体检：输出部署建议。"""
    report: dict = {"python": {}, "gpu": {}, "disk": {}, "packages": {}, "recommend": []}

    report["python"] = {"version": sys.version.split()[0], "executable": sys.executable}

    nvidia = shutil.which("nvidia-smi")
    if nvidia:
        try:
            out = subprocess.run(
                "nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader",
                shell=True,
                capture_output=True,
                text=True,
                timeout=20,
            )
            report["gpu"] = {"available": True, "devices": out.stdout.strip().splitlines()}
        except Exception as exc:
            report["gpu"] = {"available": True, "error": str(exc)}
    else:
        report["gpu"] = {"available": False}
        report["recommend"].append(
            "未检测到 GPU。系统仍可运行（AI 层降级为确定性启发式实现），"
            "但无法达到 PRD 的 3 秒内推理时延指标。建议租用 GPU 实例。"
        )

    try:
        st = os.statvfs(PROJECT_ROOT)
        free_gb = st.f_bavail * st.f_frsize / 1024**3
        total_gb = st.f_blocks * st.f_frsize / 1024**3
        report["disk"] = {"free_gb": round(free_gb, 1), "total_gb": round(total_gb, 1)}
        if free_gb < 20:
            report["recommend"].append(
                f"磁盘剩余 {free_gb:.1f} GB，模型权重与索引建议预留 50 GB 以上。"
            )
    except Exception:
        pass

    try:
        import importlib.util

        for mod in ("fastapi", "torch", "ultralytics", "sentence_transformers", "onnxruntime"):
            report["packages"][mod] = importlib.util.find_spec(mod) is not None
        if not report["packages"].get("torch"):
            report["recommend"].append(
                "未安装 torch。若要在本机训练或导出模型请安装 ai extra；"
                "若只做推理服务，使用导出的 ONNX 并安装 onnxruntime-gpu。"
            )
        if not report["packages"].get("sentence_transformers"):
            report["recommend"].append(
                "未安装 sentence-transformers，RAG 将使用内置 TF-IDF 回退（功能可用，召回下降）。"
            )
    except Exception:
        pass

    if shutil.which("lsof"):
        for port in (8000, 8001, 11112):
            r = subprocess.run(f"lsof -i :{port} -t", shell=True, capture_output=True, text=True)
            report.setdefault("ports", {})[port] = "in-use" if r.stdout.strip() else "free"

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return report


def _python() -> Path:
    py = BACKEND / ".venv" / "bin" / "python"
    if not py.exists():
        py = BACKEND / ".venv" / "Scripts" / "python.exe"
    return py


def prepare() -> None:
    """安装依赖 + 迁移 schema + 初始化数据 + 加载知识库。"""
    if not (BACKEND / ".venv").exists():
        sh("python3 -m venv .venv", cwd=BACKEND)
    py = _python()
    sh(f'"{py}" -m pip install -U pip', cwd=BACKEND)
    sh(f'"{py}" -m pip install -e ".[dev]"', cwd=BACKEND)
    sh(f'"{py}" -m app.seed.knowledge_seed', cwd=BACKEND)
    # schema 迁移：显式执行 `upgrade head`（幂等）。
    # `app.seed` 内部也会迁移，这里先跑一次是为了在写入种子数据前
    # 就把 schema 准备好，失败时能在最前面看到错误。
    sh(f'"{py}" -m app.migrate upgrade', cwd=BACKEND)
    sh(f'"{py}" -m app.seed', cwd=BACKEND)
    print("\n准备完成。启动服务：python deploy/autodl_deploy.py serve")


def migrate(revision: str = "head") -> None:
    """执行数据库迁移（AutoDL 部署入口）。"""
    py = _python()
    sh(f'"{py}" -m app.migrate upgrade {revision}', cwd=BACKEND)


def migrate_check() -> None:
    """检测 schema 漂移（模型 vs 迁移）。"""
    py = _python()
    sh(f'"{py}" -m app.migrate check', cwd=BACKEND)


def vectors_status() -> None:
    """查看向量存储实际生效的后端与健康状态。"""
    py = _python()
    sh(f'"{py}" -m app.rag.vectors status', cwd=BACKEND)


def vectors_check() -> None:
    """校验向量存储就绪（未按配置跑则退出码非 0）。"""
    py = _python()
    sh(f'"{py}" -m app.rag.vectors check', cwd=BACKEND)


def vectors_sync(prune: bool = False) -> None:
    """把当前知识索引同步到向量库（幂等）。"""
    py = _python()
    cmd = f'"{py}" -m app.rag.vectors {"prune" if prune else "sync"}'
    sh(cmd, cwd=BACKEND)


def serve(host: str = "0.0.0.0", port: int = 8000, workers: int = 1) -> None:
    """启动 API 服务。"""
    py = _python()
    os.chdir(BACKEND)
    cmd = [
        str(py),
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        host,
        "--port",
        str(port),
        "--workers",
        str(workers),
    ]
    print(f"启动: {' '.join(cmd)}")
    subprocess.run(cmd, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="DR-Screen AutoDL 部署工具")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("prepare")
    m = sub.add_parser("migrate", help="执行数据库迁移（默认 upgrade head）")
    m.add_argument("revision", nargs="?", default="head")
    sub.add_parser("migrate-check", help="检测 schema 漂移")
    sub.add_parser("vectors-status", help="查看向量存储实际生效的后端与健康状态")
    sub.add_parser("vectors-check", help="校验向量存储就绪")
    vs = sub.add_parser("vectors-sync", help="把知识索引同步到向量库")
    vs.add_argument("--prune", action="store_true", help="同时删除库里多余的条目")
    p = sub.add_parser("serve")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--workers", type=int, default=1)
    sub.add_parser("all")
    args = parser.parse_args()

    if args.cmd == "check":
        check()
    elif args.cmd == "prepare":
        prepare()
    elif args.cmd == "migrate":
        migrate(args.revision)
    elif args.cmd == "migrate-check":
        migrate_check()
    elif args.cmd == "vectors-status":
        vectors_status()
    elif args.cmd == "vectors-check":
        vectors_check()
    elif args.cmd == "vectors-sync":
        vectors_sync(prune=args.prune)
    elif args.cmd == "serve":
        serve(args.host, args.port, args.workers)
    elif args.cmd == "all":
        prepare()
        serve()


if __name__ == "__main__":
    main()