# 糖网智筛 DR-Screen

> 糖尿病视网膜病变 AI 筛查分级系统 —— 工程实现
>
> **本产品输出为 AI 辅助意见，不构成诊断依据。最终报告须由具备执业资质的眼科医师复核签名后方可签发。**

依据《糖尿病视网膜病变 AI 筛查分级系统 PRD v1.0》生成的可运行工程骨架。

---

## 1. 这份工程是什么

| 维度 | 说明 |
|---|---|
| 定位 | **可部署的工程骨架 + 完整设计蓝图**，不是一次性 demo |
| 核心链路 | 影像接入 → 质控 → 病灶检测 → 4:2:1 规则 + 模型融合分级 → RAG 报告生成 → 医师复核签名 → 随访 |
| 重依赖策略 | torch / ultralytics / Milvus / vLLM 全部**可选**。缺权重时自动降级为确定性实现，**功能不缺失** |
| 环境假设 | 面向 AutoDL（Linux + 可选 GPU），但**不依赖 GPU 也能跑通全流程** |

### 设计上的三条硬规矩

1. **不可用图像绝不输出"无 DR"** —— IQA 判定不可用时在流水线处直接阻断，生成重拍工单（PRD R7 最危险错误类型）
2. **规则引擎优先于模型输出** —— 4:2:1 判定树输出硬证据，模型与规则相差 ≥2 级时强制降级为"建议人工判读"
3. **无引用不出字** —— 报告每段文字绑定知识库条目，缺引用则该段不生成；报告不可签发

---

## 2. 目录结构

```
dr_screen/
├── backend/                     FastAPI 后端
│   ├── app/
│   │   ├── core/                配置 / DB / 日志 / 安全 / RBAC / storage / langfuse_tracing
│   │   ├── models/entities.py   全部领域模型（含状态机 ALLOWED_TRANSITIONS）
│   │   ├── imaging/preprocess.py  M1 去伪影、黑边裁剪、视盘黄斑定位、象限划分
│   │   ├── iqa/assessor.py      M2 五类缺陷检测 + 可执行重拍话术
│   │   ├── ai/service.py        AI 能力门面（YOLOv8/ConvNeXt/SegFormer + 回退）
│   │   ├── grading/rules.py     4:2:1 规则引擎（可计算、可审计）
│   │   ├── grading/decision.py  规则×模型融合、DME 判定、置信度校准
│   │   ├── rag/                 RAG 中枢 + eval_ragas 评测入口
│   │   ├── kb/                  知识库治理（双人复核 / 职责分离 / 到期复审 / 版本快照）
│   │   ├── report/service.py    M5 结构化报告（12 槽位模板）
│   │   ├── workflow/service.py  复核 / 电子签名 / 双人复核 / 偏差样本
│   │   ├── followup/service.py  M8 随访计划（间隔来自知识库，不硬编码）
│   │   ├── quality/service.py   M9 一致性 / PSI 漂移 / 漏诊复盘
│   │   ├── audit/service.py     审计哈希链（防篡改）
│   │   ├── integration/         DICOM C-STORE/C-FIND SCP / HL7 MLLP / FHIR R4 适配器
│   │   ├── three/mapping.py     2D→3D 球面映射（示意，不出测量值）
│   │   ├── pipeline.py          端到端推理流水线（含 Prometheus 打点）
│   │   ├── registry/            模型注册与上线闸门（权重清单 / 数据集校验 / 评测指标）
│   │   ├── seed/                种子数据 + 知识库语料
│   │   └── api/v1/endpoints/    REST（含 metrics / patient / orders 鉴权取图）
│   └── tests/                   单元 + 集成测试
├── frontend/                    React + AntD + Three.js
│   └── src/{pages,components,three}   # 含 PatientReportPage 患者端 H5
├── knowledge/                   知识库语料（entries.jsonl）
│   └── eval/                    RAGAS 评测集与报告（rag_qa.jsonl）
├── models/                      模型权重 + manifest.json（权重登记清单）
├── datasets/                    注册数据集 + manifest.json（数据集登记清单）
├── deploy/
│   ├── docker-compose.yml       主栈（API / PG / Redis / Nginx / Prometheus / Grafana；MinIO 在 obs profile）
│   ├── docker-compose.langfuse.yml  自建 Langfuse（独立网络与端口）
│   ├── prometheus.yml           双目标抓取（compose api + 宿主机 uvicorn）
│   ├── grafana/provisioning/    Grafana 预置 Prometheus 数据源
│   └── …                        Dockerfile / nginx / AutoDL 脚本
├── docs/                        架构与部署文档
└── .env.example
```

---

## 3. 快速开始（本地 macOS / Linux 均可）

### 3.1 一条命令起停（推荐）

```bash
bash scripts/start.sh          # 起：后端 8000 + 前端 5173，自动等健康检查通过
bash scripts/stop.sh           # 停：两个都停干净，端口一定释放
```

等价的 Make 目标：`make start` / `make stop`。

Docker 全套（生产 / 院内）：

```bash
bash scripts/start.sh docker   # 或 make start-docker
bash scripts/stop.sh docker    # 或 make stop-docker
```

| 脚本 | 做什么 |
|---|---|
| `scripts/start.sh local` | 跑数据库迁移 → **写种子数据** → 拉起 uvicorn → 轮询 `/api/v1/health` 直到通过 → 校验数据库连接 → 拉起 Vite → **验证前端代理能到达 API** |
| `scripts/start.sh docker` | `docker compose up -d --build` → 轮询健康检查 → 打印各服务地址 |
| `scripts/stop.sh local` | 按 PID 文件停 → 兜底按端口清残留 → **验证端口真的空了** |
| `scripts/stop.sh docker` | `docker compose stop`（`--clean` 才 `down`，数据卷保留） |

几个刻意做的选择：

- **「启动成功」= 可验证的状态**，不是「进程起来了」。
  进程起来但 schema 落后、种子数据没写、知识库是空的、代理指错 ——
  这四种情况**进程都在跑、健康检查也可能全绿**，但服务不能用。
  所以脚本把每一种都变成一个显式的检查步骤。
- **端口冲突会报出占用者**（`lsof`），并提示可能是 Docker 里的服务还开着。
- **本地模式会自动修正容器遗留的 `.env`**：`.env` 里常是
  `DR_DATABASE_URL=...@postgres:5432`、`DR_STORAGE_ROOT=/app/data` ——
  这些在本机不可用（`/app` 在 macOS 上是只读挂载点），
  照抄会得到看不懂的 `Read-only file system: '/app'`。
  脚本会换成本地值并**明确告知**。
- **停止要停干净**：uvicorn `--reload` 的子进程可能不在同一进程组里，
  变成孤儿继续占端口。所以停完会**按端口再清一次**并验证端口为空。
- 端口与 PID 记在 `.run/` 下，所以起在非默认端口（比如 8000 被 Docker 占了）
  也能被正确停止。

### 3.2 手动启动（想逐步来时）

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

python -m app.seed.knowledge_seed   # 生成知识库 entries.jsonl
python -m app.seed                   # 迁移 schema + 种子用户/机构/模型登记

uvicorn app.main:app --reload --port 8000
# 打开 http://127.0.0.1:8000/docs
```

前端：

```bash
cd frontend
npm install && npm run dev     # http://localhost:5173
```

默认账号（`python -m app.seed` 输出完整列表）：

| 账号 | 密码 | 角色 |
|---|---|---|
| `ophth` / `ophth2` | `ophth123` | 眼科复核医师（`ophth2` 用于双人复核演示） |
| `reader` | `reader123` | 阅片中心医师 |
| `doc` | `doc123` | 基层全科医师 |
| `tech` | `tech123` | 采集技师 |
| `qc` | `qc123` | 质控员 |
| `keeper` | `keeper123` | 知识管理员 |
| `admin` | `admin123` | 系统管理员 |

---

## 4. 部署到 AutoDL（环境未知时的推荐路径）

```bash
# 1) 先体检：告诉脚本你手上是什么环境
python deploy/autodl_deploy.py check

# 2) 准备：装依赖 + 迁移 schema + 灌知识库
python deploy/autodl_deploy.py prepare

# 3) 启动
python deploy/autodl_deploy.py serve --host 0.0.0.0 --port 8000
```

> **schema 由 Alembic 管理**（不再用 `create_all`）。
> 部署时可单独执行迁移与漂移校验：
>
> ```bash
> python deploy/autodl_deploy.py migrate        # 升级 schema 到 head
> python deploy/autodl_deploy.py migrate-check  # 校验模型与迁移是否脱节
> ```
>
> 生产/多副本部署请设 `DR_AUTO_MIGRATE=off` —— 迁移由上面的命令显式执行，
> 避免多个副本同时启动时争抢 DDL 锁。详见 `docs/ARCHITECTURE.md` §11。
>
> 向量存储（pgvector / Milvus）也可用同样的方式检查与同步：
>
> ```bash
> python deploy/autodl_deploy.py vectors-status   # 实际生效的后端
> python deploy/autodl_deploy.py vectors-check    # 就绪校验
> python deploy/autodl_deploy.py vectors-sync     # 同步知识库到向量库
> ```

`check` 会输出 Python 版本、GPU、磁盘余量、缺失的可选依赖、端口占用，并给出针对性的建议。
详见 [`docs/DEPLOY.md`](docs/DEPLOY.md)。

有 GPU 时把模型权重放到 `models/` 下即可自动启用深度模型：

```
models/
├── detector/yolov8x_dr.pt
├── grade/convnext_b_dr_grade.onnx
└── segment/segformer_b3_dr.onnx
```

未放置时 `finding.engine` 会标记为 `heuristic`，链路的**功能与界面完全一致**。

**权重必须在 `models/manifest.json` 中登记才会被加载**（含 sha256 完整性校验），
详见 [`docs/ARCHITECTURE.md §9`](docs/ARCHITECTURE.md#9-模型注册与上线闸门fr-10-04)。

### 4.1 模型注册与上线闸门

模型上线不是"把文件丢进去"，而是一条**受闸门约束**的流程：

```bash
python -m app.registry weights          # 校验权重清单（文件存在 + sha256 匹配）
python -m app.registry datasets         # 校验注册数据集（划分泄漏 / 图像缺失 / 标签非法）
python -m app.registry evaluate <ds>    # 在 test 划分上跑真实推理链路评测
python -m app.registry register <ds>    # 注册模型 -> 状态 shadow
python -m app.registry promote <name> <version> <task>   # 过闸门才允许上线
```

闸门判据（全部来自注册数据集上的真实评测，**不接受手填指标**）：
QWK ≥ 0.75、referable 灵敏度 ≥ 0.85、特异度 ≥ 0.85、ECE ≤ 0.15、数据集 ≥ 1000 样本。

任一项不通过即拒绝上线，并给出缺什么、差多少。

### 4.2 RAGAS 评测当前 RAG

```bash
cd backend && .venv/bin/pip install -e ".[eval]"
make rag-eval
# 评判 LLM 可用时（DR_LLM_BASE_URL）会额外跑 faithfulness / answer_relevancy / context_*：
# make rag-eval ARGS='--require-judge'
```

- 入口：`python -m app.rag.eval_ragas`（`make rag-eval`）
- 评测集：`knowledge/eval/rag_qa.jsonl`
- 报告：`knowledge/eval/ragas_report.json`
- 无评判 LLM 时跑 NonLLM 指标（refusal / citation / context_recall / rouge 等），不依赖云端

### 4.3 Langfuse（RAG / LLM 追踪，Docker 自建）

本仓**只接自建 Langfuse**（`TELEMETRY_ENABLED=false`，不连云端）。
编排与主栈隔离：`deploy/docker-compose.langfuse.yml`，UI 映射到 **`:3100`**（避开 Grafana `:3000`；
其内部 MinIO 宿主机端口为 **`:9190`**，避开 Prometheus `:9090`）。

```bash
make langfuse-up                                 # 或 docker compose -f deploy/docker-compose.langfuse.yml up -d
cd backend && .venv/bin/pip install -e ".[obs]"  # langfuse SDK
# .env.example 已预置本机密钥（与 compose 的 LANGFUSE_INIT_* 一致）
# 需先起 API，再：
curl -s localhost:8000/api/v1/health/langfuse
make langfuse-down                               # 停栈（保留数据卷）
```

| 项 | 值 |
|---|---|
| UI | http://127.0.0.1:3100 |
| 账号 | `admin@dr-screen.local` / `drscreen` |
| Key | `pk-lf-dr-screen-local` / `sk-lf-dr-screen-local-secret` |
| 追踪 | `rag.ask` / `rag.build_report`；`/ask` 响应含 `trace_id` 可回链 |
| 降级 | 未装 `[obs]`、自建未起或上报失败 → **no-op**，不阻断问答/报告 |

实现：`app/core/langfuse_tracing.py`；健康检查：`GET /api/v1/health/langfuse`。

### 4.4 Prometheus / Grafana（本地 Docker）

主栈 compose 内已含 Prometheus + Grafana；本地也可只起观测组件：

```bash
cd backend && .venv/bin/pip install -e ".[obs]"   # prometheus-client
make prometheus-up                               # :9090 Prometheus / :3000 Grafana
# Grafana：admin / drscreen；数据源已预置（deploy/grafana/provisioning/）
curl -s localhost:8000/api/v1/metrics | head     # 需先起 API；**故意匿名**以便抓取
make prometheus-down
```

| 项 | 说明 |
|---|---|
| 抓取配置 | `deploy/prometheus.yml`：`api:8000`（compose）+ `host.docker.internal:8000`（本机 uvicorn） |
| 指标 | `dr_inference_total{engine=…}`、`dr_inference_latency_seconds`、`dr_grade_total{grade=…}` |
| 打点 | `pipeline` 推理完成后调用 `observe_inference`（进程内 Counter/Histogram） |
| Grafana | Explore → Prometheus → 查询如 `dr_inference_total`；暂无预置 Dashboard |
| 安全 | `/api/v1/metrics` 不鉴权，生产勿对公网暴露 |

典型验证：对本机 API 走一遍 **登录 → 建单 → 上传 → `/infer`**，等一次 scrape（约 15s），
在 Prometheus Graph 或 Grafana Explore 查 `dr_inference_total` / `up{job="dr-screen-api-host"}`。

### 4.5 向量存储（pgvector / Milvus）

知识库的向量检索后端可插拔，默认 `memory`（进程内，零依赖）：

```bash
python -m app.rag.vectors status   # 实际生效的后端 + 健康
python -m app.rag.vectors check    # 就绪校验（未按配置跑则退出码 1）
python -m app.rag.vectors sync     # 把当前索引同步到向量库（幂等）
```

配 `DR_VECTOR_STORE=pgvector`（与业务同库，过滤下推走 SQL）或
`DR_VECTOR_STORE=milvus`。**后端不可用时自动降级到 memory，检索仍然工作**，
但状态里会显示 `effective_backend: memory` + `degraded=true`。

> **过滤的权威始终在 Python 侧。** 向量库侧的过滤下推只是性能优化，
> 返回结果会被再过滤一次 —— 下推写错只会漏召回，**不会让过期指南原文
> 成为报告依据**。详见 [`docs/ARCHITECTURE.md §12`](docs/ARCHITECTURE.md#12-向量存储接入pgvector--milvus)。

**部署前跑一次集成测试**（纯单元测试用内存后端，测不出维度 / SQL / 边界 / 异步写入问题）：

```bash
# pgvector
docker run -d --name dr-vs-pg -p 55432:5432 \
  -e POSTGRES_USER=drtest -e POSTGRES_PASSWORD=drtest \
  -e POSTGRES_DB=drtest pgvector/pgvector:pg16

cd backend
DR_TEST_PG_URL="postgresql+psycopg://drtest:drtest@127.0.0.1:55432/drtest" \
  pytest tests/test_vector_store_integration.py -v
```

详见 [`docs/DEPLOY.md §C2`](docs/DEPLOY.md#c2-向量存储部署)。

---

## 5. Docker 一键部署（院内私有化）

```bash
cp .env.example .env
# 修改 DR_SECRET_KEY 与数据库密码
docker compose -f deploy/docker-compose.yml up -d --build
```

主栈拉起：API(8000) + PostgreSQL(16) + Redis(7) + Nginx 前端(80) + **Prometheus(9090)** + **Grafana(3000)**。
MinIO 在 compose 的 **`obs` profile**（默认不起）：`docker compose -f deploy/docker-compose.yml --profile obs up -d`。

Langfuse **不在主栈里**（独立 compose，避免抢 3000 / Redis / Postgres）：

```bash
make langfuse-up    # → UI :3100
```

可选依赖分组（`backend/pyproject.toml`）：`[obs]`（prometheus-client + langfuse）、`[eval]`（ragas）、`[storage]`（S3/MinIO）。

| 服务 | 地址 | 备注 |
|---|---|---|
| API / OpenAPI | http://127.0.0.1:8000/docs | |
| 前端（Vite 开发） | http://127.0.0.1:5173 | |
| Prometheus | http://127.0.0.1:9090 | `make prometheus-up` |
| Grafana | http://127.0.0.1:3000 | `admin` / `drscreen` |
| Langfuse | http://127.0.0.1:3100 | `make langfuse-up`；独立 compose |

---

## 6. PRD 需求 → 代码位置对照

| PRD 需求 | 实现位置 |
|---|---|
| FR-1 影像接入与预处理 | `app/imaging/preprocess.py`；影像落盘/对象存储 `app/core/storage.py` |
| FR-2 图像质量评估 + 重拍工单 | `app/iqa/assessor.py`、`app/api/v1/endpoints/orders.py::upload_image` |
| FR-3 病灶检测与分割 | `app/ai/service.py`（`Detector` / `Segmenter`） |
| FR-4 分级与 4:2:1 规则 | `app/grading/rules.py`、`app/grading/decision.py` |
| FR-5 结构化报告与引用 | `app/report/service.py`、`app/rag/generator.py` |
| FR-6 RAG 知识中枢 | `app/rag/{corpus,store,generator,safety,service}.py`、`app/rag/vectorstore/`；评测 `app/rag/eval_ragas.py`；追踪 `app/core/langfuse_tracing.py` |
| FR-7 复核工作流与签名 | `app/workflow/service.py` |
| FR-8 随访管理 | `app/followup/service.py`（间隔规则）、`app/followup/reminder.py`（失访预警）、`app/followup/notify.py`（发送留痕）、`app/workers/scheduler.py`（定时触发） |
| FR-9 质控与运营 | `app/quality/service.py`；Prometheus `app/api/v1/endpoints/metrics.py` |
| FR-10 合规与审计 | `app/audit/service.py`、`app/core/security.py`、`app/core/totp.py` + `app/core/twofactor.py`（二次验证 FR-10-05） |
| FR-11 集成（DICOM/HL7/FHIR） | `app/integration/pacs.py`（协议）、`app/integration/scp.py`（C-STORE SCP）、`app/integration/cfind.py`（C-FIND 工作列表）、`app/integration/wiring.py`（业务接线）、`app/integration/adapters.py`（ORU 回写 / FHIR / EMPI 适配器）、`app/core/empi.py`（统一患者主索引） |
| FR-12 3D 可视化 | `app/three/mapping.py`、`frontend/src/three/Eyeball3D.tsx` |
| 患者端报告 H5 | `frontend/src/pages/PatientReportPage.tsx`；令牌 API `app/api/v1/endpoints/patient.py`；鉴权取图 `GET /orders/{id}/images/{id}/content` |

---

## 7. 当前边界（诚实说明）

工程**没有**做、且不应假装做了的事：

- **模型权重未附带**。仓库中无训练数据与真实权重文件；`models/` 下自带的权重是**占位文件**，只用于打通"清单 -> 加载 -> 校验"链路。放上真实权重并在 `models/manifest.json` 登记后才会启用深度模型，否则走确定性回退。回退实现保证链路与界面完整，但**不具备临床精度**，不可用于真实筛查。
- **注册数据集未附带**。`datasets/manifest.json` 是空清单；`python -m app.registry mkdata` 生成的合成数据**仅供链路验证，评测结果无临床意义**，不可用于任何注册或上线决策。真实评测必须使用经伦理审批、标注双人复核、按患者隔离划分的注册数据集。
- **没有任何模型通过过上线闸门**。闸门机制已实现（QWK / referable 灵敏度 / 特异度 / ECE / 数据集规模），但仓库内不存在满足门槛的模型，因此 `model_registry` 中回退实现一律登记为 `shadow` 状态。
- **知识库为工程演示语料**。`knowledge/entries.jsonl` 的 25 条是按 PRD 结构编写的**示例条目**，用于打通链路与建立评测基线。正式注册版本必须由医学部基于**获授权的指南原文**逐条录入并执行双人复核发布（版权风险见 PRD §16 R6）。
  **发布机制已建成**（双人复核、职责分离、医师复核、内容哈希绑定、到期复审、版本快照 —— 见 [`docs/ARCHITECTURE.md §10`](docs/ARCHITECTURE.md#10-知识库正式化机制fr-6-02--fr-6-07)），**剩下的是把真实内容录进去**。
  机制保证的是"流程不能被绕过"，**不保证**"内容是医学正确的"——后者是医学部的责任。
- **DICOM/HL7 服务端已建成，但未与真实 PACS/HIS 联调**。
  DICOM C-STORE SCP（pynetdicom）、**C-FIND 工作列表 SCP** 与
  HL7 MLLP 监听器已实现，
  含 UID 净化、幂等去重、ACK 回发、双眼分离匹配、工作列表 PHI 脱敏（见
  [`docs/ARCHITECTURE.md §14.4`](docs/ARCHITECTURE.md#144-pacs-集成8-第-7-项)
  与
  [`§14.5`](docs/ARCHITECTURE.md#145-dicom-c-find-工作列表补齐-8-第-7-项的另一半)）。
  **剩下的是与真实 HIS/PACS 对字段布局** —— 不同医院的 HL7 字段位置
  与 DICOM tag 用法差异很大，`HL7_FIELD_POSITIONS` 大概率要按对方调整。
  另：FHIR 侧只有资源构造层，未对接真实 FHIR 服务器。
- **患者端 H5**已在本仓库落地：`/patient/report?token=...`（通俗版报告 + 溯源校验 + 患教问答）。外接院方既有小程序时，同一套令牌 API 可复用。
  影像展示走 **`content_url` + Bearer**（`GET /orders/{order_id}/images/{image_id}/content`），
  **禁止**把 `storage_uri`（`local://` / `s3://` / 绝对路径）直接塞进 `<img>`。
- **对象存储**：未配齐 `DR_S3_*` 时走 `DR_STORAGE_ROOT` 本地盘；三项都配齐后 URI 为 `s3://…`（MinIO / S3），
  见 `app/core/storage.py` 与 `.env.example`。需 `pip install 'dr-screen-backend[storage]'`。
  本地 MinIO：`docker compose -f deploy/docker-compose.yml --profile obs up -d`（见 `.env.example`）。
- **可观测性已接线**：自建 Langfuse（RAG trace）、Prometheus 抓取 + Grafana Explore；
  **尚未**预置业务 Dashboard / 告警规则，也未与院内统一监控平台对接。
- **真实设备的免散瞳拍摄 SOP**需按最终硬件规格校准 `app/imaging/preprocess.py` 中的视盘定位阈值。

---

## 8. 测试

```bash
cd backend && pytest -q
```

**1138 通过 + 37 跳过**（跳过的需要 Docker / 外部服务）。
覆盖：4:2:1 规则三条判据、模型-规则冲突降级、转诊阈值、DME 判定、RAG 红线拒答、命名空间隔离、过期条目过滤、生成层数字白名单与禁用词、模板降级链、审计哈希链篡改检测、状态机非法迁移、3D 球面映射、IQA 缺陷检出、API 端到端、**RBAC 权限矩阵（42 组断言）**，模型注册链路的权重清单校验（sha256 不匹配拒绝加载）、数据集划分泄漏检测、QWK/referable/ECE 指标、上线闸门拦截与状态迁移合法性，以及知识库治理链路的**双人复核拦截、职责分离、内容哈希绑定失效、到期复审排除、快照历史复现**（29 例）。

**并发安全与鉴权缺口**（`test_concurrency_and_auth_gaps.py`，13 例）：
签名竞态的行锁验证（SQL 断言 + 双事务阻塞，**移除修复会失败**）、
SSE 端点鉴权、CORS 配置。

> 行锁相关用例需要 PostgreSQL（SQLite 不支持 `FOR UPDATE`）：
> ```bash
> DR_TEST_DATABASE_URL=postgresql+psycopg://user:pass@host:5432/db pytest tests/
> ```

**合规核心路径（报告 / 签署 / 质控）三个模块均已达 100% 覆盖**：

| 模块 | 用例 | 覆盖什么 |
|---|---|---|
| `test_report_workflow.py` | 62 | 三档报告文本、引用绑定、内容哈希不可篡改快照、电子签名锁定、**双人复核拦截**、偏差样本池 |
| `test_quality.py` | 32 | 人机一致性、加权 Kappa、PSI、**模型漂移告警**、漏诊复盘、效能指标 |

**PACS 集成（§8 第 7 项）**：

| 模块 | 用例 | 覆盖什么 |
|---|---|---|
| `test_pacs_integration.py` | 71 | MLLP 帧切分（分片/逐字节/超限丢弃）、**ACK 回发**、HL7 解析、UID 净化 |
| `test_pacs_wiring.py` | 41 | HL7 建单幂等、DICOM 挂图幂等、**双眼分离**、端到端链路、健康检查 |
| `test_cfind.py` | 50 | **C-FIND 工作列表**：流式状态语义、EMPI 匹配、**PHI 脱敏**、**字符集声明**、无条件查询拒绝、**真 SCU→SCP 端到端** |
| `test_adapters.py` | 54 | **ORU 构造与 HL7 转义**、FHIR R4 资源构造、**EMPI 域分隔**、幂等键 |
| `test_dicom_scp.py` | 27 | C-STORE 落盘、目录穿越拦截、**真 SCU→SCP 端到端** |

**补齐"声明了但没接线"的三项（第三轮）**：

| 模块 | 用例 | 覆盖什么 |
|---|---|---|
| `test_two_factor.py` | 57 | **RFC 4226 官方测试向量**、**登录不返回令牌**、挑战令牌一次性、**防重放**、密钥明文不落库、审计留痕 |
| `test_followup_overdue.py` | 32 | 预警窗口、**扫描幂等**、dry-run 无副作用、审计含逾期标志、短信失败不中断、端点权限边界、**调度器清理过期挑战** |

**CLI 与端点层（第二轮补测）**：

| 模块 | 用例 | 覆盖什么 |
|---|---|---|
| `test_endpoints_rag.py` | 31 | **问答留痕 / 拒答如实返回 / 弃用不删 / 向量库如实上报 / 续期双人复核** |
| `test_endpoints_ops.py` | 32 | **审计导出留痕 / 哈希链校验 / PACS 健康检查不误报 / 跨机构访问被拒** |
| `test_endpoints_registry.py` | 26 | **闸门失败 409 / 模型列表不泄露 weight_uri / 角色边界** |
| `test_endpoints_orders.py` | 24 | **患者姓名脱敏 / 已签发不可重复复核 / 异步推理 202 + 轮询地址** |
| `test_endpoints_three.py` | 14 | **3D 水印 / 无诊断输出字段 / 查看留痕** |
| `test_registry_cli.py` | 28 | **闸门失败退出码 1 / 无权重拒绝注册 / stdout 纯 JSON** |
| `test_kb_cli.py` | 25 | **校验失败退出码 1 / 导入一律 draft / 不覆盖已发布条目 / 导出不含 status / 导出可再导入** |
| `test_mkdata.py` | 18 | **划分按患者隔离 / 图像唯一 / 同 seed 可复现 / 生成的数据集能过自己的校验器** |

补测过程发现并修复了多个真 bug（详见
[`docs/ARCHITECTURE.md §13`](docs/ARCHITECTURE.md#13-测试覆盖与补测)、
[`§13.5`](docs/ARCHITECTURE.md#135-第二轮补测cli-与端点层)、
[`§14.4`](docs/ARCHITECTURE.md#144-pacs-集成8-第-7-项)、
[`§14.5`](docs/ARCHITECTURE.md#145-dicom-c-find-工作列表补齐-8-第-7-项的另一半)、
[`§14.6`](docs/ARCHITECTURE.md#146-adapterspy-的合并与-empi-统一补齐-134-的遗留项) 与
[`§15`](docs/ARCHITECTURE.md#15-补齐声明了但没接线的三项2026-12-01)）：

- `apply_review` 依赖调用方预先迁移状态 —— 服务函数不自洽，
  直接调用会抛 409「非法状态迁移」且报错不指向真实原因
- 漂移告警的基线窗口**包含了**近期窗口 —— 修改率被稀释，
  `spike` 恰好落在阈值上时告警被完全吞掉
- **MLLP 监听器不回 ACK** —— HIS 收不到回应会一直重发，
  检查单在 HIS 里显示「已发送」而我们系统里根本不存在，且**无任何报错**
- **眼别有两套词汇表** —— `map_laterality` 输出 `OD/OS/OU`，
  而数据库枚举用 `R/L/U`，直接转换抛 `ValueError`。
  映射函数本身对、单测也绿，但一接数据库就炸
- **同一项目里有三套 EMPI 哈希算法** —— 手工建单与 HL7 建单
  对不上同一个患者，会分裂成两个 `Patient` 记录、两条 `ExamOrder`，
  且**无任何报错**。已统一到 `app/core/empi.py`
- **ORU 构造不转义 HL7 特殊字符** —— 报告正文里的 `|` / `^` / 换行
  会让对端**静默错位**，病历正文看着像「内容丢失」
- **DICOM 响应未声明字符集** —— 默认 ASCII，中文姓名在**网络传输时**
  变成 `?`。单测全绿（直接读 Dataset 对象时值是正常的），
  只有真发一次网络包才暴露 —— 所以端到端测试里必须有中文断言
- **CLI 的日志混进 stdout** —— `configure_logging()` 默认写 stdout，
  而它的 docstring 明确写着「CLI 工具应传 `sys.stderr`」，但两个 CLI 都没传。
  `python -m app.kb snapshot | jq` 会失败，而 jq 的报错把人指向 jq，
  真正的根因根本看不出来
- **合成数据集在小样本量下过不了自己的校验器** —— 划分用 `j % 10` 分桶，
  `n=12` 时桶号 0..5 全落进 train，`test` 划分为空。
  而 `validate_dataset` 把「缺少 test 划分」判为 **error** ——
  生成的数据集对它本该验证的「注册 → 评测 → 闸门 → 上线」链路毫无用处
- **知识库快照 ID 会撞主键** —— `KBS-{kb_version}-{条目数}`，
  条目数不变时第二次快照撞 `UNIQUE constraint failed`。
  而「发布前一次、发布后一次」是完全正常的运维节奏
- **一个 6.34% 概率失败的 flaky 测试** —— base64 末字符只携带 4 个有效位，
  `w`/`x`/`y`/`z` 解码出相同字节，所以「替换最后一个字符」的篡改
  有 1/16 概率等于**什么都没改**。单跑一次是绿的，全量跑才偶尔红
- **`must_2fa` 从未被读过** —— 字段从建表起就存在，种子数据也给 ADMIN 置了
  `True`，但登录流程从头到尾没读过它。管理员（唯一能改模型注册表、
  导出审计日志、签发患者令牌的角色）**只需要密码**就能登录。
  现在改成两步登录：密码 -> 挑战令牌 -> TOTP 码 -> 访问令牌
- **`overdue_plans()` 无人调用** —— FR-8-06 早就实现了，但全仓库只有定义处
  那一处引用。`/followups` 端点自己按 `status` 查，不走预警逻辑，
  也没有任何定时任务去扫 —— 失访预警在线上**永远不触发**。
  现在接到了三层：业务规则 -> 发送留痕 -> 定时触发
- **文档写着"漂移检测已接入 CI"，仓库里没有任何 CI 配置** ——
  而且 `dr_screen/` 当时完全未被 git 跟踪（仓库根在上一层一个
  无关的 `app_ui_automation` 项目里）。一个医疗系统的"CI 已接入"
  如果只存在于文档里，等于没有。现在补上了真实流水线，
  并把 `dr_screen` 变成**独立仓库**（不把医疗软件推进无关项目的仓库）
- **`purge_expired()` 无人调用** —— 2FA 挑战表每次登录都写一行，
  清理函数只有定义没有调用方，表只增不减。
  它自己的 docstring 就写着"定期清理是必要的 —— 这张表每天都会写入"。
  现在挂到失访预警的调度器上（那个线程本来就在跑）
- **一处顺序依赖的断言** —— `purge_expired` 的用例断言的是**全库计数**
  （`== 0`），但共享的 session 级测试库里躺着别的用例留下的过期挑战。
  单跑绿、全量红（跑了 11 分钟才红）。改成只看自己那条挑战的生死

这四项的**根因是同一个**：**"存在"被当成了"生效"**。
字段存在 ≠ 流程读它；函数存在 ≠ 有人调用它；文档写着 ≠ 仓库里有。

### 8.1 知识库治理自检

```bash
cd backend
python -m app.kb validate     # 语料与治理清单一致性（未授权来源 / 元数据 / 复审日）
python -m app.kb governance   # 数据库侧治理现状
python -m app.kb due          # 到期需复审的条目
python -m app.kb export --out knowledge/entries.jsonl   # 导出当前索引为语料基线
```

`validate` 退出码非 0 表示校验未通过，可直接挂 CI。

> `export` 是 `import` 的逆操作：导出**当前索引**（基线 + 已发布条目内容），
> 用于重建语料基线。导出结果**不含 `status`** ——
> 状态由数据库决定，写进基线会让下次 `import` 跳过复核。

### 8.2 持续集成

守门条件写在 **`scripts/ci.sh`** 里 —— 流水线与本地跑的是同一份代码：

```bash
bash scripts/ci.sh     # 本地跑一遍，与 CI 完全同样的结论
```

`.github/workflows/ci.yml` 在每次 push / PR 上调用它，另有向量库集成测试
（需 Docker，只在手动触发或打 tag 时跑）与前端 job。

| 守门条件 | 拦住什么 |
|---|---|
| `ruff check` | 静态检查（E/F/W/I/UP/B/C4/SIM） |
| `ruff format --check` | 格式统一（当前 133 个文件全部合规） |
| `pytest` | 全部单元与集成测试 |
| `python -m app.migrate check` | **模型改了但忘了写迁移** -> 退出码 1（先 upgrade 到 head 再 check） |
| `python -m app.kb validate` | 来源未授权 / 缺元数据 -> 退出码非 0 |
| `alembic upgrade head --sql` | 离线生成 PG DDL，保证两种方言都能跑 |

后三条是**这个项目特有的**守门条件 ——
它们把架构文档 §10 / §11.3 里的承诺变成了**真的会红**的检查。

> 漂移检测必须**先 `migrate upgrade` 再 `migrate check`** ——
> 否则在全新 checkout 上是拿模型跟**空库**比，会报一堆假漂移。

#### 为什么守门条件不直接写在 YAML 里

YAML 里的命令散在各处，改一处忘另一处很常见；
而且 **YAML 本身跑不了** —— 开发者想验证"我这次提交会不会红"，
只能推上去等 CI 反馈，或者在本地手动敲六条命令（很容易漏）。

抽成 `scripts/ci.sh` 后：流水线只调用这一个入口，
本地 `bash scripts/ci.sh` 得到**同样的结论**。

向量库集成测试（pgvector / Milvus）需要真实服务，
**默认不在每次 push 上跑**（太慢且容易因网络抖动误红），
只在手动触发或打 tag 时跑。

前端单独一个 job（ESLint + TypeScript 构建）。

### 8.3 部署前自检

```bash
cd backend
python -m app.migrate status     # schema 是否在 head
python -m app.migrate check      # 有无漂移
python -m app.rag.vectors check  # 向量库是否按配置在跑
python -m app.kb validate        # 语料治理是否通过
```

四条都退出 0，再部署。
