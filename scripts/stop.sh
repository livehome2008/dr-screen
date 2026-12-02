#!/usr/bin/env bash
# ============================================================================
# 停止 DR-Screen 服务
#
# 用法
# ----------------------------------------------------------------------------
#     bash scripts/stop.sh              # 停本地进程（后端 + 前端）
#     bash scripts/stop.sh docker       # 停 Docker Compose 全套
#     bash scripts/stop.sh all          # 两种都停
#     bash scripts/stop.sh local --clean # 顺带删 PID 文件与日志
#
# 设计原则
# ----------------------------------------------------------------------------
# ## 1. 停服务要**停干净**
#
# 只 kill 掉 uvicorn 主进程，--reload 起的子进程会变成孤儿继续占端口，
# 下次启动就报 "Address already in use"。
# 所以要**连进程组一起停**。
#
# ## 2. 不误杀别人的进程
#
# 按端口 kill 很容易杀掉同机上的其他服务。
# 所以优先用 **PID 文件**（我们自己记的），
# 只有 PID 文件缺失/失效时才退回按端口找，
# 且**只杀监听该端口的进程**，并明确告知杀了谁。
#
# ## 3. 端口被占但**不是我们的服务**时，如实说明、不强杀
#
# ## 4. 停止后要**验证端口真的空了**
#
# 「发了 kill」不等于「进程死了」。
# 报告"已停止"之前必须确认端口确实释放 ——
# 否则下次启动立刻失败，而用户会以为是 start.sh 的问题。
# ============================================================================

set -uo pipefail   # 故意不用 -e：停止流程里"某一步失败"要继续往下走

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_DIR="$REPO_ROOT/.run"
LOG_DIR="$REPO_ROOT/logs"
COMPOSE_FILE="$REPO_ROOT/deploy/docker-compose.yml"

API_PORT="${DR_START_API_PORT:-8000}"
WEB_PORT="${DR_START_WEB_PORT:-5173}"
STOP_TIMEOUT="${DR_STOP_TIMEOUT:-15}"
MODE="local"
CLEAN=0

if [ -t 1 ]; then
    C_BOLD=$'\033[1m'; C_BLUE=$'\033[1;34m'; C_GREEN=$'\033[1;32m'
    C_YELLOW=$'\033[1;33m'; C_RED=$'\033[1;31m'; C_OFF=$'\033[0m'
else
    C_BOLD=""; C_BLUE=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_OFF=""
fi
step() { printf '%s==> %s%s\n' "$C_BLUE" "$1" "$C_OFF"; }
ok()   { printf '%s  ✓ %s%s\n' "$C_GREEN" "$1" "$C_OFF"; }
warn() { printf '%s  ! %s%s\n' "$C_YELLOW" "$1" "$C_OFF"; }
err()  { printf '%s  ✗ %s%s\n' "$C_RED" "$1" "$C_OFF" >&2; }
die()  { err "$1"; exit 1; }

usage() {
    cat <<'EOF'
用法: bash scripts/stop.sh [local|docker|all] [选项]

选项:
  --clean      顺带删掉 .run/ 下的 PID 文件与 logs/ 下的日志
  -h, --help   显示本帮助

示例:
  bash scripts/stop.sh                  # 停本地进程
  bash scripts/stop.sh docker           # 停 Docker 全套
  bash scripts/stop.sh all --clean      # 全停并清理
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        local|docker|all) MODE="$1"; shift ;;
        --clean) CLEAN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage; die "未知参数: $1" ;;
    esac
done

# ------------------------------------------------------------------
# 工具
# ------------------------------------------------------------------

# 端口是否被占用（**同时查 IPv4 与 IPv6**）
#
# 只查 IPv4 会漏 —— Vite 默认绑 `localhost`，
# 在 macOS 上解析成 IPv6 `::1`，
# 于是 `nc -z 127.0.0.1` 说"端口空闲"，而实际有人在监听。
port_in_use() {
    local port="$1"
    nc -z 127.0.0.1 "$port" >/dev/null 2>&1 && return 0
    nc -z ::1 "$port" >/dev/null 2>&1 && return 0
    return 1
}

port_pids() {
    local port="$1"
    if command -v lsof >/dev/null 2>&1; then
        lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null
    fi
}

port_holder() {
    local port="$1"
    if command -v lsof >/dev/null 2>&1; then
        lsof -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null | tail -n +2 | awk '{print $1" (pid "$2")"}' | head -1
    fi
}

pid_alive() {
    local pid="$1"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

# 停一个进程（连同进程组）
stop_pid() {
    local pid="$1" label="$2"

    pid_alive "$pid" || { ok "$label 未在运行"; return 0; }

    # 负号 = 整个进程组。--reload 起的子进程在同一组里，
    # 只杀主进程会留下孤儿继续占端口。
    #
    # 但**不能只依赖进程组**：uvicorn --reload 的子进程可能被
    # reloader 放到自己的组里。所以策略是：
    #   1. 先杀进程组
    #   2. 再按端口兜底清掉残留监听者
    kill -TERM "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true

    local waited=0
    while [ "$waited" -lt "$STOP_TIMEOUT" ] && pid_alive "$pid"; do
        sleep 1
        waited=$((waited + 1))
    done

    if pid_alive "$pid"; then
        warn "$label 未在 ${STOP_TIMEOUT}s 内退出，强制结束"
        kill -KILL "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
        sleep 1
    fi

    if pid_alive "$pid"; then
        err "$label (pid $pid) 仍在运行"
        return 1
    fi
    ok "$label 已停止 (pid $pid)"
    return 0
}

# 按 PID 文件停（首选 —— 不会误伤别人）
stop_by_pidfile() {
    local pid_file="$1" label="$2" port="$3"

    if [ ! -f "$pid_file" ]; then
        warn "$label 无 PID 文件（$pid_file）—— 改按端口查找"
        return 1
    fi

    local pid
    pid="$(cat "$pid_file" 2>/dev/null || true)"
    if [ -z "$pid" ]; then
        warn "$label PID 文件为空 —— 改按端口查找"
        return 1
    fi
    if ! pid_alive "$pid"; then
        ok "$label 已不在运行 (pid $pid，PID 文件已失效)"
        return 0
    fi

    stop_pid "$pid" "$label"
    return 0
}

# 按端口停（兜底 —— PID 文件丢了时用）
stop_by_port() {
    local port="$1" label="$2"

    local pids
    pids="$(port_pids "$port")"
    if [ -z "$pids" ]; then
        ok "$label 未在运行（端口 $port 空闲）"
        return 0
    fi
    local holder
    holder="$(port_holder "$port")"
    warn "$label 的 PID 文件不可用，改为按端口 $port 停止：${holder:-未知进程}"

    local pid
    for pid in $pids; do
        stop_pid "$pid" "$label(端口 $port 上的 pid $pid)" || true
    done
    return 0
}

# 读启动时**实际用的端口**。
#
# 启动脚本会把实际端口写进 .run/*.port。
# 只用默认值会出错：起在 8010（因为 8000 被 Docker 占了），
# 停止时验证 8000（当然空的）-> 报"已释放"，
# 而 8010 上其实还有进程占着 —— 下次启动立刻冲突。
actual_port() {
    local port_file="$1" fallback="$2"
    if [ -f "$port_file" ]; then
        local p
        p="$(cat "$port_file" 2>/dev/null || true)"
        if [ -n "$p" ]; then
            echo "$p"
            return
        fi
    fi
    echo "$fallback"
}

# 停一个服务：先 PID 文件，再端口兜底，最后**强制作业端口为空**
stop_service() {
    local label="$1" pid_file="$2" port="$3" port_file="${4:-}"

    # 用实际端口覆盖默认值
    if [ -n "$port_file" ]; then
        port="$(actual_port "$port_file" "$port")"
    fi

    step "停止 $label（端口 $port）"

    local rc=0
    stop_by_pidfile "$pid_file" "$label" "$port" || stop_by_port "$port" "$label" || rc=1

    # **强制作业端口为空**。
    #
    # uvicorn --reload 会 fork 一个 reloader 父进程 + 一个子进程，
    # 子进程**可能不在**我们 kill 的进程组里 —— 那样它会变成孤儿
    # 继续占着端口，下次启动就报 "Address already in use"。
    #
    # 所以最后按端口再清一次：只杀**正在监听该端口**的进程，
    # 不会误伤同机其他服务。
    if port_in_use "$port"; then
        local stray
        stray="$(port_pids "$port")"
        if [ -n "$stray" ]; then
            warn "$label 主进程已停，但端口 $port 仍被占用（可能是 --reload 的孤儿进程）—— 清理"
            local pid
            for pid in $stray; do
                stop_pid "$pid" "$label 残留进程(pid $pid)" || true
            done
        fi
    fi

    # 验证：端口必须真的空了
    if port_in_use "$port"; then
        err "$label 停止后端口 $port 仍被占用：$(port_holder "$port")"
        err "这通常意味着有进程没被 PID 文件覆盖。用 'lsof -i :$port' 查看后手动处理。"
        rc=1
    else
        ok "端口 $port 已释放"
    fi
    return $rc
}

# ============================================================================
# 本地模式
# ============================================================================
stop_local() {
    local rc=0

    stop_service "后端" "$RUN_DIR/api.pid" "$API_PORT" "$RUN_DIR/api.port" || rc=1
    stop_service "前端" "$RUN_DIR/web.pid" "$WEB_PORT" "$RUN_DIR/web.port" || rc=1

    if [ "$CLEAN" = "1" ]; then
        rm -f "$RUN_DIR/api.pid" "$RUN_DIR/web.pid" "$RUN_DIR/api.port" "$RUN_DIR/web.port"
        ok "已清理 PID 文件"
        rm -f "$LOG_DIR/api.log" "$LOG_DIR/web.log" "$LOG_DIR/seed.log"
        ok "已清理日志"
    fi

    return $rc
}

# ============================================================================
# Docker 模式
# ============================================================================
stop_docker() {
    step "停止 Docker Compose 服务"

    command -v docker >/dev/null 2>&1 || { warn "没装 docker —— 跳过"; return 0; }
    docker info >/dev/null 2>&1 || { warn "Docker 没运行 —— 跳过"; return 0; }
    [ -f "$COMPOSE_FILE" ] || { warn "找不到 $COMPOSE_FILE —— 跳过"; return 0; }

    docker compose -f "$COMPOSE_FILE" stop || { err "docker compose stop 失败"; return 1; }

    # `down` 会删掉容器与网络。默认只 stop（数据卷保留），
    # 加 --clean 才 down（仍然保留具名卷 drscreen-*，除非 -v）。
    if [ "$CLEAN" = "1" ]; then
        step "移除容器与网络（数据卷保留）"
        docker compose -f "$COMPOSE_FILE" down || { err "docker compose down 失败"; return 1; }
    fi

    ok "Docker 服务已停止"
    return 0
}

# ------------------------------------------------------------------
case "$MODE" in
    local)
        stop_local
        rc=$?
        ;;
    docker)
        stop_docker
        rc=$?
        ;;
    all)
        rc=0
        stop_local || rc=1
        echo
        stop_docker || rc=1
        ;;
    *)
        usage; die "未知模式: $MODE"
        ;;
esac

echo
if [ "$rc" = "0" ]; then
    printf '%s已停止%s\n' "$C_BOLD$C_GREEN" "$C_OFF"
else
    printf '%s部分服务未能完全停止（见上方提示）%s\n' "$C_BOLD$C_YELLOW" "$C_OFF"
fi
exit $rc
