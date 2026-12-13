.PHONY: help install dev seed knowledge test ci start start-docker stop stop-docker lint format api web check docker-build docker-up docker-down clean \
	weights datasets evaluate register promote registry \
	kb-validate kb-governance kb-due kb-snapshot kb-export rag-eval \
	langfuse-up langfuse-down langfuse-logs \
	prometheus-up prometheus-down \
	migrate migrate-status migrate-check migrate-new migrate-downgrade migrate-sql \
	vectors-status vectors-check vectors-sync vectors-prune test-vector-integration

PY := backend/.venv/bin/python

help: ## 显示可用命令
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

install: ## 安装后端依赖
	cd backend && python3 -m venv .venv && .venv/bin/pip install -U pip && .venv/bin/pip install -e ".[dev]"

dev: install knowledge seed ## 完整初始化（本地）

knowledge: ## 生成知识库语料
	cd backend && .venv/bin/python -m app.seed.knowledge_seed

seed: ## 迁移 schema + 写入种子数据
	cd backend && .venv/bin/python -m app.seed

test: ## 运行后端测试
	cd backend && .venv/bin/python -m pytest -q

ci: ## 跑全部 CI 守门条件（与 GitHub Actions 同一份）
	bash scripts/ci.sh

start: ## 启动本地服务（后端 8000 + 前端 5173）
	bash scripts/start.sh local

start-docker: ## 启动 Docker Compose 全套（生产/院内）
	bash scripts/start.sh docker

stop: ## 停止本地服务
	bash scripts/stop.sh local

stop-docker: ## 停止 Docker Compose 全套
	bash scripts/stop.sh docker

lint: ## 代码检查
	cd backend && .venv/bin/python -m ruff check app tests

format: ## 代码格式化
	cd backend && .venv/bin/python -m ruff format app tests

api: ## 启动后端（开发模式）
	cd backend && .venv/bin/uvicorn app.main:app --reload --port 8000

web: ## 启动前端
	cd frontend && npm run dev

check: ## 环境体检（AutoDL）
	python deploy/autodl_deploy.py check

# ---------- 模型注册与上线闸门（FR-10-04） ----------

weights: ## 校验权重清单（文件存在 + sha256 匹配）
	cd backend && .venv/bin/python -m app.registry weights

datasets: ## 校验注册数据集（划分泄漏 / 图像缺失 / 标签非法）
	cd backend && .venv/bin/python -m app.registry datasets

evaluate: ## 在数据集 test 划分上评测（make evaluate DS=<dataset>）
	cd backend && .venv/bin/python -m app.registry evaluate $(DS)

register: ## 注册模型 -> shadow（make register DS=<dataset> TASK=grade）
	cd backend && .venv/bin/python -m app.registry register $(DS) --task $(or $(TASK),grade)

promote: ## 通过闸门后上线（make promote NAME=... VERSION=... TASK=grade）
	cd backend && .venv/bin/python -m app.registry promote $(NAME) $(VERSION) $(TASK)

registry: weights datasets ## 查看权重与数据集的整体状态

# ---------- 知识库治理（FR-6-02 / FR-6-07） ----------

kb-validate: ## 校验知识语料与治理清单一致性（来源授权 / 元数据 / 复审日）
	cd backend && .venv/bin/python -m app.kb validate

kb-governance: ## 知识库治理现状（双人复核 / 元数据 / 来源）
	cd backend && .venv/bin/python -m app.kb governance

kb-due: ## 列出到期需复审的知识条目
	cd backend && .venv/bin/python -m app.kb due

kb-snapshot: ## 创建知识库版本快照（FR-6-07）
	cd backend && .venv/bin/python -m app.kb snapshot

kb-export: ## 导出当前索引为语料基线（make kb-export OUT=knowledge/entries.jsonl）
	cd backend && .venv/bin/python -m app.kb export --out $(or $(OUT),knowledge/entries.jsonl)

rag-eval: ## 用 RAGAS 评测当前 RAG（make rag-eval；需 pip install -e ".[eval]"）
	cd backend && DR_KB_ROOT=$${DR_KB_ROOT:-$(CURDIR)/knowledge} DR_STORAGE_ROOT=$${DR_STORAGE_ROOT:-$(CURDIR)/data} DR_DATABASE_URL=$${DR_DATABASE_URL:-sqlite:///$(CURDIR)/backend/drscreen-ragas.db} .venv/bin/python -m app.rag.eval_ragas $(ARGS)

langfuse-up: ## 启动自建 Langfuse（UI http://127.0.0.1:3100）
	docker compose -f deploy/docker-compose.langfuse.yml up -d

langfuse-down: ## 停止自建 Langfuse（保留数据卷）
	docker compose -f deploy/docker-compose.langfuse.yml down

langfuse-logs: ## 查看 Langfuse web 日志
	docker compose -f deploy/docker-compose.langfuse.yml logs -f langfuse-web

prometheus-up: ## 启动 Prometheus + Grafana（UI :9090 / :3000）
	docker compose -f deploy/docker-compose.yml up -d prometheus grafana

prometheus-down: ## 停止 Prometheus + Grafana
	docker compose -f deploy/docker-compose.yml stop prometheus grafana

# ---------- 数据库迁移（Alembic） ----------

migrate: ## 执行数据库迁移到 head（生产部署入口）
	cd backend && .venv/bin/python -m app.migrate upgrade

migrate-status: ## 查看当前 revision 与 head
	cd backend && .venv/bin/python -m app.migrate status

migrate-check: ## 检测 schema 漂移（模型 vs 迁移），CI 守门
	cd backend && .venv/bin/python -m app.migrate check

migrate-new: ## 改了模型后生成新迁移（make migrate-new MSG="add xxx"）
	cd backend && .venv/bin/python -m app.migrate revision -m "$(MSG)"

migrate-downgrade: ## 回退一级迁移（make migrate-downgrade）
	cd backend && .venv/bin/python -m app.migrate downgrade -1

migrate-sql: ## 离线生成 PostgreSQL DDL（人工审阅后再执行）
	cd backend && DR_DATABASE_URL="postgresql+psycopg://u:p@localhost/dr" .venv/bin/alembic upgrade head --sql

vectors-status: ## 查看向量存储实际生效的后端与健康状态
	cd backend && .venv/bin/python -m app.rag.vectors status

vectors-check: ## 校验向量存储就绪（未按配置跑则退出码 1）
	cd backend && .venv/bin/python -m app.rag.vectors check

vectors-sync: ## 把当前知识索引同步到向量库（幂等）
	cd backend && .venv/bin/python -m app.rag.vectors sync

vectors-prune: ## 同步并删除向量库里已不存在的条目
	cd backend && .venv/bin/python -m app.rag.vectors prune

test-vector-integration: ## 向量存储集成测试（需真实 pgvector，见 docs/DEPLOY.md §C2.6）
	cd backend && .venv/bin/python -m pytest tests/test_vector_store_integration.py -v

docker-build: ## 构建镜像
	docker compose -f deploy/docker-compose.yml build

docker-up: ## 启动全套服务
	docker compose -f deploy/docker-compose.yml up -d

docker-down: ## 停止服务
	docker compose -f deploy/docker-compose.yml down

clean: ## 清理构建产物
	find . -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
	rm -rf backend/.pytest_cache backend/drscreen.db frontend/dist