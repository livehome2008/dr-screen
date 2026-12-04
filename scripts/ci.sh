#!/usr/bin/env bash
# CI 守门条件 —— 与 .github/workflows/ci.yml **逐条对应**。
#
# ## 为什么要抽成脚本
#
# 流水线 YAML 里的命令散在各处，改一处忘另一处很常见。
# 而且 YAML 本身**跑不了** —— 开发者想验证"我这次提交会不会红"，
# 只能推上去等 CI 反馈（几分钟），或者在本地手动敲六条命令（容易漏）。
#
# 抽成脚本后：
#   - 流水线只调用这一个脚本 —— 改守门条件只改一处
#   - 开发者本地 `bash scripts/ci.sh` 得到**同样的结论**
#
# **注意**：本脚本必须能在**干净的 checkout** 上跑（无 .env、依赖刚装好）。
# 所以每个守门条件都显式设置它需要的路径，不依赖本地开发环境。

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND="$REPO_ROOT/backend"
FRONTEND="$REPO_ROOT/frontend"

# CI 环境没有 .env（被 gitignore），所以路径要显式给。
# 用临时目录，避免污染开发库 —— 漂移检测要建表、删表。
TMP_ROOT="${CI_TMP_ROOT:-$(mktemp -d -t dr-screen-ci-XXXXXX)}"
trap 'rm -rf "$TMP_ROOT"' EXIT

export DR_STORAGE_ROOT="$TMP_ROOT/data"
export DR_DATABASE_URL="sqlite:///$TMP_ROOT/ci.db"
export DR_KB_ROOT="$REPO_ROOT/knowledge"
export DR_SECRET_KEY="ci-secret-key-not-used-for-real-data-32b"

# 解释器选择。
#
# CI（GitHub Actions）里用系统的 `python`；本地跑时裸 `python` 常常不存在
# （macOS 只有 `python3`，venv 里只有 `python`），所以这里做一次回退：
#   1) $PYTHON（显式指定，最优先）
#   2) backend/.venv/bin/python（本地开发 venv）
#   3) 系统 python / python3
#
# 注意 **不能用 `command -v` 判空就退出**：容器里 `python` 可能指向
# Python 2。显式检查版本号更可靠。
pick_python() {
    if [ -n "${PYTHON:-}" ]; then
        echo "$PYTHON"
        return 0
    fi
    if [ -x "$BACKEND/.venv/bin/python" ]; then
        echo "$BACKEND/.venv/bin/python"
        return 0
    fi
    if command -v python >/dev/null 2>&1 && python -c 'import sys; sys.exit(0 if sys.version_info[0] == 3 else 1)' 2>/dev/null; then
        command -v python
        return 0
    fi
    if command -v python3 >/dev/null 2>&1; then
        command -v python3
        return 0
    fi
    return 1
}

if ! PY="$(pick_python)"; then
    printf '\033[1;31mFAIL: 找不到 Python 3 解释器\033[0m\n' >&2
    printf '  可用 PYTHON=/path/to/python 指定\n' >&2
    exit 1
fi
echo "使用解释器: $PY"

step() { printf '\n\033[1;34m==> %s\033[0m\n' "$1"; }
fail() { printf '\n\033[1;31mFAIL: %s\033[0m\n' "$1" >&2; exit 1; }

# ------------------------------------------------------------------
# 后端
# ------------------------------------------------------------------
cd "$BACKEND"

step "ruff 静态检查"
"$PY" -m ruff check app tests || fail "ruff check"

step "ruff 格式检查"
"$PY" -m ruff format --check app tests || fail "ruff format"

step "单元与集成测试"
# pytest 自己会设 DR_DATABASE_URL / DR_STORAGE_ROOT（tests/conftest.py），
# 这里的设置只是兜底（万一某个用例没走 conftest）。
#
# `--durations=15` 把最慢的 15 条用例打出来 —— CI 上比本地慢，
# 真出问题时得能一眼看出是哪条在拖时间，而不是干等半小时。
#
# ## 为什么要限制线程数
#
# numpy / OpenCV 默认按**本机核数**开线程。
# CI runner 只有 2 vCPU，开 8~16 个线程时，
# 光线程调度与上下文切换的开销就能吃掉大部分时间 ——
# 实测在 CPU 竞争下，限成 2 线程比 8 线程快 11%。
#
# 本地核数多，这个设置影响不大；两边保持一致便于对比。
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-2}"
export OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-2}"
export MKL_NUM_THREADS="${MKL_NUM_THREADS:-2}"
export NUMEXPR_NUM_THREADS="${NUMEXPR_NUM_THREADS:-2}"
#
# ## 为什么并行跑
#
# 测试里**大量时间在等 IO**（fsync、socket、子进程启动、DDL），
# 不是纯 CPU 密集 —— 把这些等待重叠起来就能省时间。
#
# worker 数默认取**本机核数与 4 的较小值**：
# 开太多只会互相抢 CPU，反而更慢。
#
# 并行安全性由 `tests/test_parallel_isolation.py` 守着
# （存储目录 / 数据库 / 队列命名空间 / DICOM 端口都按 worker 隔离）。
"$PY" -m pytest -q --tb=short --durations=15 -n "${PYTEST_WORKERS:-2}" || fail "pytest"

step "迁移漂移检测（模型 vs 迁移）"
# **必须先 upgrade 到 head** —— 否则比较的是"模型 vs 空库"，
# 必然报一堆"缺表"的假漂移。真正的漂移是
# "迁移跑完了但模型还有没建的东西"（或反过来）。
#
# 退出码 1 = 有漂移 = 有人改了模型但忘了写迁移。
"$PY" -m app.migrate upgrade || fail "migrate upgrade"
"$PY" -m app.migrate check || fail "迁移漂移：模型改了但没写迁移"

step "知识库治理校验"
# 来源未授权 / 缺元数据 / 缺复审日 -> 退出码非 0。
"$PY" -m app.kb validate || fail "知识库治理校验未通过"

step "离线生成 PostgreSQL DDL"
# 不需要真的 PG 服务器 —— 离线模式只生成 SQL 文本。
# 目的是保证迁移脚本在 PostgreSQL 上也能跑（SQLite 与 PG 的
# DDL 能力不同，见 ARCHITECTURE.md §11.5）。
export DR_DATABASE_URL="postgresql+psycopg://u:p@localhost/dr"
"$PY" -m alembic upgrade head --sql > "$TMP_ROOT/pg_ddl.sql" || fail "PG DDL 生成"

step "DDL 内容断言"
grep -q "CREATE TABLE exam_orders" "$TMP_ROOT/pg_ddl.sql" || fail "缺 exam_orders"
grep -q "CREATE TABLE two_factor_secrets" "$TMP_ROOT/pg_ddl.sql" || fail "缺 two_factor_secrets"
grep -q "CREATE TYPE userrole AS ENUM" "$TMP_ROOT/pg_ddl.sql" || fail "缺 userrole 枚举"

# ------------------------------------------------------------------
# 前端
# ------------------------------------------------------------------
if [ -d "$FRONTEND" ]; then
    cd "$FRONTEND"

    step "前端 ESLint"
    npm run lint || fail "eslint"

    step "前端 TypeScript 构建"
    npm run build || fail "前端构建"
fi

printf '\n\033[1;32m全部守门条件通过\033[0m\n'
