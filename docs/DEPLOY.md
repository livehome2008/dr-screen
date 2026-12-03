# 部署指南

面向两种目标环境：

- **A. AutoDL GPU 机器**（临时实例，SSH + 端口映射）
- **B. 医院院内私有化服务器**（Docker Compose，长期运行）

---

## 0. 先做环境体检

在目标机器上执行：

```bash
git clone <your-repo> dr_screen && cd dr_screen
python3 deploy/autodl_deploy.py check
```

输出示例：

```json
{
  "python": {"version": "3.10.13", "executable": "/usr/bin/python3"},
  "gpu": {"available": true, "devices": ["Tesla T4, 15360MiB, 470.57.02"]},
  "disk": {"free_gb": 92.4, "total_gb": 100.0},
  "packages": {"fastapi": true, "torch": false, "ultralytics": false, ...},
  "recommend": ["未安装 torch。若要在本机训练或导出模型请安装 ai extra；..."],
  "ports": {"8000": "free", "8001": "free", "11112": "free"}
}
```

`recommend` 数组是针对当前环境生成的具体建议，不是通用文案。

---

## A. AutoDL 路径

### A.1 环境准备

AutoDL 实例通常已预装 Miniconda / PyTorch / CUDA。请确认：

```bash
nvidia-smi          # 有 GPU
python3 --version   # >= 3.10
df -h               # 建议剩余 >= 50GB（模型权重 + 数据集 + 索引）
```

### A.2 安装

```bash
python deploy/autodl_deploy.py prepare
```

该命令会：

1. 创建 `backend/.venv`
2. `pip install -e "backend[dev]"`
3. 生成 `knowledge/entries.jsonl`
4. 建表 + 写入种子用户/机构/模型版本登记

如果 pip 慢，可加镜像：

```bash
PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ python deploy/autodl_deploy.py prepare
```

### A.3 配置

```bash
cp .env.example .env
```

必须改的项：

| 变量 | 建议 |
|---|---|
| `DR_SECRET_KEY` | `python -c "import secrets;print(secrets.token_urlsafe(48))"` |
| `DR_DATABASE_URL` | 用 PostgreSQL：`postgresql+psycopg://user:pass@127.0.0.1:5432/dr_screen` |
| `DR_STORAGE_ROOT` | 指向大容量数据盘，例如 `/root/autodl-tmp/dr_data` |
| `DR_MODEL_DIR` | 模型权重目录，默认 `./models` |

### A.4 启用深度模型（可选但推荐）

把权重放到：

```
models/detector/yolov8x_dr.pt
models/grade/convnext_b_dr_grade.onnx
models/segment/segformer_b3_dr.onnx
```

**并必须在 `models/manifest.json` 中登记**（含 sha256）才会被加载：

```bash
shasum -a 256 models/detector/yolov8x_dr.pt
```

```json
{
  "weights": [
    {
      "task": "detect",
      "name": "dr_detector",
      "version": "v0.1.0",
      "path": "detector/yolov8x_dr.pt",
      "framework": "ultralytics",
      "sha256": "<上一步的输出>",
      "class_map": { "0": "MA", "1": "HE", "2": "EX", "3": "SE", "4": "IRMA", "5": "NV" }
    }
  ]
}
```

同时安装依赖：

```bash
pip install torch torchvision ultralytics onnxruntime-gpu sentence-transformers
```

启动后校验：

```bash
python -m app.registry weights
```

`usable_tasks` 里出现 `detect` 才说明权重可用。`/api/v1/health` 的 `engines` 字段会显示
`yolov8x` / `convnext_b` 而非 `heuristic`。

> **权重就绪 ≠ 能跑**：若 torch / ultralytics / onnxruntime 没装，或 sha256 校验失败，
> 引擎会如实报 `heuristic`，`model_version` 报 `heuristic-fallback`。
> 这是刻意的 —— 审计记录不该看起来像用了真模型。

### A.4.1 注册与上线（把模型变成"可注册产品"）

深度模型跑起来只是第一步。**上线前必须在注册数据集上评测并通过闸门**：

```bash
# 1. 准备注册数据集并登记到 datasets/manifest.json
python -m app.registry datasets          # 校验：划分泄漏 / 图像缺失 / 标签非法

# 2. 评测（走真实推理链路）
python -m app.registry evaluate <dataset>

# 3. 注册 -> shadow
python -m app.registry register <dataset> --task grade

# 4. 过闸门才允许上线
python -m app.registry promote dr_grade v1.0.0 grade
```

闸门不通过会被拒绝，并明确告诉你缺什么（QWK / 灵敏度 / 特异度 / ECE / 数据集规模）。
详见 [`docs/ARCHITECTURE.md §9`](ARCHITECTURE.md#9-模型注册与上线闸门fr-10-04)。

### A.5 启动

```bash
python deploy/autodl_deploy.py serve --host 0.0.0.0 --port 8000
```

AutoDL 的 6006 端口映射到本机 6006，因此在 AutoDL 控制台把 **6006 → 8000** 做自定义端口映射，
然后浏览器访问 `http://localhost:6006/docs`。

后台常驻：

```bash
nohup python deploy/autodl_deploy.py serve --port 8000 > logs/api.log 2>&1 &
```

> 也可以用统一脚本（走的是本地模式，不会碰 Docker）：
> ```bash
> bash scripts/start.sh local --no-frontend
> bash scripts/stop.sh local
> ```
> 脚本会先跑迁移再拉起服务，并**等健康检查通过**才返回 ——
> 比 `nohup ... &` 多一层"起没起来"的确认。

### A.6 启动本地 LLM（可选，RAG 生成质量）

```bash
# vLLM
pip install vllm
python -m vllm.entrypoints.openai.api_server \
  --model Qwen/Qwen2.5-32B-Instruct-AWQ \
  --port 8001 --max-model-len 16384
```

然后 `.env` 中 `DR_LLM_BASE_URL=http://127.0.0.1:8001/v1`。

**不启动 LLM 也能用**：RAG 会自动降级为模板引擎输出（`generator: template`），
报告仍然完整、引用仍然绑定，只是行文不如 LLM 灵活。

### A.7 性能与容量

| 场景 | 配置 | 预期 |
|---|---|---|
| 演示 / 联调 | CPU + 回退引擎 | 单例推理 ~1-3s，功能完整 |
| 小规模试点（<50 张/天） | T4 + 深度模型 | 单例推理 <3s，满足 PRD 指标 |
| 中规模（<500 张/天） | RTX 3090/4090 | 单例推理 <1s |

大模型 32B 需要 ≥ 24GB 显存；7B 量化版需 ≥ 12GB。显存不足时可把分级模型保持 ONNX(CPU)，
仅 LLM 用 GPU。

### A.8 数据持久化

AutoDL 实例关机后系统盘可能保留，但 `/root/autodl-tmp` 才是临时盘。
务必把 `DR_STORAGE_ROOT` 指向 OSS 挂载或定期备份：

```bash
tar czf dr_backup_$(date +%F).tar.gz data/ knowledge/ .env
```

---

## B. 医院私有化路径（Docker Compose）

### B.1 前置

- Docker 24+ / Docker Compose v2
- 4 核 16GB 起，推荐 8 核 32GB + 独立 GPU
- 院内网需开放：80 (前端)、8000 (API)、11112 (DICOM SCP)

### B.2 部署

```bash
cp .env.example .env
# 必改：DR_SECRET_KEY、postgres 密码、DR_HL7_FACILITY
bash scripts/start.sh docker    # 或 make start-docker
```

等价于 `docker compose -f deploy/docker-compose.yml up -d --build`，
但额外会**等健康检查通过**再返回，并打印各服务地址。

服务状态与日志：

```bash
docker compose -f deploy/docker-compose.yml ps
docker compose -f deploy/docker-compose.yml logs --tail=50 api
```

停止：

```bash
bash scripts/stop.sh docker     # 或 make stop-docker
# 加 --clean 会连容器与网络一起移除（具名数据卷仍保留）
bash scripts/stop.sh docker --clean
```

访问：

| 服务 | 地址 |
|---|---|
| 前端 | `http://<host>/` |
| API 文档 | `http://<host>:8000/docs` |
| MinIO 控制台 | `http://<host>:9001` |
| Grafana | `http://<host>:3000` |

### B.3 安全加固清单

- [ ] `DR_SECRET_KEY` 已替换为随机值
- [ ] PostgreSQL 密码已修改，且**不暴露** 5432 端口到院内网
- [ ] MinIO 默认密码已修改
- [ ] Grafana 默认密码已修改
- [ ] TLS 终止在 Nginx 或前置网关
- [ ] 患者侧接口（`/ask` audience=patient）不暴露给公网
- [ ] `DR_ENV=hospital`，关闭 `DR_DEBUG`
- [ ] 审计日志归档策略已配置（留存 ≥ 3 年）
- [ ] **`DR_CORS_ALLOW_ORIGINS` 已改为院内前端实际域名**

  默认值只放行本机前端（`http://localhost:5173`、`http://127.0.0.1:5173`、
  `http://localhost`）。多个前端用逗号分隔：

  ```bash
  DR_CORS_ALLOW_ORIGINS=https://dr.hospital.local,https://dr2.hospital.local
  ```

  **不要配成 `*`**。配合 `allow_credentials=True` 时，
  任意网站的 JS 都能带着用户凭据调我们的 API ——
  实测过 `allow_origins=["*"]` 的行为：任意 Origin 都会拿到
  `access-control-allow-origin: <该 Origin>` 与
  `access-control-allow-credentials: true`，即凭据完全放开。

  配成 `*` 时服务**会打警告日志**（`cors_wildcard_enabled`），
  但不会阻止你 —— 这是有意的，避免配置静默生效。

### B.4 模型加载

把权重目录挂进容器：

```yaml
volumes:
  - ./models:/app/models:ro
```

并安装 GPU 版依赖（修改 `deploy/Dockerfile` 增加 `pip install ... onnxruntime-gpu`）。

---

## C. 数据库迁移

schema 由 **Alembic 独占管理**（基线脚本已生成，见 `docs/ARCHITECTURE.md` §11）。
不再使用 `Base.metadata.create_all` —— 它会静默建出迁移里没有的表，
让 `autogenerate` 再也检测不到漂移，迁移基线从此失真。

### 执行迁移

```bash
cd backend

# 升到最新（生产部署入口）
python -m app.migrate upgrade
# 或
make migrate

# 查看当前版本
python -m app.migrate status

# 部署前校验：模型与迁移是否已脱节（漂移时退出码 1）
python -m app.migrate check
```

### 改了数据库模型之后

```bash
# 1. 改 app/models/entities.py
# 2. 生成迁移
python -m app.migrate revision -m "add xxx to exam_orders"
#    或：make migrate-new MSG="add xxx to exam_orders"
# 3. 人工审阅生成的脚本（autogenerate 不知道数据该怎么转）
# 4. 本地验证
python -m app.migrate upgrade head
python -m app.migrate check        # 必须无漂移
```

> **务必审阅 autogenerate 的产物。** 它只能处理结构变更；
> 涉及数据转换（如枚举映射、拆列并回填）必须手写迁移逻辑。

### 启动模式（`DR_AUTO_MIGRATE`）

| 取值 | 行为 | 适用 |
|---|---|---|
| `off` | 只校验，schema 落后则**启动失败** | **生产 / 多副本（推荐）** |
| `auto` | 自动 `upgrade head` | 本地、单副本 AutoDL（默认） |
| `always` | 无条件升级 | 容器的一次性迁移任务 |

**生产多副本务必设 `off`**：多个副本同时自动迁移会争抢 DDL 锁。
`deploy/docker-compose.yml` 已把迁移拆成独立的 `migrate` 服务，
`api` 服务只校验不修改。

### 容器部署

迁移在 `deploy/entrypoint.sh` 中自动执行：等数据库就绪 → 迁移 → 复检漂移 → 起服务。
**迁移失败会让容器启动失败**（`set -euo pipefail`）——
带着错误 schema 跑起来比起不来危险得多。

### 离线生成 DDL（人工审阅后执行）

```bash
make migrate-sql
# 等价于：
DR_DATABASE_URL="postgresql+psycopg://u:p@localhost/dr" alembic upgrade head --sql
```

用于 DBA 审批流程：先看 DDL，再决定何时执行。

### 回退

```bash
python -m app.migrate downgrade -1   # 回退一级
python -m app.migrate downgrade base # 全部回退（会删表，仅限开发环境）
```

基线的 `downgrade` 是完整的（逐表 drop + 逐索引 drop），往返测试
`test_migration_round_trip_upgrade_downgrade` 固化了这一点。

---

## C2. 向量存储部署

知识库的向量检索后端可插拔（见 `docs/ARCHITECTURE.md` §12）。
默认 `memory`（进程内，零依赖），单副本、万级以内够用。

### C2.1 检查当前状态

```bash
cd backend
python -m app.rag.vectors status   # 实际生效的后端 + 健康
python -m app.rag.vectors check    # 就绪校验（未按配置跑则退出码非 0）
```

`status` 会同时给出 `configured_backend`（配了什么）与
`effective_backend`（实际在跑什么）。两者不一致时 `degraded=true` ——
**检索仍然工作**（退回内存实现），但说明向量库没接上。

HTTP 侧同样的信息：

```bash
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/kb/vector-store
```

### C2.2 pgvector（与业务同库，推荐）

```bash
# 1. 数据库装扩展
psql -c "CREATE EXTENSION IF NOT EXISTS vector;"

# 2. 配置
export DR_VECTOR_STORE=pgvector
export DR_VECTOR_DIM=1024     # 必须与 embedding 模型一致（bge-m3 = 1024）

# 3. 迁移（会建 kb_vector_entries 表 + HNSW 索引）
python -m app.migrate upgrade head

# 4. 校验
python -m app.rag.vectors check
python -m app.rag.vectors sync     # 把当前知识库灌进去
```

> **pgvector 后端走原生 SQL**（`CAST(:vec AS vector)`），
> **不需要** Python 侧的 `pgvector` 包。真正的前提是数据库里的
> `vector` 扩展和 `kb_vector_entries` 表。

迁移是**方言条件执行**的：SQLite 上跳过（本地开发不受影响），
PG 上建表；`CREATE EXTENSION` 失败也不阻断迁移。

### C2.3 Milvus

```bash
export DR_VECTOR_STORE=milvus
export DR_MILVUS_URL=http://milvus-host:19530
# export DR_MILVUS_TOKEN=...          # Zilliz Cloud 等

pip install "pymilvus>=2.3"

python -m app.rag.vectors check
python -m app.rag.vectors sync
```

三种部署形态共用同一个 URL 配置：

| 形态 | URL |
|---|---|
| standalone | `http://127.0.0.1:19530` |
| Milvus Lite（本地嵌入式） | `./milvus_lite.db` |
| cluster / Cloud | `https://...` |

集合 `kb_entries` 首次同步时自动创建（`COSINE` 度量、动态字段）。

### C2.4 同步与维护

```bash
python -m app.rag.vectors sync     # 幂等：内容未变的条目跳过
python -m app.rag.vectors prune    # 顺带删除库里已不存在的条目
```

知识条目发布 / 废弃时也会自动触发同步（`rebuild_index()`）。

### C2.5 部署检查清单

- [ ] `python -m app.rag.vectors check` 退出码为 0
- [ ] `status` 里 `effective_backend` 与配置一致、`degraded=false`
- [ ] `DR_VECTOR_DIM` 与 embedding 模型输出维度一致
      （不一致会**写入前失败**并明确指出 `DR_VECTOR_DIM` —— 这是有意的响亮失败）
- [ ] 已执行 `python -m app.migrate upgrade head`（pgvector 需要向量表）
- [ ] 已跑过一次真实向量库上的集成测试（见下）

### C2.6 部署前跑一次集成测试

纯单元测试用内存后端 —— 它对向量维度、SQL / 表达式语义、边界计算、
异步写入都不敏感。**这些 bug 只有连上真实向量库才会暴露**
（详见 `docs/ARCHITECTURE.md` §12.11）。

**pgvector**：

```bash
# 1) 起一个带 pgvector 的 PG
docker run -d --name dr-vs-pg -p 55432:5432 \
  -e POSTGRES_USER=drtest -e POSTGRES_PASSWORD=drtest \
  -e POSTGRES_DB=drtest pgvector/pgvector:pg16

# 2) 跑集成测试
cd backend
DR_TEST_PG_URL="postgresql+psycopg://drtest:drtest@127.0.0.1:55432/drtest" \
  pytest tests/test_vector_store_integration.py -v

# 3) 清理
docker rm -f dr-vs-pg
```

**Milvus**：

```bash
docker run -d --name dr-vs-milvus -p 19530:19530 -p 9091:9091 \
  -e ETCD_USE_EMBED=true -e ETCD_DATA_DIR=/var/lib/milvus/etcd \
  -e COMMON_STORAGETYPE=local \
  --entrypoint /milvus/bin/milvus milvusdb/milvus:v2.4.13 run standalone

DR_TEST_MILVUS_URL="http://127.0.0.1:19530" \
  pytest tests/test_vector_store_integration.py -v

docker rm -f dr-vs-milvus
```

> Milvus 的镜像需要**显式指定 entrypoint** —— `milvusdb/milvus:v2.4.13`
> 的默认 entrypoint 只有 `/tini`，直接 `docker run` 会打印 tini 的帮助信息。

不设置 `DR_TEST_PG_URL` / `DR_TEST_MILVUS_URL` 时这些用例**自动跳过** ——
常规 CI 不受影响，但部署前应当显式跑一次。

---

## C3. 路径配置：相对路径按仓库根解析

`.env` 里的路径型配置（`DR_KB_ROOT` / `DR_STORAGE_ROOT` / `DR_MODEL_DIR` /
`DR_DATASET_ROOT`）如果写成相对路径（`./knowledge`），会**按仓库根**
解析，而不是按进程的 WORKDIR。

这一点在容器里很关键 —— 镜像的 WORKDIR 是 `/app/backend`，
而仓库根是 `/app`。早先的版本直接用相对路径，结果是：

```
kb_manifest_absent   path=knowledge/manifest.json
knowledge_empty      path=knowledge/entries.jsonl
```

**应用照样启动成功，健康检查全绿，但知识库是空的** ——
检索永远返回空结果，而没有任何报错。

现在配置层统一解析成绝对路径，WORKDIR 不再影响。
绝对路径原样保留（挂载卷场景需要）。

---

## D. 常见问题

**Q: 启动报「数据库 schema 落后于代码版本」怎么办？**
执行 `make migrate`（或 `python -m app.migrate upgrade`）后再启动。
生产环境如果把 `DR_AUTO_MIGRATE` 设成了 `off`，这是**预期行为** ——
它宁可让服务起不来，也不愿在旧 schema 上跑出脏数据。

**Q: `make migrate-check` 报漂移是什么意思？**
模型定义改了但没写迁移。执行 `python -m app.migrate revision -m "..."` 生成迁移，
人工审阅后提交。

**Q: `/kb/vector-store` 显示 `effective_backend: memory`，但我配了 pgvector？**
说明 pgvector 没接上。检索**仍然工作**（走内存实现），但向量库没生效。
查 `degraded_reason` 字段：多半是数据库没装 `vector` 扩展，
或没跑 `python -m app.migrate upgrade head`（向量表由迁移建）。

**Q: pgvector 写入报维度不匹配？**
`DR_VECTOR_DIM` 与 embedding 模型输出维度不一致。当前配置是 bge-m3 = 1024。
换模型就要同步改这个值。**故意让它响亮失败** —— 静默截断维度会让
检索结果毫无意义却看不出问题。写入前的校验会直接告诉你哪个条目不对。

**Q: 集成测试报 `no such table: kb_vector_entries`？**
没跑迁移。执行 `python -m app.migrate upgrade head`（在 `DR_TEST_PG_URL`
指向的库上）。迁移是方言条件执行的 —— SQLite 上会跳过建表。

**Q: 启动日志出现 `knowledge_empty` / `kb_manifest_absent`？**
`DR_KB_ROOT` 指错了。相对路径按**仓库根**解析（不是 WORKDIR）。
容器里仓库根是 `/app`，所以应该是 `/app/knowledge` 或 `./knowledge`
（两者等价）。检查 `python -c "from app.core.config import settings;
print(settings.kb_root)"`。

**Q: 容器里检索总是返回空？**
先看 `/api/v1/kb/vector-store` 的 `effective_backend` 和 `count`。
`count: 0` 说明索引没同步 —— 调 `POST /api/v1/kb/vector-store/sync`。
`degraded: true` 说明向量库连不上，检索会退回内存实现（功能不缺失，
但语义召回变差）。

**Q: `/api/v1/health` 显示 `engines: heuristic`，是故障吗？**
不是。这是权重缺失（或推理栈未安装、或 sha256 校验失败）时的正常降级。
功能完整，精度不达临床要求。放权重、登记清单、装依赖后重启即自动切换。
`engines.runtime_ready` 会告诉你具体是哪个环节没就绪。

**Q: 权重放好了但 `engines` 还是 heuristic？**
按顺序查三件事：① 权重是否在 `models/manifest.json` 里登记了；
② `sha256` 是否与文件实际一致（`python -m app.registry weights`）；
③ torch / ultralytics / onnxruntime 是否安装（`DR_ENABLE_DEEP_MODELS=true`）。

**Q: `python -m app.registry promote` 报"闸门未通过"？**
这是设计如此。闸门判据（QWK / referable 灵敏度 / 特异度 / ECE / 数据集规模）
必须来自注册数据集上的真实评测，不接受手工填写的 metrics。
报错信息会列出每一项差多少。

**Q: 数据集校验报 `split_leakage_patient`？**
同一 `patient_id` 出现在多个划分。训练/验证/测试必须按**患者**隔离，
否则评测指标是乐观偏高的，注册结论不可信。

**Q: 报告的"依据引用"是空的？**
知识库未加载或该分级无匹配条目。执行 `python -m app.seed.knowledge_seed` 生成语料，
或在知识中枢页面新增条目并发布。

**Q: 中文检索召回差？**
未安装 `sentence-transformers` 时使用内置 TF-IDF 回退。安装后自动切换到 bge-m3。

**Q: 上传 DICOM 报错？**
确认 `pip install pydicom`，且文件为标准 DICOM（部分私有格式需先转 DICOM）。

**Q: 推理报 409？**
报告已签发不可重新推理（FR-7-04 锁定）。走"修改生成新版本"流程。
