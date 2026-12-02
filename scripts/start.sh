#!/usr/bin/env bash
# ============================================================================
# 启动 DR-Screen 服务
#
# 用法
# ----------------------------------------------------------------------------
#     bash scripts/start.sh              # 本地开发模式（后端 + 前端）
#     bash scripts/start.sh docker       # Docker Compose 全套（生产/院内）
#     bash scripts/start.sh local --no-frontend
#
# 设计原则
# ----------------------------------------------------------------------------
# ## 1. 两种模式对应**两条不同的部署路径**
#
#   local  —— 本机 venv 跑 uvicorn + vite（开发/联调）
#   docker —— deploy/docker-compose.yml 全套（生产/院内，见 docs/DEPLOY.md §B）
#
# 两条路径的依赖、配置、启动顺序完全不同，所以**不合并**。
#
# ## 2. 启动**成功**的定义是「健康检查通过」，不是「进程起来了」
#
# 进程起来但 schema 落后、或者知识库是空的 —— 这两种情况
# 界面上都看不出来，但服务是**不能用的**。
# 所以启动后轮询 /api/v1/health，拿不到就明确报失败。
#
# ## 3. 端口冲突要**说清楚是谁占的**
#
# 「Address already in use」让人以为是自己的服务重复启动，
# 实际上可能是 Docker 里的 api 还开着。
# 所以冲突时报出**占用进程**与**占用者**。
#
# ## 4. 本地模式必须处理 Docker 遗留的 .env
#
# .env 常常是为容器写的（DR_DATABASE_URL 指向 postgres:5432、
# DR_STORAGE_ROOT=/app/data）。这些值在本机**不可用**
# （/app 在 macOS 上是只读挂载点），
# 照抄会得到一个莫名其妙的 "Read-only file system: '/app'"。
# 所以本地模式检测到容器内部值时**换成本地可用值并明确告知**。
# ============================================================================

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND_DIR="$REPO_ROOT/backend"
FRONTEND_DIR="$REPO_ROOT/frontend"
RUN_DIR="$REPO_ROOT/.run"
LOG_DIR="$REPO_ROOT/logs"

COMPOSE_FILE="$REPO_ROOT/deploy/docker-compose.yml"

API_HOST="${DR_START_HOST:-127.0.0.1}"
API_PORT="${DR_START_API_PORT:-8000}"
WEB_PORT="${DR_START_WEB_PORT:-5173}"
HEALTH_TIMEOUT="${DR_START_HEALTH_TIMEOUT:-90}"

MODE="local"
WITH_FRONTEND=1
WITH_BACKEND=1

# ------------------------------------------------------------------
# 输出
# ------------------------------------------------------------------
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
用法: bash scripts/start.sh [local|docker] [选项]

选项:
  --no-frontend      本地模式下不启动前端（只起后端）
  --no-backend       本地模式下不启动后端（只起前端）
  -h, --help         显示本帮助

示例:
  bash scripts/start.sh                    # 本地开发（后端 8000 + 前端 5173）
  bash scripts/start.sh --no-frontend      # 只起后端
  bash scripts/start.sh docker             # Docker Compose 全套
EOF
}

# ------------------------------------------------------------------
# 参数解析
# ------------------------------------------------------------------
while [ $# -gt 0 ]; do
    case "$1" in
        local|docker) MODE="$1"; shift ;;
        --no-frontend) WITH_FRONTEND=0; shift ;;
        --no-backend)  WITH_BACKEND=0; shift ;;
        -h|--help)     usage; exit 0 ;;
        *)             usage; die "未知参数: $1" ;;
    esac
done

mkdir -p "$RUN_DIR" "$LOG_DIR"

# ------------------------------------------------------------------
# 通用工具
# ------------------------------------------------------------------

# 端口是否被占用（**同时查 IPv4 与 IPv6**）
#
# 只查 IPv4 会漏 —— Vite 默认绑 `localhost`，
# 在 macOS 上解析成 IPv6 `::1`（见 lsof 的 `TCP [::1]:5174`），
# 于是 `nc -z 127.0.0.1` 说"端口空闲"，而实际有人在监听。
# 结果是：脚本以为前端没起来，其实它早就 ready 了。
#
# 同理，打印给用户的地址也用 `localhost` 而不是 `127.0.0.1` ——
# 前者 IPv4/IPv6 都能到，后者只到 IPv4。
port_in_use() {
    local port="$1"
    nc -z 127.0.0.1 "$port" >/dev/null 2>&1 && return 0
    nc -z ::1 "$port" >/dev/null 2>&1 && return 0
    return 1
}

# 端口占用者描述（用于冲突报错）
port_holder() {
    local port="$1"
    if command -v lsof >/dev/null 2>&1; then
        lsof -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null | tail -n +2 | awk '{print $1" (pid "$2")"}' | head -1
    fi
}

assert_port_free() {
    local port="$1" what="$2"
    if port_in_use "$port"; then
        local holder
        holder="$(port_holder "$port")"
        err "$what 需要端口 $port，但该端口已被占用"
        [ -n "$holder" ] && err "占用者: $holder"
        echo
        err "常见原因：Docker 里的服务还开着。处理方式："
        err "  bash scripts/stop.sh docker    # 停掉 Docker 全套"
        err "  bash scripts/stop.sh local     # 停掉本地进程"
        exit 1
    fi
}

# 读 .env（不覆盖已有环境变量 —— 环境变量优先级更高）
load_dotenv() {
    local env_file="$REPO_ROOT/.env"
    [ -f "$env_file" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            ''|\#*) continue ;;
        esac
        local key value
        key="${line%%=*}"
        value="${line#*=}"
        # 去掉可能存在的引号
        value="${value%\"}"; value="${value#\"}"
        value="${value%\'}"; value="${value#\'}"
        # 已存在的环境变量优先，不覆盖
        if [ -z "${!key:-}" ]; then
            export "$key=$value"
        fi
    done < "$env_file"
}

# 等待 HTTP 健康检查通过
wait_health() {
    local url="$1" timeout="$2" label="$3"
    local waited=0
    printf '    等待 %s ' "$label"
    while [ "$waited" -lt "$timeout" ]; do
        if curl -fsS --max-time 3 "$url" >/dev/null 2>&1; then
            printf '\n'
            return 0
        fi
        printf '.'
        sleep 2
        waited=$((waited + 2))
    done
    printf '\n'
    return 1
}

# PID 文件里的进程是否还活着
pid_alive() {
    local pid_file="$1"
    [ -f "$pid_file" ] || return 1
    local pid
    pid="$(cat "$pid_file" 2>/dev/null || true)"
    [ -n "$pid" ] || return 1
    kill -0 "$pid" 2>/dev/null
}

# ============================================================================
# 本地模式
# ============================================================================
start_local() {
    load_dotenv

    # ---- 修正容器遗留的 .env 值 ----------------------------------
    # 这些值在容器里是对的，在本机是错的。
    # 照抄会得到 "Read-only file system: '/app'" 这类看不懂的错。
    local fixed=""
    case "${DR_STORAGE_ROOT:-}" in
        /app/*)
            export DR_STORAGE_ROOT="$REPO_ROOT/data"
            fixed="$fixed DR_STORAGE_ROOT"
            ;;
    esac
    case "${DR_DATABASE_URL:-}" in
        *@postgres:*|*@db:*|*@127.0.0.1:5432*)
            export DR_DATABASE_URL="sqlite:///$REPO_ROOT/backend/drscreen.db"
            fixed="$fixed DR_DATABASE_URL"
            ;;
    esac
    if [ -n "$fixed" ]; then
        warn ".env 里是**容器内部**的值（postgres 主机名 / /app 路径），本机不可用 —— 已改用本地值："
        echo "      DR_DATABASE_URL=$DR_DATABASE_URL"
        echo "      DR_STORAGE_ROOT=$DR_STORAGE_ROOT"
        echo "      （如需连真实 PG，请自己 export 后再运行本脚本；环境变量优先级高于 .env）"
    fi

    local py="$BACKEND_DIR/.venv/bin/python"

    # ---- 后端 ----------------------------------------------------
    if [ "$WITH_BACKEND" = "1" ]; then
        step "启动后端"

        if [ ! -x "$py" ]; then
            die "找不到后端虚拟环境（$py）。先执行: make install"
        fi

        assert_port_free "$API_PORT" "后端"

        # 迁移先跑 —— 把 schema 问题暴露在「启动」这一步，
        # 而不是让服务起来了却在第一次请求时炸。
        step "  应用数据库迁移"
        ( cd "$BACKEND_DIR" && "$py" -m app.migrate upgrade ) || die "数据库迁移失败"
        ok "schema 已到 head"

        # 种子数据 —— 机构、用户、模型登记。
        #
        # `app.seed` 是**幂等**的（按 username / code 查了再插），
        # 所以每次启动都跑是安全的。
        #
        # 为什么必须做：空库上服务能起来、健康检查也全绿，
        # 但**一个用户都没有** —— 登录永远失败，
        # 界面上表现为"用户名或密码错误"，很容易误判成密码记错了。
        step "  写入种子数据"
        if ( cd "$BACKEND_DIR" && "$py" -m app.seed ) > "$LOG_DIR/seed.log" 2>&1; then
            ok "种子数据就绪"
        else
            warn "种子数据写入失败 —— 服务仍会启动，但可能无法登录"
            warn "看日志: $LOG_DIR/seed.log"
        fi

        # 知识库语料（检索要用；没有只是检索为空，功能不缺失）
        if [ ! -f "$REPO_ROOT/knowledge/entries.jsonl" ]; then
            warn "knowledge/entries.jsonl 不存在 —— 生成中（检索会退化为空结果）"
            ( cd "$BACKEND_DIR" && "$py" -m app.seed.knowledge_seed ) || warn "语料生成失败，可稍后手动执行 make knowledge"
        fi

        step "  拉起 uvicorn"
        # 用 `exec` 让子进程**取代**子 shell —— 这样 $! 拿到的就是
        # uvicorn 自己的 PID，而不是中间那个 shell 的。
        #
        # 之前写成 `( cd X && nohup Y & echo $! > f )`，$! 记的是
        # 子 shell 的 PID —— 停服务时会去杀一个已经退出的 shell，
        # 而真正的 uvicorn 变成孤儿继续占端口。
        #
        # stdout/stderr 全部重定向到日志、stdin 接 /dev/null：
        # 否则后台进程会**持有脚本的 stdout 管道**，
        # 于是 `bash scripts/start.sh | tail` 这类用法会**永远卡住**
        # （管道等不到 EOF）。
        ( cd "$BACKEND_DIR" && exec nohup "$py" -m uvicorn app.main:app \
            --host "$API_HOST" --port "$API_PORT" --reload \
            > "$LOG_DIR/api.log" 2>&1 < /dev/null ) &
        echo $! > "$RUN_DIR/api.pid"
        # **记下实际端口** —— 停止脚本要靠它验证端口真的空了。
        # 只用默认值会出错：起在 8010（因为 8000 被 Docker 占了），
        # 停止时验证 8000（当然空的）-> 报"已释放"，
        # 而 8010 上其实还有孤儿进程占着。
        echo "$API_PORT" > "$RUN_DIR/api.port"
        ok "PID $(cat "$RUN_DIR/api.pid")  端口 $API_PORT  日志 $LOG_DIR/api.log"

        step "  健康检查"
        if wait_health "http://$API_HOST:$API_PORT/api/v1/health" "$HEALTH_TIMEOUT" "API"; then
            ok "API 就绪 -> http://$API_HOST:$API_PORT/docs"
        else
            err "API 健康检查超时（${HEALTH_TIMEOUT}s）。最后 30 行日志："
            tail -n 30 "$LOG_DIR/api.log" >&2 2>/dev/null || true
            err "排查后用 bash scripts/stop.sh local 清理，再重试"
            exit 1
        fi

        # **数据库要真的通** —— 健康检查返回 200 只说明进程活着。
        #
        # `/health` 里 db 字段可能是 `error: ...`（进程在，但连不上库），
        # 此时 status 是 "degraded"。只看 HTTP 200 会把
        # "服务起来了但完全不能用"当成启动成功。
        step "  校验数据库连接"
        local db_state
        db_state="$(curl -fsS --max-time 5 "http://$API_HOST:$API_PORT/api/v1/health" 2>/dev/null \
            | grep -o '"db":"[^"]*"' | head -1 | cut -d'"' -f4)"
        case "$db_state" in
            ok|unknown|"")
                ok "数据库连接正常（db=${db_state:-unknown}）"
                ;;
            *)
                warn "数据库不可用：db=$db_state"
                warn "健康检查仍是 degraded —— 服务能起但写操作会失败"
                warn "看日志: tail -30 $LOG_DIR/api.log"
                ;;
        esac
    fi

    # ---- 前端 ----------------------------------------------------
    if [ "$WITH_FRONTEND" = "1" ]; then
        step "启动前端"

        if [ ! -d "$FRONTEND_DIR/node_modules" ]; then
            die "前端依赖未安装。先执行: cd frontend && npm install"
        fi

        assert_port_free "$WEB_PORT" "前端"

        # Vite 的代理目标**必须**跟着 API 端口走。
        #
        # `frontend/vite.config.ts` 里默认是 `http://127.0.0.1:8000`，
        # 而 vite.config.ts 是**构建期**读的 —— 运行时改 env 没用，
        # 只能在启动前把 `VITE_API_TARGET` 塞进环境。
        #
        # 不设的话：API 起在 8010（因为 8000 被 Docker 占了），
        # 前端页面能开，但**所有 /api 请求都 502** ——
        # 界面上表现为"登录一直转圈"，很容易误判成后端挂了。
        export VITE_API_TARGET="http://127.0.0.1:$API_PORT"
        ( cd "$FRONTEND_DIR" && exec nohup npm run dev -- --port "$WEB_PORT" \
            > "$LOG_DIR/web.log" 2>&1 < /dev/null ) &
        echo $! > "$RUN_DIR/web.pid"
        echo "$WEB_PORT" > "$RUN_DIR/web.port"
        ok "PID $(cat "$RUN_DIR/web.pid")  端口 $WEB_PORT  日志 $LOG_DIR/web.log"
        ok "前端代理目标 VITE_API_TARGET=$VITE_API_TARGET"

        step "  等待 Vite"
        local waited=0
        while [ "$waited" -lt 60 ]; do
            if port_in_use "$WEB_PORT"; then
                ok "前端就绪 -> http://localhost:$WEB_PORT"
                break
            fi
            sleep 1
            waited=$((waited + 1))
        done
        if [ "$waited" -ge 60 ]; then
            err "前端 60s 内没起来。最后 30 行日志："
            tail -n 30 "$LOG_DIR/web.log" >&2 2>/dev/null || true
            exit 1
        fi

        # **验证代理真的通了** —— 只看端口开着不够。
        #
        # 代理目标配错时（API 端口不是 8000），
        # 前端页面照常打开，但所有 /api 请求都 502 ——
        # 界面上表现为"登录一直转圈"，很容易误判成后端挂了。
        if [ "$WITH_BACKEND" = "1" ]; then
            step "  验证前端 -> API 代理"
            local proxy_ok=0
            local tried=0
            while [ "$tried" -lt 10 ]; do
                if curl -fsS --max-time 3 \
                    "http://localhost:$WEB_PORT/api/v1/health" >/dev/null 2>&1; then
                    proxy_ok=1
                    break
                fi
                sleep 1
                tried=$((tried + 1))
            done
            if [ "$proxy_ok" = "1" ]; then
                ok "代理正常（/api/v1/health 通过前端可达）"
            else
                err "前端起来了，但代理到 API 不通"
                err "  前端 -> http://127.0.0.1:$API_PORT/api/v1/health 不通"
                err "  常见原因：API 端口与 VITE_API_TARGET 不一致"
                err "  看日志: tail -30 $LOG_DIR/web.log"
                exit 1
            fi
        fi
    fi

    echo
    printf '%s本地服务已启动%s\n' "$C_BOLD$C_GREEN" "$C_OFF"
    echo "  API 文档   http://$API_HOST:$API_PORT/docs"
    [ "$WITH_FRONTEND" = "1" ] && echo "  前端界面   http://localhost:$WEB_PORT"
    echo "  停止       bash scripts/stop.sh local"
    echo
}

# ============================================================================
# Docker 模式
# ============================================================================
start_docker() {
    step "启动 Docker Compose 全套"

    command -v docker >/dev/null 2>&1 || die "没装 docker"
    docker info >/dev/null 2>&1 || die "Docker 没运行（docker info 失败）"
    [ -f "$COMPOSE_FILE" ] || die "找不到 $COMPOSE_FILE"

    # .env 是 compose 的 env_file 来源 —— 缺了就用示例占位，
    # 否则 compose 直接报错，连"缺什么配置"都看不到。
    if [ ! -f "$REPO_ROOT/.env" ]; then
        warn ".env 不存在 —— 用 .env.example 临时占位（生产请先 cp .env.example .env 并改密钥）"
        cp "$REPO_ROOT/.env.example" "$REPO_ROOT/.env"
    fi

    docker compose -f "$COMPOSE_FILE" up -d --build || {
        err "docker compose up 失败"
        echo
        err "常见原因与排查："
        err "  1) 镜像拉不下来（网络受限 / 需要登录）"
        err "     docker compose -f $COMPOSE_FILE pull   # 单独试拉，看是哪个镜像失败"
        err "  2) 宿主机端口被占用"
        err "     lsof -i :8000 -i :80 -i :3000"
        err "  3) .env 缺失或配置不对 —— compose 会直接报错"
        err "     ls -la $REPO_ROOT/.env"
        echo
        err "服务状态："
        docker compose -f "$COMPOSE_FILE" ps >&2 2>/dev/null || true
        err "看日志: docker compose -f $COMPOSE_FILE logs --tail=50 api"
        exit 1
    }

    step "等待服务就绪"
    local waited=0
    while [ "$waited" -lt "$HEALTH_TIMEOUT" ]; do
        if curl -fsS --max-time 3 "http://127.0.0.1:$API_PORT/api/v1/health" >/dev/null 2>&1; then
            ok "API 就绪 -> http://127.0.0.1:$API_PORT/docs"
            break
        fi
        sleep 2
        waited=$((waited + 2))
    done
    if [ "$waited" -ge "$HEALTH_TIMEOUT" ]; then
        err "API 在 ${HEALTH_TIMEOUT}s 内没就绪。服务状态："
        docker compose -f "$COMPOSE_FILE" ps >&2
        err "看日志: docker compose -f $COMPOSE_FILE logs --tail=50 api"
        exit 1
    fi

    echo
    printf '%sDocker 服务已启动%s\n' "$C_BOLD$C_GREEN" "$C_OFF"
    echo "  前端        http://127.0.0.1/"
    echo "  API 文档    http://127.0.0.1:$API_PORT/docs"
    echo "  MinIO       http://127.0.0.1:9001"
    echo "  Grafana     http://127.0.0.1:3000"
    echo "  停止        bash scripts/stop.sh docker"
    echo
}

# ------------------------------------------------------------------
case "$MODE" in
    local)  start_local ;;
    docker) start_docker ;;
    *)      usage; die "未知模式: $MODE" ;;
esac
