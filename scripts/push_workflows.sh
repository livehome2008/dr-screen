#!/usr/bin/env bash
# 把 .github/workflows/ 里的文件补传到 GitHub
#
# ## 为什么单独一个脚本
#
# `scripts/push_via_api.py` 能推全部代码，但**推不了 workflow 文件**：
# GitHub 禁止通过 Git Database API 改 workflow，必须走 Contents API，
# 而 Contents API 对 workflow 还要求 Token 额外有 `workflow` scope。
#
# 缺 scope 时 GitHub 返回 **404 而不是 403** —— 故意不泄露"文件存在"。
# 这个坑很容易误判成"文件路径写错了"。
#
# 所以有了这个独立脚本：等 Token 有了 `workflow` scope 之后，
# 单独把 workflow 补上去，不用重推整个仓库。
#
# ## 用法
#
#     GH_TOKEN=ghp_xxx bash scripts/push_workflows.sh
#
# Token 需要 scopes: repo + workflow

set -euo pipefail

REPO="${DR_GITHUB_REPO:-livehome2008/dr-screen}"
BRANCH="${DR_GITHUB_BRANCH:-main}"

command -v gh >/dev/null 2>&1 || { echo "需要 gh CLI" >&2; exit 1; }
[ -n "${GH_TOKEN:-}" ] || { echo "需要 GH_TOKEN 环境变量" >&2; exit 1; }

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

# 检查 scope —— 提前给出可操作的提示，而不是等 404 才说
SCOPES="$(curl -sI --max-time 15 -H "Authorization: Bearer $GH_TOKEN" \
    https://api.github.com/user | grep -i '^x-oauth-scopes:' | tr -d '\r' | cut -d: -f2- | xargs)"
echo "Token scopes: ${SCOPES:-未知}"

if ! echo "$SCOPES" | grep -q "workflow"; then
    echo >&2
    echo "✗ Token 缺 \`workflow\` scope —— workflow 文件推不上去。" >&2
    echo "  GitHub 对权限不足的 workflow 操作返回 404（不是 403），很容易误判。" >&2
    echo "  解决：https://github.com/settings/tokens/new 重建 Token，scopes 勾选" >&2
    echo "        \`repo\` + \`workflow\`。" >&2
    exit 1
fi

COUNT=0
while IFS= read -r -d '' f; do
    case "$f" in
        .github/workflows/*) ;;
        *) continue ;;
    esac
    COUNT=$((COUNT + 1))
    SHA="$(gh api "repos/$REPO/contents/$f" --jq '.sha' 2>/dev/null || true)"
    ARGS=(--input -)
    PAYLOAD="$(python3 -c '
import base64, json, sys
content = open(sys.argv[1], "rb").read()
p = {"message": "ci: 更新 " + sys.argv[1],
     "content": base64.b64encode(content).decode(),
     "branch": sys.argv[2]}
if sys.argv[3]:
    p["sha"] = sys.argv[3]
print(json.dumps(p))
' "$f" "$BRANCH" "$SHA")"
    printf '%s' "$PAYLOAD" | gh api -X PUT "repos/$REPO/contents/$f" --input - >/dev/null
    echo "  ✓ $f"
done < <(git ls-files -z)

echo "✓ 上传 $COUNT 个 workflow 文件"
