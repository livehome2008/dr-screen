#!/usr/bin/env python3
"""通过 GitHub REST API 推送工作区内容（git 协议被墙时的兜底）。

## 为什么需要这个脚本

当前网络环境对 `github.com` 的 **git 协议端点**不可达：
    - `curl https://github.com` 返回 000（连接失败）
    - `git push` 报 `HTTP2 framing layer` / `Empty reply from server`

但 `api.github.com` **完全正常**（200），而 GitHub 的 Tree/Commit API
走的正是这个域名。所以改用 API 推送。

为什么不直接用 urllib：Python 默认 CA 链缺中间证书，会报
CERTIFICATE_VERIFY_FAILED。`gh` 用系统证书链，没这个问题 ——
所以这里让 gh 当传输层。

## 关键技巧：tree API 内联 content

`PUT /git/trees` 的每个条目可以直接带 `content` 字段，
服务端自己去建 blob。所以**整个仓库一次调用就能传完**，
不需要"每个文件一次 blob 请求"（194 个文件 = 194 次调用，慢到没法用）。

## 权衡

- **优点**：只依赖 API 域名，能在 git 协议被墙的环境里完成推送；一次调用完成
- **代价**：**不保留本地 git 历史** —— 只提交当前工作区快照

git 协议恢复后请改用 `git push`（保留历史更重要）。

## 用法

    GH_TOKEN=ghp_xxx python3 scripts/push_via_api.py
    GH_TOKEN=ghp_xxx python3 scripts/push_via_api.py --dry-run
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys

REPO = os.environ.get("DR_GITHUB_REPO", "livehome2008/dr-screen")
BRANCH = os.environ.get("DR_GITHUB_BRANCH", "main")
TOKEN = os.environ.get("GH_TOKEN", "")

# GitHub 单文件上限 100MB；再大就该走 LFS 了。
MAX_BLOB = 90 * 1024 * 1024


def gh(method: str, path: str, payload: dict | None = None, jq: str | None = None) -> str:
    """用 gh CLI 当传输层（它用系统证书链，绕开 Python CA 链缺失问题）。"""
    cmd = ["gh", "api", "-X", method, path]
    if payload is not None:
        cmd += ["--input", "-"]
    if jq:
        cmd += ["--jq", jq]

    data = json.dumps(payload).encode() if payload is not None else None
    res = subprocess.run(cmd, input=data, capture_output=True, check=False)
    if res.returncode != 0:
        raise SystemExit(f"gh api {method} {path} 失败:\n{res.stderr.decode()[:600]}")
    return res.stdout.decode().strip()


def tracked_files() -> list[str]:
    """工作区里被 git 跟踪的文件（不含 .gitignore 掉的）。"""
    out = subprocess.run(
        ["git", "ls-files", "-z"], capture_output=True, check=True
    ).stdout
    return [p.decode() for p in out.split(b"\0") if p]


def is_workflow(path: str) -> bool:
    """GitHub 禁止通过 Git Database API 改 workflow 文件。

    往 tree 里塞 `.github/workflows/*` 会让整个请求返回 404 ——
    而且是**静默的**：tree 里其他文件本来完全正常。
    这类文件必须走 Contents API（单文件 PUT）。
    """
    return path.startswith(".github/workflows/")


def upload_workflow(path: str, content: str, msg: str) -> None:
    """用 Contents API 上传单个 workflow 文件。

    注意：即使走 Contents API，**Token 缺 `workflow` scope 时也会 404**。
    GitHub 对权限不足的 workflow 操作故意返回 404 而不是 403 ——
    不泄露"文件存在"这个信息。

    所以这里的 404 有两种可能，处理方式不同：
    - 缺 `workflow` scope -> 提示用户重建 Token，**不要重试**
    - 文件已存在但 sha 没取到 -> 带上 sha 重试一次
    """
    payload = {
        "message": msg,
        "content": base64.b64encode(content.encode()).decode(),
        "branch": BRANCH,
    }
    # 文件已存在则需要带上 sha（否则 422 "sha wasn't supplied"）
    sha = ""
    try:
        existing = json.loads(gh("GET", f"repos/{REPO}/contents/{path}"))
        if isinstance(existing, dict) and "sha" in existing:
            sha = existing["sha"]
    except SystemExit:
        pass  # 不存在 -> 新建

    if sha:
        payload["sha"] = sha

    cmd = ["gh", "api", "-X", "PUT", f"repos/{REPO}/contents/{path}", "--input", "-"]
    res = subprocess.run(
        cmd, input=json.dumps(payload).encode(), capture_output=True, check=False
    )
    if res.returncode == 0:
        return

    err = res.stderr.decode()
    if "404" in err or "Not Found" in err:
        raise SystemExit(
            f"上传 {path} 失败：404 Not Found。\n"
            f"  最可能的原因是 **Token 缺 `workflow` scope**。\n"
            f"  GitHub 对权限不足的 workflow 操作返回 404（而非 403）以免泄露信息。\n"
            f"  解决：重建 Token 时在 scopes 里额外勾选 `workflow`，然后重跑本脚本。\n"
            f"  （或者等 git 协议恢复后直接用 `git push`。）"
        )
    raise SystemExit(f"上传 {path} 失败:\n{err[:600]}")


def main() -> int:
    if not TOKEN:
        raise SystemExit("需要 GH_TOKEN 环境变量")

    dry = "--dry-run" in sys.argv
    files = tracked_files()
    workflows = [f for f in files if is_workflow(f)]
    files = [f for f in files if not is_workflow(f)]
    print(f"仓库: {REPO}  分支: {BRANCH}  文件数: {len(files) + len(workflows)}")
    print(f"  其中 workflow 文件 {len(workflows)} 个（走 Contents API，不能进 tree）")

    # ---- 1. 组装 tree（内联 content，服务端自己建 blob）----
    entries = []
    skipped = []
    for path in files:
        with open(path, "rb") as f:
            raw = f.read()
        if len(raw) > MAX_BLOB:
            skipped.append(path)
            continue
        # tree API 的 content 字段只接受纯文本；二进制文件必须走 blob
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None:
            # 二进制文件：先单独建 blob 再引用
            blob = json.loads(
                gh(
                    "POST",
                    f"repos/{REPO}/git/blobs",
                    {
                        "content": base64.b64encode(raw).decode(),
                        "encoding": "base64",
                    },
                )
            )
            entries.append(
                {"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]}
            )
        else:
            entries.append({"path": path, "mode": "100644", "type": "blob", "content": text})

    if skipped:
        print(f"  ! 跳过超大文件: {skipped}")
    print(f"  tree 条目: {len(entries)}")

    if dry:
        print("--dry-run：跳过 tree 写入 / commit / ref 更新")
        return 0

    # ---- 2. 写入 tree ----
    # 注意：GitHub 的 tree 端点是 **POST**（不是 PUT）——
    # 用 PUT 会得到 404 No Found。
    parent = gh("GET", f"repos/{REPO}/git/ref/heads/{BRANCH}", jq=".object.sha")
    tree_sha = gh(
        "POST",
        f"repos/{REPO}/git/trees",
        {"base_tree": parent, "tree": entries},
        jq=".sha",
    )
    print(f"  tree {tree_sha}")

    # ---- 3. 创建 commit ----
    msg = subprocess.run(
        ["git", "log", "-1", "--pretty=%B"], capture_output=True, check=True
    ).stdout.decode().strip()
    commit_sha = gh(
        "POST",
        f"repos/{REPO}/git/commits",
        {"message": msg or "sync", "tree": tree_sha, "parents": [parent]},
        jq=".sha",
    )
    print(f"  commit {commit_sha}")

    # ---- 4. 更新 ref ----
    gh("PATCH", f"repos/{REPO}/git/refs/heads/{BRANCH}", {"sha": commit_sha, "force": False})
    print(f"  commit {commit_sha}")

    # ---- 5. 上传 workflow 文件（Contents API）----
    #
    # GitHub 禁止用 Git Database API 改 workflow —— 往 tree 里加
    # `.github/workflows/*` 会让整个请求 404。所以它们必须单独走 Contents API，
    # 每个文件一个 commit。
    for path in workflows:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        upload_workflow(path, content, f"ci: 更新 {path}")
        print(f"  workflow {path}")

    print(f"\n✓ 推送完成: {commit_sha}")
    print(f"  https://github.com/{REPO}/commit/{commit_sha}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
