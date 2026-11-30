# DR-Screen Backend

糖尿病视网膜病变 AI 筛查分级系统 · 后端服务。

完整说明见仓库根目录的 [README](../README.md)。

## 快速开始

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python -m app.seed.knowledge_seed
python -m app.seed          # 迁移 schema + 种子数据
uvicorn app.main:app --reload --port 8000
```

## 数据库迁移（Alembic）

schema 由 Alembic 独占管理，**不使用 `Base.metadata.create_all`**。

```bash
python -m app.migrate status      # 当前 revision / head
python -m app.migrate upgrade      # 升到 head
python -m app.migrate check        # 漂移检测（CI 守门，漂移时退出码 1）
python -m app.migrate revision -m "add xxx"   # 改了模型后生成迁移
```

启动模式由 `DR_AUTO_MIGRATE` 决定：`off`（只校验，生产推荐）/ `auto`（自动升级，默认）/
`always`（无条件升级）。

详见 `docs/ARCHITECTURE.md` §11 与 `docs/DEPLOY.md` §C。

## 向量存储（pgvector / Milvus）

知识库的向量检索后端可插拔。默认 `memory`（进程内，零依赖）。

```bash
python -m app.rag.vectors status   # 实际生效的后端 + 健康
python -m app.rag.vectors check    # 就绪校验（未按配置跑则退出码 1）
python -m app.rag.vectors sync     # 把当前索引同步到向量库（幂等）
python -m app.rag.vectors prune    # 同步并删除库里多余的条目
```

配置 `DR_VECTOR_STORE=pgvector|milvus` 切换。**后端不可用时自动降级到
memory，检索仍然工作**，但 `status` 会显示 `effective_backend: memory`
与 `degraded=true` —— 不能让运维以为向量库在正常跑。

> **过滤的权威始终在 Python 侧。** 向量库侧的下推条件只是性能优化，
> 返回结果仍会被再过滤一次 —— 下推写错只会漏召回，不会泄露过期条目。
> 详见 `docs/ARCHITECTURE.md` §12 与 `docs/DEPLOY.md` §C2。

## 可选依赖组

| 组 | 内容 | 缺失时的行为 |
|---|---|---|
| `ai` | torch / ultralytics / onnxruntime-gpu | 检测与分级降级为确定性启发式实现，链路与界面不变 |
| `rag` | sentence-transformers / FlagEmbedding | 向量化降级为内置 TF-IDF，召回下降 |
| `llm` | openai | 报告生成降级为模板引擎，引用与结构完整 |
| `obs` | prometheus-client | `/metrics` 返回 JSON 而非 Prometheus 格式 |
| `dev` | pytest / ruff / mypy / alembic | — |

全部安装：`pip install -e ".[all]"`
