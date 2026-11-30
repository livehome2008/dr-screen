#!/usr/bin/env bash
# 容器启动入口：先做数据库迁移，再拉起应用。
#
# 为什么迁移放在这里而不是构建期：
#   - 镜像构建时没有真实数据库，迁移无法执行；
#   - schema 变更必须对着**目标库**执行，否则等于建了一份用不上的影子库；
#   - 构建期跑迁移会让"构建成功"与"能上线"混为一谈。
#
# 为什么迁移失败要让容器失败：
#   schema 与代码不匹配时，应用能启动但会在运行期报错（甚至写出脏数据）。
#   让它启动失败，由编排系统拉起旧镜像或告警，比静默跑错要好。
set -euo pipefail

cd /app/backend

echo "[entrypoint] 等待数据库就绪 ..."
python - <<'PY'
import os
import sys
import time

from sqlalchemy import create_engine, text

url = os.environ.get("DR_DATABASE_URL", "")
if not url:
    print("[entrypoint] 未设置 DR_DATABASE_URL，跳过等待")
    sys.exit(0)

# SQLite 是本地文件，无需等待
if url.startswith("sqlite"):
    sys.exit(0)

deadline = time.time() + 120
last_err = None
while time.time() < deadline:
    try:
        engine = create_engine(url, pool_pre_ping=True)
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        print("[entrypoint] 数据库已就绪")
        sys.exit(0)
    except Exception as exc:  # noqa: BLE001
        last_err = exc
        time.sleep(2)

print(f"[entrypoint] 等待数据库超时: {last_err}", file=sys.stderr)
sys.exit(1)
PY

echo "[entrypoint] 执行数据库迁移 ..."
python -m app.migrate upgrade

echo "[entrypoint] 校验 schema 无漂移 ..."
python -m app.migrate check

echo "[entrypoint] 启动应用: $*"
exec "$@"
