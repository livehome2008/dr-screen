# 架构说明

本文件描述工程内部结构、关键设计决策与其对应的 PRD 条款。

---

## 1. 分层

```
┌──────────────────────────────────────────────────────────────┐
│ 接入层   REST(/api/v1) · DICOM C-STORE/C-FIND · HL7 v2 · FHIR R4 │
├──────────────────────────────────────────────────────────────┤
│ 编排层   pipeline.py（去伪影→IQA→检测→分割→分级→DME→置信度）  │
│          workflow/service.py（状态机 + 复核签名）               │
├──────────────────────────────────────────────────────────────┤
│ 能力层   imaging/ · iqa/ · ai/ · grading/ · rag/ · three/     │
├──────────────────────────────────────────────────────────────┤
│ 规则层   4:2:1 判定树 · 状态机迁移表 · 红线意图分类             │
│          词表约束 · 数字白名单 · 引用绑定                       │
├──────────────────────────────────────────────────────────────┤
│ 数据层   SQLAlchemy 2.0 · PostgreSQL/SQLite · Redis · 对象存储  │
└──────────────────────────────────────────────────────────────┘
```

**规则层是横切关注点**，被能力层与编排层共同依赖。它的存在是本系统区别于"黑盒模型服务"的关键。

---

## 2. 关键设计决策

### 2.1 为什么规则引擎独立于模型

PRD FR-4-03 要求"每条分级结论至少列出 1 条量化依据"。这意味着分级不能只由分类头输出。

`grading/rules.py` 的 `evaluate_421()` 接收**结构化病灶清单**（而非图像），执行纯函数式的判定树：

| 判据 | 条件 | 输出 |
|---|---|---|
| 4:2:1-A | 4 个象限各有 >20 处视网膜内出血 | 重度 NPDR |
| 4:2:1-B | ≥2 个象限明确静脉串珠 | 重度 NPDR |
| 4:2:1-C | ≥1 个象限显著 IRMA | 重度 NPDR |
| NV | 检出新生血管 | PDR |

输出的 `RuleEvidence` 包含每个象限的出血数、各类型病灶数、触发条件文本——**全部可被医师复核**。

判定树是纯函数，因此：
- 可单元测试（`tests/test_grading.py` 覆盖三条判据）
- 可被不同模型共用
- 结论可复现（同一病灶清单必得同一分级）

### 2.2 冲突降级策略

`grading/decision.py::fuse_grades()`：

| 模型 vs 规则 | 处置 | 理由 |
|---|---|---|
| 相等 | 直接采纳 | — |
| 差 1 级 | 取**更严重**一侧，标记需复核 | 筛查场景漏诊代价 >> 误转诊代价 |
| 差 ≥2 级 | 取更严重一侧 + `rule_conflict=True` + 强制人工判读 | 超出可自动裁决范围 |

这是 PRD "宁可判重，不可漏诊"原则的代码化。

### 2.3 静脉串珠判据的保守实现

4:2:1-B 要求"明确静脉串珠"。V1 没有独立的静脉串珠标注类别，代码采取：

- 病灶清单携带 `venous_beading: true` 显式标记 → 直接采用
- 否则仅在 `notes` 中提示"象限 X 软性渗出密集且出血较多，存在静脉串珠可能，建议人工复核"

**不单独触发重度 NPDR**。宁可判轻让人复查，不可误判重度导致不必要的转诊。

### 2.4 DME 的定位与边界

DME 在本系统中是**提示级**而非诊断级能力：

- 输入：黄斑中心坐标、视盘直径、病灶位置
- 判据：硬性渗出/出血与黄斑中心的距离（以视盘直径 DD 为单位）
- 输出：`no_suspicion` / `suspected_non_center` / `suspected_center_involved`
- 恒定附带：`requires_oct_confirmation: True` 与"建议 OCT 确认"

PRD 明确"不承诺 DME 分级能力"，因此代码层面就不允许 DME 结论独立成立。

### 2.5 IQA 阻断优先于一切

`pipeline.py::run()` 的第一道检查就是 IQA：

```python
if quality.grade == "unusable" and not quality_override:
    return PipelineResult(ok=False, blocked=True, ...)
```

阻断后**不产出任何 finding**，因此不可能产生"无 DR"结论。PRD R7 把"不可用影像被判为无 DR"列为最危险错误类型——工程上通过"在 IQA 处直接 return"来根除。

重拍指导文案在 `iqa/assessor.py::GUIDANCE` 中按缺陷类型给出**可执行**的话术（FR-2-03），不是"图像质量不佳，请重拍"。

### 2.6 状态机是数据模型的一部分

`models/entities.py::ALLOWED_TRANSITIONS` 把状态机定义成常量表，非法迁移在 `workflow/service.py::transition()` 抛 409。

状态集合（PRD §6.3）：

```
Created → Uploaded → Inferring → Draft → InReview → Signed → FollowUp
              ↓          ↓         ↑                    ↓
           Rejected    Failed      └──── Escalated ←─────┘
```

### 2.7 审计哈希链

`audit/service.py::record_audit()`：

```
entry_hash = sha256(prev_hash | action | resource_type | resource_id | actor_id | ts | canonical_json(detail))
```

任何历史条目被改动（哪怕改 `detail`）都会让该条及之后的链断裂。
`verify_chain()` 返回首个断点 id。`/api/v1/audit/verify` 暴露该能力。

导出行为本身也进审计（FR-10-05）。

### 2.8 双人复核

PDR 或疑似 DME 的病例，`_sign_report()` 要求已有另一位医师的签名记录，否则 403。
演示时可用 `ophth` + `ophth2` 两个账号分别签名。

---

## 3. RAG 设计

### 3.1 双通道入口

| 场景 | 入口 | 检索方式 | 理由 |
|---|---|---|---|
| 报告依据 | 结构化 finding | `query_by_rule()` 规则模板查询 | 高频、要求可复现、必须命中正确条款 |
| 医生问答 | 自然语言 | 向量 + BM25 + RRF | 语义多样性 |
| 患者问答 | 自然语言 | 同上，限 K7 域 | 需隔离命名空间 |

报告依据走规则通道，意味着同一病例的报告依据**永远相同**——这是 PRD FR-6-07 可复现性的基础。

### 3.2 RRF 而非分数加权

向量相似度（cosine ∈ [-1,1]）与 BM25 分数（无上界）量纲完全不同，直接加权会被 BM25 主导。
因此采用 Reciprocal Rank Fusion：`score = Σ 1/(60 + rank)`，只依赖排名。

### 3.3 元数据硬过滤先于语义排序

`_filter()` 在检索前排除：
- 权限不匹配的条目（患者看不到 staff/doctor 域）
- `status` 非 active/review
- 生效日期在未来的
- 已过期的
- 人口学不匹配的

过滤**先于**排序，避免"高相关但无权限/已过期"的条目挤占 top-k。

### 3.4 上下文压缩

`compress()` 只保留与 query 词元重叠度最高的 4 个句子，并加条款号前缀。
长指南原文直接塞进 prompt 会稀释信号。

### 3.5 生成层的三道护栏

```
模板槽位化  →  LLM 只填槽位，不自由发挥
     ↓
词表约束    →  「确诊」「必须手术」「治愈」等断言词自动替换并告警
     ↓
数字白名单  →  结构化输入 ∪ 引用原文 之外的数字一律移除
     ↓
引用绑定    →  无引用支撑的句子触发降级
     ↓
降级链      →  LLM → 模板引擎 → 静态说明
```

`post_check_support()` 是护栏的实现：把回答切成句子，检查每个含数字或长度的句子
是否被引用原文的词元覆盖，不覆盖则判为支撑不足。

### 3.6 红线拒答

`rag/safety.py` 对患者侧问题做意图分类，四类红线直接拒答：

| 红线 | 触发词示例 | 响应 |
|---|---|---|
| 用药剂量 | 剂量/多少/用法用量 | 拒答 + 指引面诊 |
| 诊断结论 | 确诊/是不是/得了 | 拒答 |
| 治疗决策 | 激光/手术/抗VEGF | 拒答 |
| 急症 | 看不见/失明/剧痛 | 拒答 + 急诊指引 |
| 非 DR 疾病 | 白内障/青光眼/AMD | 拒答 |

医生侧的治疗决策类问题**不拒答**，但标记 `escalate=True`，改为"仅列出知识库原文，采纳由医师判断"。

### 3.7 K9 疑难病例不作为报告依据

`retrieve_report_evidence()` 末尾显式过滤掉 `domain == "K9"` 的条目。
K9 是脱敏疑难病例，其结论不可作为对当前患者的诊断依据（PRD §8.2）。

---

## 4. AI 能力层的降级矩阵

| 能力 | 生产实现 | 回退实现 | 回退后的差异 |
|---|---|---|---|
| 病灶检测 | YOLOv8-x + SAHI | 基于颜色/形态学的确定性检测 | 检出率下降，链路与 UI 不变 |
| 分级 | ConvNeXt-B（序数头） | 基于回退检测统计的分布 | 概率非临床意义 |
| 分割 | SegFormer-B3 | 检测框面积近似 | 仅用于面积估算展示 |
| 向量化 | bge-m3 (sentence-transformers) | 内置 TF-IDF + 余弦 | 召回下降，命中口径变窄 |
| LLM 生成 | Qwen2.5-32B / 任意 OpenAI 兼容端点 | 模板引擎 | 行文固定，但引用与结构完整 |

回退时 `finding.engine` 字段记录实际引擎，`/api/v1/health` 的 `engines` 反映当前状态。
**这让"跑不起来"和"跑起来了但精度不够"变成可区分的两件事。**

---

## 5. 数据模型要点

| 表 | 用途 | 关键约束 |
|---|---|---|
| `exam_orders` | 检查单 | `status` 状态机；`risk_score` 决定复核排序 |
| `image_assets` | 影像 | 存 `preprocessing`（视盘/黄斑/象限/黑边裁剪框）与 `quality`（IQA 全量结果） |
| `inference_results` | 结构化 finding | `rule_evidence` 存完整判定树输出；`engine` 标记实际引擎 |
| `reports` | 报告 | `content_hash` + `signature_hash`；`citations` 存引用三元组 |
| `review_records` | 复核动作 | `ai_grade` / `final_grade` 双值，用于偏差分析 |
| `deviation_samples` | 偏差样本池 | `high_value` 标记"AI 判轻医师判重" |
| `knowledge_entries` | 知识条目 | 元数据缺失禁止发布（`validate_entry_metadata`） |
| `audit_logs` | 审计 | 哈希链 |
| `model_registry` | 模型版本登记 | 支撑 FR-10-04 完整复现 |

患者敏感字段（姓名/身份证）以 AES-256-GCM 加密存储（`encrypt_field`），EMPI 用 SHA-256 哈希做去重键。

---

## 6. 前端结构

| 页面 | 对应 PRD | 说明 |
|---|---|---|
| `LoginPage` | — | 多角色演示账号下拉 |
| `WorklistPage` | FR-7-01 | 待复核队列，按风险分排序，低置信置顶 |
| `CapturePage` | FR-1/FR-2 | 创建检查单 → 上传 → 质控 → 推理 |
| `ReviewPage` | FR-7-02 | **一屏三栏**：影像+叠加 / 分级+依据 / 报告+引用+签名 |
| `KnowledgePage` | FR-6 | 问答、检索调试、条目清单 |
| `QualityPage` | FR-9 | 一致性、漂移、漏诊复盘、审计链校验 |
| `Patient3DPage` | FR-12 | 3D 眼球 + 患教解释 |

`FundusViewer` 支持画布内点击反查最近病灶与列表点击定位的双向联动（FR-3-04）。
`Eyeball3D` 用 Three.js 参数化生成眼球（巩膜壳 + 视网膜面 + 视神经 + 象限分区线），
**零外部资产依赖**；WebGL 不可用时降级提示而非白屏（FR-12-07）。

---

## 7. 合规实现清单

| PRD 合规要求 | 实现 |
|---|---|
| 不构成诊断 | 全站免责条；报告模板 `compliance_note`；3D 模块无诊断接口 |
| 数据域隔离 | `assert_org_scope()`；RAG 命名空间按 access_level 过滤 |
| 角色权限（RBAC） | `require_roles()` + `ROLE_PERMISSIONS`（高角色可代行低角色）；完整矩阵见 `tests/test_rbac.py` |
| 审计不可篡改 | 哈希链 + `verify_chain()` |
| 日志留存 ≥3 年 | `settings.audit_retention_years`；导出动作进审计 |
| 展示脱敏 | `mask_name()`；患者列表返回 `name_masked` |
| 3D 不出测量值 | `mapping.py` 只输出归一化球面坐标 + 畸变声明 |
| 指南版权 | 知识条目强制携带 `source_doc`/`version`/`effective_date`；K9 不可作报告依据 |
| 数值一致性 | 数字白名单校验 |
| 断言词管控 | 词表约束 + 替换 |
| 引用强制 | 无引用段不生成；报告完整率校验阻断签发 |
| 可复现 | 报告绑定 `kb_version` + `model_version`；知识库快照哈希 |

### 7.1 RBAC 的判定语义

`ROLE_PERMISSIONS` 表达的是"高角色可代行低角色"的**包含关系**：

```
OPHTHALMOLOGIST -> {TECHNICIAN, PRIMARY_DOCTOR, OPHTHALMOLOGIST, READING_CENTER_DOCTOR}
```

所以眼科医师可以调用需要 `PRIMARY_DOCTOR` 权限的端点（可代全科开单），
但全科医师**不能**调用需要 `OPHTHALMOLOGIST` 权限的端点（不能复核签名）。

判定条件是：

```python
allowed = ROLE_PERMISSIONS.get(user.role, set())
if not any(r in allowed for r in roles):
    raise HTTPException(403, "权限不足")
```

> **历史缺陷（已修复）**：早期写法额外叠加了 `user.role not in ROLE_PERMISSIONS[user.role]`，
> 而该集合恒含角色自身，条件恒为假 —— 权限检查形同虚设，任何登录用户都能访问
> 审计日志、质控看板与模型注册表。现已修正，完整矩阵固化在 `tests/test_rbac.py`（42 组断言）。

---

## 8. 后续演进建议（按优先级）

1. ~~**接入真实权重与注册数据集**：这是从"工程骨架"到"可注册产品"的唯一硬门槛~~ → **机制已建成**（见 §9），**剩下的是放入真实权重与真实注册数据集**
2. ~~**知识库正式化**：医学部逐条录入授权指南原文 + 双人复核发布 + 定期复审~~ → **机制已建成**（见 §10），**剩下的是医学部逐条录入授权指南原文**
3. ~~**Alembic 基线**：接管 schema 管理~~ → **机制已建成**（见 §11），**剩下的是后续每次改表都走迁移流程**
4. ~~**Milvus/pgvector 接入**：`rag/store.py` 的 `KnowledgeIndex` 已抽象为可替换接口~~ → **机制已建成**（见 §12），**剩下的是部署真正的向量库并做容量规划**
5. ~~**Redis 任务队列**：把推理改为异步任务 + SSE 推送~~ → **机制已建成**（见 §14.1），**剩下的是 WebSocket 替代 SSE + 横向扩缩容**
6. ~~**患者端 H5**：后端患者侧接口已就绪~~ → **患者端后端 + 本仓库 H5 落地页已建成**（`/patient/report?token=...`，见 §14.2），**剩下的是短信网关（外接）**
7. ~~**真实 PACS 联调**：DICOM SCP（pynetdicom）+ HL7 MLLP~~ → **机制已建成**（C-STORE 见 §14.4、C-FIND 工作列表见 §14.5），**剩下的是与真实 HIS/PACS 对字段布局并完成验收测试**
8. ~~**模型校准**：接入 ECE/可靠性曲线，用真实复核数据做温度标定~~ → **机制已建成**（见 §14.3），**剩下的是接入真实复核数据**

> **2026-12-01 补充**：§8 的八项说的是"机制建成"。但一次专门的审计发现，
> 有三项**机制存在但从未被接线** —— 字段在、函数在、文档在，
> 但运行时永远不会触发。已补齐，见 [§15](#15-补齐声明了但没接线的三项2026-12-01)：
>
> | 项 | 缺陷 | 现状 |
> |---|---|---|
> | 二次验证 | `must_2fa` 字段从未被登录流程读过 | 两步登录已落地（56 例测试） |
> | 失访预警 | `overdue_plans()` 全仓库零调用 | 三层接线已落地（31 例测试） |
> | CI | 文档写着"已接入"，仓库里没有任何配置 | 真实流水线已落地（含迁移漂移与语料校验） |

---

## 9. 模型注册与上线闸门（FR-10-04）

> 这是 §8 第 1 项的**机制实现**。仓库中已经具备"权重登记 -> 数据集评测 ->
> 闸门判定 -> 上线"的整条链路与全部代码；**尚未放入的是真实权重与真实注册数据集**。

### 9.1 三条设计约束

1. **权重必须显式登记**：`models/manifest.json` 里没有登记的权重不会被加载。
   杜绝"文件名对了就用"——加载什么、用哪个版本、类别怎么映射，全部可审计。
2. **完整性校验**：登记的 `sha256` 与实际文件不符时**拒绝加载**，回退到启发式实现。
   权重被替换/截断却仍按旧版本号上报，是典型的审计事故。
3. **上线必须过闸门**：模型注册后状态为 `shadow`，只有闸门全部通过才能提升为 `active`。
   闸门判据来自注册数据集上的真实评测，**不接受手工填写的 metrics**。

### 9.2 权重清单

`models/manifest.json`：

```json
{
  "weights": [
    {
      "task": "detect",
      "name": "dr_detector",
      "version": "v0.1.0",
      "path": "detector/yolov8x_dr.pt",
      "framework": "ultralytics",
      "sha256": "c92d7aa8...",
      "class_map": { "0": "MA", "1": "HE", "2": "EX", "3": "SE", "4": "IRMA", "5": "NV" },
      "meta": { "imgsz": 1024, "conf": 0.15, "iou": 0.5 }
    }
  ]
}
```

- `class_map`：模型原生类别 id -> PRD 病灶类型。未覆盖的类别 id 会记入日志告警。
- 仓库内自带的权重文件是**占位文件**，只用于打通链路，不是真实模型。

### 9.3 注册数据集

`datasets/manifest.json` 声明数据集，标注为 JSONL：

```json
{ "image": "train/0001.jpg", "eye": "R", "dr_grade": 2,
  "lesions": [{"type": "HE", "x": 100, "y": 200, "w": 8, "h": 6}],
  "patient_id": "p0001" }
```

校验器（`app/registry/dataset.py`）会检查：

| 检查项 | 级别 | 说明 |
|---|---|---|
| `split_leakage_patient` | **error** | 同一 `patient_id` 跨划分 —— 训练/验证/测试必须按患者隔离 |
| `duplicate_image` | **error** | 同一图像内容（sha256）重复出现 |
| `image_missing` | **error** | 标注指向的图像文件不存在 |
| `invalid_grade` / `invalid_eye` | **error** | 标签取值越界（分级 0..4，眼别 R/L/U） |
| `missing_test_split` | **error** | 没有 test 划分，无法做无偏评测 |
| `no_referable_samples` | warning | 无 referable 样本，漏诊率无从评估 |

### 9.4 评测指标与上线闸门

| 指标 | 用途 | 门槛（`DR_GATE_*`） |
|---|---|---|
| QWK | 分级一致性（有序标签用加权 Kappa） | ≥ 0.75 |
| referable 灵敏度 | **漏诊风险**（≥中度 NPDR 是否被认出） | ≥ 0.85 |
| referable 特异度 | 误报率 | ≥ 0.85 |
| ECE | 置信度是否可信 | ≤ 0.15 |
| 数据集规模 | 评测基础 | ≥ 1000 样本 |

另附病灶检测指标（IoU≥0.3 匹配，按类型分列 precision/recall/F1）与 5×5 混淆矩阵。

**任一项不通过即阻断**，并给出可操作的说明（缺什么、差多少）：

```
闸门未通过，禁止上线: qwk: QWK 0.0294 低于门槛 0.75;
referable_specificity: referable 特异度 0.0 低于门槛 0.85（误报过多）
```

### 9.5 使用流程

```bash
# 1. 准备权重与清单
#    权重放到 models/{detect,grade,segment}/，在 models/manifest.json 登记
#    填上 sha256（shasum -a 256 <file>）
python -m app.registry weights      # 校验清单：文件是否存在、sha256 是否匹配

# 2. 准备注册数据集并在 datasets/manifest.json 中登记
python -m app.registry datasets     # 校验：划分泄漏 / 图像缺失 / 标签非法

# 3. 评测（走真实推理链路，不是手填指标）
python -m app.registry evaluate <dataset>

# 4. 注册（状态 = shadow）
python -m app.registry register <dataset> --task grade

# 5. 过闸门后上线；不过闸门会被拒绝并说明原因
python -m app.registry promote <name> <version> <task>
python -m app.registry disable <name> <version> <task>
```

需要一条可复现的链路验证数据集时：

```bash
python -m app.registry.mkdata --out datasets/synthetic --n 200
```

> 生成的是**合成数据**，只用于验证链路可跑通，**评测结果无临床意义**，
> 不可用于任何注册或上线决策。

### 9.6 HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/registry/weights` | 权重清单健康度 |
| GET | `/api/v1/registry/datasets` | 数据集清单与校验结果 |
| POST | `/api/v1/registry/datasets/{name}/validate` | 重新校验数据集 |
| GET | `/api/v1/registry/models` | 已注册模型（含闸门结果） |
| GET | `/api/v1/registry/current` | 当前生效的模型版本 |
| POST | `/api/v1/registry/models/{name}/{version}/{task}/status` | 状态迁移（`active` 强制复核闸门） |
| POST | `/api/v1/registry/weights/reload` | 按清单热加载权重 |

### 9.7 诚实的引擎上报

`/api/v1/health` 的 `engines` 字段区分三件事：

```json
{
  "grader": "heuristic",
  "weight_registered": { "grader": true },
  "runtime_ready":    { "grader": false }
}
```

**权重登记了但推理栈没装（缺 torch/ultralytics/onnxruntime），或 sha256 校验失败
—— 这两种情况下跑的是启发式回退，引擎必须报 `heuristic`，
`model_version` 必须报 `heuristic-fallback`。**

不能让审计记录看起来像用了真模型。这是"跑起来了"与"跑通了但精度不够"
必须可区分的地方 —— 前者是工程状态，后者是临床状态。

### 9.8 代码位置

| 模块 | 职责 |
|---|---|
| `app/registry/weights.py` | 权重清单解析、sha256 校验、可用性解析、类别映射 |
| `app/registry/dataset.py` | 数据集清单解析、划分泄漏检测、摘要统计 |
| `app/registry/evaluate.py` | QWK / referable 指标 / IoU 检测指标 / ECE / 闸门判定 |
| `app/registry/service.py` | 注册到 `model_registry`、状态迁移、审计 |
| `app/registry/cli.py` | 命令行入口 |
| `app/registry/mkdata.py` | 合成数据集生成（仅供链路验证） |
| `app/api/v1/endpoints/registry.py` | HTTP 接口 |

---

## 10. 知识库正式化机制（FR-6-02 / FR-6-07）

> 这是 §8 第 2 项的**机制实现**。仓库中已经具备"录入 → 提交复核 → 双人复核 →
> 发布 → 定期复审 → 版本快照"的整条链路与全部代码；
> **尚未放入的是医学部基于获授权指南原文的逐条录入**。

### 10.1 为什么要有机制层

「知识库正式化」这句话包含两件事：**内容**（谁写的、依据哪份原文）与
**流程**（怎么审、谁批、什么时候复查）。

内容是医学部的事，工程负责不了也不该假装能负责。但流程是可以被工程**强制**的 ——
而且必须强制：如果"一个人改个数字就上线"是可能的，那么"知识库是正式化的"这句话
就只是一句口号，报告里的引用看起来很正式，实际上没人真正审核过它。

所以这一节做的全部是**把口号变成不可绕过的约束**。

### 10.2 五条硬约束

| 约束 | 为什么 | 实现位置 |
|---|---|---|
| **双人复核** | 单人批准的知识条目，等于没有审核 | `collect_review_state()` 统计有效通过人数，`< 2` 拒绝发布 |
| **职责分离** | 自己录入自己审批 = 没有审核 | `record_review()` 拒绝录入人审批自己的条目 |
| **医师复核** | 医学结论性内容不能由非医学人员放行 | K1/K2/K3/K6/K7/K9 至少 1 名医师通过 |
| **内容绑定** | "审过 A、改成 B、直接上线"是真实事故路径 | 复核记录存 `content_hash`，内容一改旧记录立即失效 |
| **到期复审** | 指南会更新，过期的依据不能继续用 | `next_review_date` 逾期 → 检索层直接排除 |

### 10.3 内容绑定：为什么用哈希

复核记录若只记"某某人批过这条"，那么条目内容被改动后，
历史通过记录依然显示"已通过"—— 审阅人看到的其实不是现在生效的内容。

因此复核时记录当时的 `content_hash`（覆盖 domain / title / content / clause_no /
source_doc / version / effective_date / expiry_date / access_level）。
聚合复核状态时，只统计**哈希与当前内容一致**的通过记录。

效果：条目一改，有效通过数立即归零，必须重新走双人复核。
测试 `test_content_change_invalidates_approvals` 固化了这个行为。

### 10.4 状态机

```
draft ──提交复核──> review ──双人通过──> active ──废弃──> deprecated
  ^                   │                     │
  └──────退回修改─────┴─────退回修改────────┘
```

迁移定义在 `app/kb/service.py::ALLOWED_TRANSITIONS`，与模型注册的状态机同构：
显式、单向、可审计。`deprecated` 不物理删除 —— 历史报告的依据段必须仍可复现。

### 10.5 到期复审如何生效

复审不是靠人记得做，而是靠**检索层自动排除**：

- 条目发布时按域写入 `next_review_date`（周期见 `knowledge/manifest.json`）
- `KnowledgeIndex._filter()` 在**语义排序之前**就排除 `next_review_date < 今天` 的条目
- `query_by_rule()` 同样排除 —— 所以逾期条目**不得作为报告依据**

排除发生在硬过滤阶段，意味着逾期条目根本不会进入 top-k，
不会挤掉其他相关结果，也不会被 LLM 当成依据。

### 10.6 版本快照与历史可复现

FR-6-07 要求可复现任意历史报告的依据段。`KnowledgeSnapshot` 保存的不只是
索引哈希，而是**当时全部生效条目的内容副本**（`payload` 列）。

条目后来被废弃或改写后，快照仍能取回当时的原文 —— 报告的依据可被第三方核对。
`test_snapshot_reproduces_historical_entry` 固化了这个行为。

### 10.7 治理清单：来源授权

`knowledge/manifest.json` 登记**获授权的来源文档**。语料中的每条 `source_doc`
必须在清单内，否则无法证明版权与医学来源合法（PRD §16 R6）。

**未登记 = 未授权**（默认拒绝，不是默认放行）。`python -m app.kb validate`
会报出未登记来源、缺元数据、缺复审日的条目，退出码非 0，可直接挂 CI。

### 10.8 命令行

```bash
python -m app.kb manifest     # 查看治理清单
python -m app.kb validate     # 校验语料与清单一致性
python -m app.kb governance   # 数据库侧治理现状
python -m app.kb due          # 到期需复审的条目
python -m app.kb snapshot     # 创建版本快照
python -m app.kb import       # 语料导入数据库（草稿态）
python -m app.kb export       # 导出当前索引为语料基线（--out 指定路径）
```

> `export` 是 `import` 的逆操作。导出**不含 `status`** ——
> 语料文件是基线，状态由数据库决定；把状态写进基线会让下次 `import`
> 把这些条目当成「已存在」而跳过，「到底复核过没有」这个问题就被掩盖了。
> 详见 §13.7。

### 10.9 HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/kb/entries` | 新建（草稿态，记录录入人） |
| POST | `/api/v1/kb/entries/{id}/submit` | 提交复核（元数据不全则拒绝） |
| POST | `/api/v1/kb/entries/{id}/review` | 复核意见（approve / reject） |
| GET | `/api/v1/kb/entries/{id}/reviews` | 复核状态（谁批了、还差几个） |
| POST | `/api/v1/kb/entries/{id}/publish` | 发布（双人复核不满足则 409） |
| POST | `/api/v1/kb/entries/{id}/send-back` | 退回修改 |
| POST | `/api/v1/kb/entries/{id}/deprecate` | 废弃 |
| POST | `/api/v1/kb/entries/{id}/renew-review` | 复审续期（同样要双人） |
| GET | `/api/v1/kb/review-due` | 到期需复审清单 |
| GET | `/api/v1/kb/governance` | 治理现状汇总 |
| POST | `/api/v1/kb/snapshots` | 创建版本快照 |
| GET | `/api/v1/kb/snapshots/{sid}/entries/{eid}` | 取回快照中的历史条目 |

### 10.10 代码位置

| 模块 | 职责 |
|---|---|
| `app/kb/service.py` | 双人复核、职责分离、内容哈希绑定、到期复审、快照、治理报表 |
| `app/kb/manifest.py` | 治理清单解析、语料与清单一致性校验 |
| `app/kb/cli.py` | 命令行入口 |
| `app/api/v1/endpoints/rag.py` | HTTP 接口 |
| `tests/test_kb_governance.py` | 机制层测试（19 例） |
| `tests/test_kb_api.py` | 接口层测试（10 例） |

### 10.11 诚实的边界

**这套机制保证的是"流程不能被绕过"，不保证"内容是医学正确的"。**

- 语料仍是**工程演示语料**，不是正式注册版本
- 双人复核可以由两个人机械地完成 —— 它保证的是**责任分离与留痕**，不是医学质量
- 真正的内容质量由医学部负责，工程侧无法代替
- `sources` 清单登记的是"这份来源可以录入"，不代表本仓库已取得全部授权

生产落地还需要：审批工作流接入（企微/钉钉/邮件）、复审提醒（定时任务）、
快照转对象存储并 WORM 留存。

---

## 11. 数据库 schema 管理（Alembic 接管）

> 这是 §8 第 3 项的**机制实现**。schema 已从 `Base.metadata.create_all`
> 迁移到 Alembic 独占管理：基线脚本已生成，漂移检测已接入 CI，
> 启动路径、容器编排与 AutoDL 部署脚本都已切到迁移通道。

### 11.1 为什么必须换掉 `create_all`

`create_all` 在这个项目里不只是"方便"，它是**一个会伪装成正常工作的故障源**：

`create_all` 只保证"表存在"，不保证"表结构和代码一致"。它按 ORM 当前状态建表，
**完全不参照迁移历史**。这带来两个后果：

1. **迁移基线会悄悄失真。** 某次有人改了模型但忘了写迁移，本地 `create_all`
   把新结构直接建出来，测试全绿 —— 但 `alembic revision --autogenerate`
   此时会认为"库已经是最新的"，生成空迁移。真正的变更从此没有进入版本历史，
   而生产库跑的还是旧结构。
2. **改表没有可回退路径。** `create_all` 只增不减：它**不会**删除模型里已经
   移除的列，也无法做数据迁移。生产环境上一个删列操作在 `create_all` 下
   是无法表达、无法回滚、无法追溯的。

所以本项目把 `create_all` 从生产路径里**彻底移除**，并用一条 AST 级别的
测试用例（`test_no_create_all_in_app_source`）防止它被"顺手写回来"。

### 11.2 三种启动模式

schema 什么时候迁移，是一个**有后果的部署选择**，不是实现细节。
由 `DR_AUTO_MIGRATE` 决定：

| 取值 | 行为 | 适用场景 |
|---|---|---|
| `off` | 只校验；schema 落后则**启动失败** | **生产 / 多副本**（推荐） |
| `auto` | 自动 `upgrade head` | 本地开发、单副本 AutoDL（默认） |
| `always` | 无条件升级 | 容器的一次性迁移任务 |

**`off` 模式下发现落后必须失败，而不是继续跑。** 让应用在旧 schema 上跑起来，
比启动失败危险得多 —— 它会写出脏数据，而且报错点离根因很远。

**生产多副本必须用 `off`。** 多个副本同时启动时自动迁移会争抢 DDL 锁：
PostgreSQL 上表现为一个副本成功、其余卡在 DDL 等待，或者更糟 —— 交错执行
两个不同的 DDL 变更。这个问题很难复现，但一旦发生就是生产事故。

`docker-compose.yml` 里因此拆出了一个独立的 `migrate` 一次性服务：

```yaml
migrate:                       # 一次性任务，跑完即退出
  command: ["python", "-m", "app.migrate", "upgrade", "head"]
api:
  environment:
    DR_AUTO_MIGRATE: off       # 只校验，不修改
  depends_on:
    migrate:
      condition: service_completed_successfully
```

### 11.3 漂移检测：CI 的守门条件

"模型改了但忘了写迁移"是这类项目里最常见、也最难在评审中发现的失误。
本项目用 Alembic 的 autogenerate 比较机制把它变成**可自动检测**的：

```bash
python -m app.migrate check
```

- 无漂移 → 退出码 0
- 有漂移 → 退出码 1，并列出具体差异（缺表 / 多列 / 类型不符）

这条命令同时被挂在三处：

| 位置 | 形式 |
|---|---|
| `tests/test_migrations.py` | `test_schema_drift_clean_after_migration` —— 迁移后必须零漂移 |
| `Makefile` | `make migrate-check` |
| `deploy/entrypoint.sh` | 容器启动时迁移后立即复检 |
| `GET /api/v1/ops/schema` | 运维/审计可查当前 revision 与漂移状态 |

漂移检测用的是**同一套** `include_object` / `compare_type` 配置
（`app/core/migrations.py` 与 `alembic/env.py` 保持一致），
所以它报出来的问题和 `autogenerate` 会生成的内容不会打架。

### 11.4 基线与版本历史

`backend/alembic/versions/0001_baseline_baseline_schema.py` 是全量建表基线，
一次性建出 16 张业务表。命名用可读的 `0001_baseline` 而不是随机哈希 ——
版本历史是运维要读的东西，`0001_baseline` 比 `886512f9b2de` 有用得多。

基线的 `downgrade` 是**完整的**（逐表 drop + 逐索引 drop），不是留空。
`downgrade base` 后必须只剩 `alembic_version` —— 测试
`test_migration_round_trip_upgrade_downgrade` 固化了这一点。
留空的 downgrade 会让"回退"这个动作变成"只回退了一半"，比不能回退更糟。

### 11.5 双方言支持

SQLite 与 PostgreSQL 的 DDL 能力不同：

- SQLite 不支持大部分 `ALTER` → `render_as_batch=True`（batch 模式包装）
- PostgreSQL 的 `Enum` / `JSON` / `SERIAL` 与 SQLite 不同 → 迁移脚本必须两边都能跑

因此基线迁移**不写死方言**：类型都用 SQLAlchemy 的通用类型，由方言决定落地形式。
CI 用离线模式验证 PostgreSQL DDL 能正确生成（不需要真的 PG 服务器）：

```bash
python -m app.migrate upgrade head --sql    # 生成 PostgreSQL DDL 文本
```

测试 `test_postgres_ddl_generates_offline` 断言生成的 SQL 里有正确的
`CREATE TYPE ... AS ENUM`、外键约束与 17 张表。

**一个容易被忽略的细节**：`alembic/env.py` 必须只 import `app.core.base`
（拿 `Base.metadata`），**不能** import `app.core.db`（那会创建引擎，
进而要求目标数据库的驱动已安装）。否则生成 PostgreSQL DDL 时会
`ModuleNotFoundError: No module named 'psycopg'` —— 测试
`test_postgres_offline_mode_does_not_need_driver` 守住这一点。

### 11.6 URL 不写死在 ini 里

`alembic.ini` 里的 `sqlalchemy.url` 是**占位符**（`driver://user:pass@localhost/dbname`），
真实 URL 来自应用配置（`DR_DATABASE_URL`）。

理由：同一套迁移脚本要能在 SQLite（本地）、PostgreSQL（生产/AutoDL）、
甚至 CI 的临时库上跑，URL 不该被 ini 锁死。
`env.py` 里的判定顺序是：

1. 调用方显式传入的 URL（`app.core.migrations.upgrade(url=...)`）—— 优先
2. `settings.database_url`
3. ini 占位符 —— 视为未配置

### 11.7 命令行

```bash
python -m app.migrate status      # 当前 revision / head / 是否最新
python -m app.migrate upgrade      # 升到 head
python -m app.migrate downgrade -1 # 回退一级
python -m app.migrate check        # 漂移检测（CI 守门，漂移时退出码 1）
python -m app.migrate revision -m "add xxx"   # 改了模型后生成迁移
```

Makefile 封装为 `make migrate` / `make migrate-status` / `make migrate-check` /
`make migrate-new MSG="..."` / `make migrate-downgrade` / `make migrate-sql`。

### 11.8 部署路径

| 环境 | 迁移执行点 |
|---|---|
| 本地 | `make seed`（`app.seed` 内部幂等升级） |
| Docker Compose | 独立 `migrate` 服务（`service_completed_successfully`） |
| 裸机 / AutoDL | `python deploy/autodl_deploy.py migrate`，或 `make migrate` |
| 容器 entrypoint | `deploy/entrypoint.sh`：等库就绪 → 迁移 → 复检漂移 → 起服务 |

**迁移失败必须让容器启动失败。** `entrypoint.sh` 用 `set -euo pipefail`，
迁移或漂移复检任一失败都不会执行到 `exec "$@"`。让容器带着错误的 schema
跑起来，比让它起不来危险得多。

### 11.9 HTTP 接口

| 方法 | 路径 | 说明 | 权限 |
|---|---|---|---|
| GET | `/api/v1/ops/schema` | 当前 revision / head / 漂移状态 | ADMIN / ALGO_ENGINEER / AUDITOR |

### 11.10 代码位置

| 模块 | 职责 |
|---|---|
| `backend/alembic/env.py` | 迁移环境：URL 解析、batch 模式、漂移比对配置、空迁移拦截 |
| `backend/alembic/versions/0001_baseline_*.py` | 全量建表基线（up + 完整 down） |
| `app/core/base.py` | 声明式基类（与引擎解耦，供迁移环境使用） |
| `app/core/migrations.py` | 程序化迁移入口、漂移检测、三种启动模式 |
| `app/migrate.py` | 命令行入口 |
| `app/api/v1/endpoints/ops.py` | `GET /ops/schema` |
| `tests/test_migrations.py` | 迁移测试（22 例：往返 / 漂移 / 方言 / 防回归） |

### 11.11 诚实的边界

**这套机制保证的是"schema 变更不会绕过版本历史"，不保证"迁移本身写对了"。**

- autogenerate 生成的迁移**需要人工审阅** —— 它不知道数据要怎么转
  （比如"把 `priority` 从 int 改成枚举，旧数据该怎么映射"）
- 涉及数据转换的迁移必须手写，autogenerate 帮不上忙
- 大表上的 DDL（加索引、改类型）在 PostgreSQL 上会锁表，
  生产环境需要评估锁的时间窗或用在线 DDL 工具
- 本项目的迁移只覆盖到基线；**尚未在真实生产数据上做过演练**
  —— 上线前应在生产数据副本上跑一次完整的 upgrade/downgrade 往返


---

## 12. 向量存储接入（pgvector / Milvus）

### 12.1 为什么要有这一层

知识库上千条时，内存里做全量余弦还能扛；到**十万级以上**、或者需要
多副本共享同一份索引时，向量库就是必需的。

但接入向量库时最容易犯的错，是**把过滤逻辑一起搬进向量库**。

「过期条目不得作为报告依据」「复审逾期的条目必须排除」「患者问诊不得
看到医生域内容」—— 这些是 §10 建立的**元数据硬过滤**。一旦把它们
表达成向量库那边的 WHERE 条件，这条约束就变成了「那边写对了没有」，
一个数据库侧的疏忽就会让过期指南原文成为报告依据。

所以本层的分工是明确的：

> **向量库只负责相似度检索。过滤的权威始终在 Python 侧。**

具体做法：

1. `KnowledgeIndex._filter()` 在 Python 侧算出**权威候选集**
2. 向量库侧可以**下推**过滤条件做性能优化（减少召回量）
3. 向量库返回的 id **再与权威候选集求交集**

于是下推条件写错的后果被限定为「召回变少」，而不是「泄露不可见条目」。
`tests/test_vector_store.py::test_pushed_filters_cannot_leak` 用一个
**故意不下推任何过滤**的假后端固化了这一点 —— 它证明这条约束不是口号。

### 12.2 三种后端

| 配置值 | 后端 | 前提 | 适用规模 |
|---|---|---|---|
| `memory`（默认） | 进程内余弦 | 无 | 万级以内、单副本 |
| `pgvector` | PostgreSQL + `vector` 扩展 | PG 有 `vector` 扩展 + 已跑迁移 | 十万级，与业务同库 |
| `milvus` | Milvus 2.x | `pymilvus` + Milvus 服务 | 十万级以上 / 独立扩容 |

选型：

- **pgvector** —— 知识库与业务数据同库，过滤下推能走 SQL，且不需要
  多运维一个服务。知识条目通常在万级以内，HNSW 索引在这个量级完全够用。
- **Milvus** —— 规模更大或需要独立扩缩容时的选择。分布式 ANN 更有优势，
  但多一个需要运维的组件。

### 12.3 过滤下推：优化，不是信任

`SearchFilters` 把过滤条件表达成**与后端无关**的规格，
各后端自己翻译成 SQL / Milvus 表达式：

```python
@dataclass
class SearchFilters:
    domains: list[str] | None = None
    allowed_access_levels: set[str] = field(default_factory=set)
    population: str | None = None
    exclude_deprecated: bool = True
    effective_lte: str | None = None
    expiry_gte: str | None = None
    next_review_gte: str | None = None
    allowed_statuses: set[str] = field(default_factory=lambda: {"active", "review"})
```

pgvector 侧翻成 SQL：

```sql
WHERE domain = ANY(:domains)
  AND access_level = ANY(:access_levels)
  AND status = ANY(:statuses)
  AND (expiry_date IS NULL OR expiry_date >= :exp_gte)
  AND (next_review_date IS NULL OR next_review_date >= :nrd_gte)
```

两处容易写错、值得单独说明的语义：

- **空 `population` 表示「适用于所有人群」**，不是「不适用任何人群」。
  权威过滤（`_filter()`）是这个语义，下推必须跟上 —— 写成「空即排除」
  会漏召回；写成「空即通过」会多召回（但多召回由交集兜住）。
- **`next_review_date` 也要下推**，不只是 `expiry_date`。到期复审是
  §10 引入的独立约束，漏掉它会让复审逾期的条目被优先召回。

### 12.4 确定性降级

选了 pgvector 但连不上库时，**检索仍然工作**（走内存索引），
但健康检查必须如实上报：

```json
{
  "configured_backend": "pgvector",
  "effective_backend": "memory",
  "degraded": true,
  "degraded_reason": "pgvector 不可用: ..."
}
```

「配置的后端」与「实际生效的后端」分开报，是这套降级的关键 ——
如果只报一个字段，运维看到 `pgvector` 就以为向量库在正常工作了。

降级路径覆盖三种情况：

| 情况 | 行为 |
|---|---|
| 后端包没装 | 降级到 memory，报 `degraded` |
| 连不上服务 | 降级到 memory，报 `degraded` |
| 配置值拼错 | 降级到 memory，报 `degraded` |

`python -m app.rag.vectors check` 的退出码非 0 表示「没按配置跑」，
可以直接用作 CI / 部署守门。

### 12.5 pgvector 表由 Alembic 管理

向量表 `kb_vector_entries` **没有 ORM 模型**，但仍由迁移脚本建
（`alembic/versions/0002_kb_vector_entries.py`）—— schema 只能有
**一个**来源。自建表会让 autogenerate 检测不到漂移，与 §11 解决的
`create_all` 是同一类问题。

迁移有两个特点：

- **条件执行** —— 只有 PostgreSQL 方言才建表；`CREATE EXTENSION vector`
  失败也不阻断迁移（扩展装不上不该让整个 schema 迁移失败）
- **必须排除在 autogenerate 之外** —— 否则 autogenerate 会认为
  「数据库里有这张表但模型里没有」，生成一个 `DROP TABLE` 的迁移，
  **把生产向量库清空**。`alembic/env.py` 与 `app/core/migrations.py`
  都把 `kb_vector_entries` 加进排除名单。

索引：标量列各一个 B-tree（对应下推条件），向量列一个 HNSW
（`vector_cosine_ops`，对应 `ORDER BY embedding <=> ?`）。

### 12.6 维度一致性

`vector_dim` 必须与 embedding 模型输出维度一致（bge-m3 = 1024）。
不一致会导致写入失败 —— 这是**响亮**的失败，不是静默的错误，
这是有意的：静默截断/填充维度会让检索结果毫无意义却看不出问题。

写入前会做一次显式校验（`check_dimensions()`），错误信息直接指出
`DR_VECTOR_DIM` 与 `embedding_model` 不匹配 —— 而不是让数据库报
`expected 1024 dimensions, not 8`（看不出是哪个环节出的问题）。

**TF-IDF 回退也必须产出固定维度。** 早期实现返回的是变长稀疏列表，
写 pgvector 直接失败；更糟的是位置式余弦的语义本来就是错的。
现在改用**哈希分桶**（hashing trick），详见 §12.11。

### 12.6.1 哈希分桶：为什么不用内置 `hash()`

分桶用 `hashlib.blake2b` 而不是 Python 内置的 `hash()`。

内置 `hash()` 对 `str` 有**随机化种子**（`PYTHONHASHSEED`）——
同一个词在**不同进程**里会落到不同的桶。那意味着：

- 进程 A 写进向量库的向量，在坐标系 1 上
- 进程 B 算出来的查询向量，在坐标系 2 上

两者根本不在同一个空间里，检索结果会莫名其妙地全是噪声，
而且**没有任何报错**。这类 bug 极难排查 —— 因为它看起来像是
"检索质量问题"，而不是"坐标系不一致"。

### 12.7 命令行

```bash
python -m app.rag.vectors status   # 实际生效的后端 + 健康状态
python -m app.rag.vectors sync     # 把当前索引同步到向量库（幂等）
python -m app.rag.vectors prune    # 同步并删除库里多余的条目
python -m app.rag.vectors check    # 校验就绪状态（未就绪则退出码非 0）
```

CLI 的 stdout **只有 JSON**，日志走 stderr —— 这样
`python -m app.rag.vectors check | jq` 才能用。

同步是**幂等**的：按条目内容哈希判断，内容未变的条目跳过写入。

### 12.8 HTTP 接口

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| GET | `/api/v1/kb/vector-store` | ADMIN / ALGO_ENGINEER / AUDITOR / QC_MANAGER | 向量存储状态 |
| POST | `/api/v1/kb/vector-store/sync?prune=` | ADMIN / ALGO_ENGINEER | 同步索引到向量库 |

### 12.9 代码位置

| 路径 | 职责 |
|---|---|
| `backend/app/rag/vectorstore/base.py` | `VectorStore` 协议、`VectorRecord`、`SearchFilters` |
| `backend/app/rag/vectorstore/memory.py` | 内存后端（基准实现） |
| `backend/app/rag/vectorstore/pgvector.py` | pgvector 后端（原生 SQL，过滤下推） |
| `backend/app/rag/vectorstore/milvus.py` | Milvus 后端（标量表达式下推） |
| `backend/app/rag/vectorstore/factory.py` | 后端选择 + 确定性降级 + 健康上报 |
| `backend/app/rag/store.py` | `KnowledgeIndex`：权威过滤 + 向量检索 + RRF 融合 |
| `backend/app/rag/vectors.py` | 命令行入口 |
| `backend/alembic/versions/0002_kb_vector_entries.py` | 向量表迁移（PG 方言条件执行） |
| `backend/tests/test_vector_store.py` | 向量存储单元测试（45 例） |
| `backend/tests/test_vector_store_integration.py` | **真实向量库集成测试**（21 例，需 Docker） |
| `backend/tests/test_config.py` | 配置与路径解析测试（7 例） |

### 12.10 真实验证（pgvector + Milvus）

这一层是在**真实 PostgreSQL + pgvector 0.8.7** 和 **Milvus 2.4.13**
上跑出来的，不是"应该能跑"的推断。

**pgvector**：

```bash
docker run -d --name dr-vs-pg -p 55432:5432 \
  -e POSTGRES_USER=drtest -e POSTGRES_PASSWORD=drtest \
  -e POSTGRES_DB=drtest pgvector/pgvector:pg16

cd backend
DR_TEST_PG_URL="postgresql+psycopg://drtest:drtest@127.0.0.1:55432/drtest" \
  pytest tests/test_vector_store_integration.py -v
```

**Milvus**：

```bash
docker run -d --name dr-vs-milvus -p 19530:19530 -p 9091:9091 \
  -e ETCD_USE_EMBED=true -e ETCD_DATA_DIR=/var/lib/milvus/etcd \
  -e COMMON_STORAGETYPE=local \
  --entrypoint /milvus/bin/milvus milvusdb/milvus:v2.4.13 run standalone

DR_TEST_MILVUS_URL="http://127.0.0.1:19530" \
  pytest tests/test_vector_store_integration.py -v
```

> Milvus 的镜像需要显式指定 entrypoint —— `milvusdb/milvus:v2.4.13`
> 的默认 entrypoint 只有 `/tini`，直接 `docker run` 会打印 tini 的帮助信息。

覆盖：迁移建表（含 HNSW 索引）、写入与读回、幂等 upsert、删除、
相似度排序、四类硬过滤（过期 / 复审逾期 / 权限 / 人群）下推、
端到端检索的**无泄露**断言、以及下推边界不过严的**召回**断言。

**不设置 `DR_TEST_PG_URL` / `DR_TEST_MILVUS_URL` 时自动跳过**，
常规 CI 不受影响，但部署前应当显式跑一次。

### 12.11 真实验证发现的七个 bug

这一节值得单独写 —— 因为它们**全部**躲过了单元测试，
只有连上真实服务才暴露。它们的共同特征是：
**内存后端对维度、SQL / 表达式语义、边界计算、异步写入都不敏感。**

#### 1. TF-IDF 回退产出变长稀疏向量（写入必失败）

原实现返回"只含出现过的词"的稀疏列表，长度随文本变化
（实测 8 维 vs 27 维）。后果有两个：

- 写 pgvector 直接失败：`expected 1024 dimensions, not 8`
- **更糟**：位置式余弦是错的 —— 列表下标取决于词在本文中的出现顺序，
  两段文本的第 i 个元素根本不是同一个维度，相似度毫无意义

修法：改用**哈希分桶**（hashing trick），固定维度、语义稳定。
分桶用 `hashlib.blake2b` 而不是内置 `hash()` ——
后者对 str 有随机化种子（`PYTHONHASHSEED`），**每次进程启动词元落到
不同的桶**，向量库里的旧向量与新查询向量不在同一个坐标系，
检索结果全是噪声且**没有任何报错**。

#### 2. 查询向量与库存向量维度不一致（检索静默降级）

嵌入模型换了但库里的旧向量还没重建时，查询向量与库存向量维度不同。
原实现直接把它发给后端，后端报 `different vector dimensions 1024 and 7`，
捕获后降级到内存检索 —— 但**日志里没有任何线索指向真正的成因**。

修法：检索前先比对维度（`_stored_vector_dim()`），
不一致时明确告警并降级到内存检索。

#### 3. 过滤下推的日期边界比权威过滤更严（少召回，且很隐蔽）

这是**我自己引入的 bug**，而且是概念性的。

权威过滤用的判据是 `effective_date <= today` / `expiry_date >= today` /
`next_review_date >= today`。而下推边界是从**候选集**反推的
（`max(候选的 effective_date)` 等）—— 候选集**已经**被 `today` 过滤过了，
在它上面取 max/min 得到的是一个**比 `today` 更严**的边界。

例：两个候选的 `next_review_date` 是 2026-12-01 与 2027-06-01，
权威条件两者都合法；但下推 `>= max = 2027-06-01` 会把 2026-12-01 那条
**误排除**。

这个 bug 特别危险，因为它**不报错**、不泄露、检索照常返回结果 ——
只是少了召回，而且条目"确实在库里、也确实没过期，只是没进 top-k"，
排查起来极其困难。

修法：下推边界**直接用 `today`**，与权威过滤逐字一致。
同理 `population` 改为取**请求里的值**，不再从候选集反推。

#### 4. upsert 返回"尝试写入数"而非"实际变更数"

`ON CONFLICT ... WHERE content_hash IS DISTINCT FROM ...` 正确地
跳过了未变更的行，但返回值的计数是 `written += 1` ——
把"尝试写入"谎报成"实际写入"。

修法：用 `result.rowcount` 统计**实际变更**的行数。
这一点对调用方很重要：`sync_to_store()` 靠它判断是否需要重建索引。

#### 5. 容器里 `kb_root` 相对路径解析错误（知识库静默为空）

`.env` 里 `DR_KB_ROOT=./knowledge` 是**相对路径**。本地跑没事
（cwd 就是仓库根），但容器里 WORKDIR 是 `/app/backend`，
于是解析成 `/app/backend/knowledge` —— 不存在。

后果特别隐蔽：

- 应用**照样启动成功**
- 日志里只有一行 `knowledge_empty`
- 检索返回空结果
- **所有健康检查都是绿的**（`/api/v1/health` 返回 `status: ok`）

也就是说：一个**完全没有知识库**的部署，看起来一切正常。

修法：所有路径型配置（`kb_root` / `storage_root` / `model_dir` /
`dataset_root`）统一在配置层解析成**基于仓库根**的绝对路径，
不受 WORKDIR 影响。绝对路径原样保留（挂载卷场景需要）。
回归测试见 `backend/tests/test_config.py`。

#### 6. Milvus 写入/删除是异步的 —— 不 flush 检索不到

实测（Milvus 2.4.13）：`upsert` 之后**紧接着** `search`，返回的是
**旧数据甚至空结果** —— 新写的数据还在 growing segment 里，没刷盘。

- `upsert` 后不 `flush` → 紧接着检索查不到刚发布的条目
- `delete` 后不 `flush` → **已删除的指南仍会被检索到**

第二条尤其严重：「已废弃的指南还在报告里出现」是合规事故。

修法：`upsert` / `delete` 之后显式 `flush()`。

#### 7. Milvus 的 `get_collection_stats()` 的 `row_count` 不可信

实测：集合刚写完 6 条，`get_collection_stats()` 仍返回 `row_count: 0`。
那个值是 segment 的**已刷盘行数**，不是逻辑行数。

修法：`count()` 改用 `query` 实际计数。

### 12.12 诚实的边界

**这套机制保证的是「向量库接进来不会削弱硬过滤」，不保证「向量库跑得对」。**

- **pgvector 与 Milvus 两个后端都已在真实服务上验证**（见 §12.10）——
  pgvector 0.8.7、Milvus 2.4.13，覆盖写入、检索、硬过滤下推与召回。
- 向量维度与 embedding 模型的一致性**没有启动期校验**。
  当前靠写入前校验失败来暴露问题（响亮失败，且错误信息明确指向
  `DR_VECTOR_DIM`），但更好的做法是启动时读一次模型维度并比对。
- 内存后端**不持久化**：重启后索引重建。生产用 pgvector / Milvus
  时重建走 `sync_to_store()`，但**没有做增量同步的调度器** ——
  当前靠发布条目时触发 `rebuild_index()`。
- **ANN 的召回不是精确的**：HNSW 索引下 `top-k` 可能漏掉真正的最近邻。
  知识库规模大到需要 ANN 加速时，这个近似误差需要用
  `recall@k` 指标评估（§8 第 1 项的评测框架可以复用）。
- 哈希分桶的 TF-IDF 回退有**轻微的哈希碰撞** ——
  对"召回 + BM25 + 重排"的混合检索可以接受，真正的语义能力要靠
  sentence-transformers。
- **Milvus 的 `flush()` 是同步阻塞的** —— 大批量写入时会拖慢请求。
  生产上应改成「批量写 + 定时 flush」的策略，而不是每批都 flush。

---

## 13. 测试覆盖与补测

### 13.1 为什么突然补测

补测的起因是一次**覆盖率盘点**。结果比预想糟：

| 模块 | 补测前 | 补测后 |
|---|---|---|
| `app/report/service.py` | **26%** | 100% |
| `app/workflow/service.py` | **35%** | 100% |
| `app/quality/service.py` | **18%** | 100% |

这三块恰好是 **PRD §7.6 / §7.8 / §7.10** —— 报告生成、签署工作流、
质控看板，是 SaMD Class III 的**合规核心**。而它们的覆盖率最低。

为什么这么低？因为之前的测试只测了几个纯函数辅助分支，
用的是 `FakeReport` 这类手搓对象 —— **主流程一行都没走到**：

- `generate_report_for_order` 的整个函数体（71-144 行）从未执行
- `apply_review` / `_sign_report` 从未执行
- 所有质控统计公式从未执行

这类代码的特点是：**算错了也不会报错**。报告少一段文字、
漂移告警被吞掉、Kappa 算反了 —— 都不会抛异常，只会让系统
在监管面前给出错误数字。

### 13.2 补测中发现并修复的两个真 bug

补测不是"把覆盖率刷上去"。下面两个是**测试逼出来的真 bug**：

#### Bug 9. `apply_review` 依赖调用方预先迁移状态

`apply_review` 内部要把状态迁到 `ESCALATED`，但状态机里
`DRAFT` 不能直接跳到 `ESCALATED` —— 必须先经 `IN_REVIEW`。

早先的实现依赖 HTTP 端点先做一次 `transition(DRAFT -> IN_REVIEW)`。
这让**服务函数不自洽**：直接调用 `apply_review` 会在 `DRAFT`
状态下抛 409「非法状态迁移」，而这条报错信息完全没指向
"调用前要先转入复核态"这个真实原因。

修法：把这一步收进 `apply_review` 内部。当前状态不是复核态就
先转入复核态（`transition` 幂等，调用方已迁移过也不会重复迁）。

#### Bug 10. 漂移告警的基线窗口包含了近期窗口

`compute_drift_alerts` 里算"修改率突增"需要拿近期窗口和基线窗口
对比。基线窗口本应是**紧邻之前**的一段 `[since - N天, since)`。

早先的实现是：

```python
base_since = since - timedelta(days=since_days)
baseline = db.execute(
    select(ReviewRecord).where(ReviewRecord.created_at >= base_since)
).scalars()
```

那个区间 `[since - 14天, 今天]` 把**近期窗口整个包进去了**。
于是基线里混进近期数据 → 修改率被稀释 → `spike` 偏小。

实测一个具体场景：

```
近期 5 条：3 条 MODIFY   → 近期修改率 0.6
基线 5 条：全 ADOPT      → 真实基线修改率 0.0

修复前：基线 3/10 = 0.3  →  spike = 0.3  →  0.3 > 0.30 为假  →  不告警
修复后：基线 0.0         →  spike = 0.6  →  触发 ✓
```

注意修复前那个 `0.3 > 0.30` —— 恰好**不**大于，
告警被完全吞掉。这种"边界值恰好落在阈值上"的情况，
在真实数据里非常常见（修改率是个分数，0.3 极易命中）。

修法：基线窗口加上上界 `created_at < since`，与近期窗口互斥。

### 13.3 现在的测试结构

| 测试文件 | 用例 | 覆盖什么 |
|---|---|---|
| `test_calibration.py` | 77 | 多类温度标定、ECE/MCE/Brier、可靠性曲线 |
| `test_pacs_integration.py` | 71 | **MLLP 帧切分 / ACK 回发 / HL7 解析 / UID 净化** |
| `test_pacs_wiring.py` | 41 | **HL7 建单 / DICOM 挂图 / 幂等 / 双眼分离 / 健康检查** |
| `test_cfind.py` | 50 | **C-FIND 工作列表：流式状态 / EMPI 匹配 / PHI 脱敏 / 字符集声明 / 真 SCU→SCP 端到端** |
| `test_two_factor.py` | 57 | **TOTP（RFC 4226 向量）/ 两步登录 / 挑战一次性 / 防重放 / 密钥加密存储** |
| `test_adapters.py` | 54 | **ORU 构造与转义 / FHIR R4 资源 / EMPI 域分隔 / 幂等键** |
| `test_dicom_scp.py` | 27 | **C-STORE SCP：落盘 / 幂等 / 真 SCU→SCP 端到端** |
| `test_patient_portal.py` | 62 | **患者端令牌 / 越权隔离 / 隐私不泄露 / 篡改检测** |
| `test_report_workflow.py` | 62 | 报告三档文本、内容哈希、签名、状态机、双人复核、偏差样本 |
| `test_followup_overdue.py` | 33 | **失访预警：幂等扫描 / 去重 / 文本脱敏 / 端点鉴权 / 调度器清理** |
| `test_encryption.py` | 38 | **敏感字段加密回环 / 篡改检出 / 兜底路径可逆** |
| `test_workers_queue.py` | 58 | 队列、Worker、SSE 进度事件 |
| `test_vector_store.py` | 45 | 向量存储接口与过滤下推 |
| `test_rbac.py` | 42 | 角色权限矩阵 |
| `test_registry.py` | 47 | 权重清单、数据集、评测、晋级闸门、**输入尺寸来自清单** |
| `test_quality.py` | 32 | 一致性指标、Kappa、PSI、漂移告警、漏诊复盘、效能 |
| `test_migrations.py` | 28 | Alembic 迁移与漂移检测 |
| `test_vector_store_integration.py` | 21 | **真 pgvector + 真 Milvus**（需 Docker） |
| `test_kb_governance.py` | 19 | 双人复核、职责分离、版本快照 |
| `test_api.py` / `test_rag.py` | 16 / 16 | 端点与检索 |
| `test_grading.py` | 12 | 分级规则 |
| `test_async_inference.py` | 12 | 异步推理端点 |
| `test_workflow.py` / `test_worker_cli.py` | 11 / 11 | 工作流辅助函数、Worker CLI |
| `test_kb_api.py` / `test_imaging.py` | 10 / 10 | 知识库端点、影像预处理 |
| `test_config.py` | 7 | 路径解析 |

**834 通过 + 35 跳过（需 Docker / 外部服务）**，lint 干净。

> **2026-11-30 第二轮补测后**：**1029 通过 + 35 跳过**，
> 新增 195 个用例（详见 §13.5）。
>
> **2026-12-01 三项补齐后**：**1117 通过 + 35 跳过**，
> 新增 `test_two_factor.py`（57 例）与 `test_followup_overdue.py`（32 例），
> 并修掉一处**顺序依赖**的断言（见 §13.6）。
>
> **2026-12-01 清理死代码后**：**1127 通过 + 35 跳过**，
> 再增 10 例（清单驱动的输入尺寸、letterbox 不变形、
> 清单与扫描结果的字段结构一致、kb export 往返闭合），
> 详见 §13.7。
>
> **2026-12-03 并发安全与鉴权缺口修复后**：**1138 通过 + 37 跳过**，
> 新增 `test_concurrency_and_auth_gaps.py`（13 例），
> 覆盖签名竞态、SSE 鉴权、CORS 配置三处缺陷，
> 详见 §13.8。

### 13.4 诚实的边界

**覆盖率不是质量。** 几点必须说明：

- **C-FIND 的 `StudyDate` 语义有偏差** —— DICOM 的 `StudyDate` 指
  **检查日期**，我们按 `created_at`（**建单时间**）过滤。两者通常很接近
  （申请当天拍片），但不是同一个东西。真实联调时如果 PACS 按检查日期查，
  可能会漏掉一部分单。
- **C-FIND 只支持 PATIENT 与 STUDY 两个层级** —— SERIES 层级需要把
  `ImageAsset` 映射成 DICOM Series，而我们存的 `study_instance_uid`
  多数来自 PACS 推送（可能为空），硬做会返回一个字段大量为空的响应。
  现在是**明确拒绝**（`0xA900`），让对端知道要换层级查询。
- **`adapters.py` 的 FHIR 部分只做资源构造，没有 HTTP 客户端** ——
  PRD §12 要求提供 FHIR R4 接口，但具体对接哪家 FHIR 服务器尚未确定。
  硬编码一个客户端只会得到一个「看起来实现了、实际没人用过」的模块。
  资源构造是纯函数、可测可审的部分，已完整覆盖。
- **工作列表里的患者姓名是脱敏的**（`张*明`）。PACS 的工作列表通常要显示
  全名（技师要核对是本人），我们给脱敏名 —— 技师可能核不了。
  但工作列表是**所有接入方都能拉**的，给全名意味着任何一台连上我们端口
  的设备都能拖走全院患者姓名。需要全名的一方走 REST 接口（有 RBAC 保护）。
- **`HL7Adapter.build_oru` 没有真实发送路径** —— 只负责构造消息。
  真实回写需要知道对端的 MLLP 监听地址与 ACK 约定，
  那属于联调阶段的配置。
- **这些测试证明了"代码按设计运行"，不证明"设计是对的"。**
  设计正确性要靠 §8 第 1 项的评测框架和真实数据验证。

> **2026-11-30 补充**：§13.5 处理了上面「CLI 0%」与「端点层覆盖偏低」
> 两条遗留项，并又逼出了 3 个真 bug（含 1 个 6.34% 概率的 flaky 测试）。

---

## 13.5 第二轮补测：CLI 与端点层

§13.1 的补测聚焦在**业务逻辑层**（报告生成、工作流、质控）。
做完一轮盘点后，剩下两块是 0% / 偏低：

| 模块 | 第一轮后 | 第二轮后 |
|---|---|---|
| `app/registry/cli.py` | **0%** | 75% |
| `app/kb/cli.py` | **0%** | 99% |
| `app/registry/mkdata.py` | **0%** | 99% |
| `app/api/v1/endpoints/three.py` | 48% | **100%** |
| `app/api/v1/endpoints/ops.py` | 68% | **98%** |
| `app/api/v1/endpoints/rag.py` | 76% | **95%** |
| `app/api/v1/endpoints/registry.py` | 53% | 80% |
| `app/api/v1/endpoints/metrics.py` | 55% | 90% |
| `app/api/v1/endpoints/orders.py` | 80% | 80% |
| **这一批整体** | **74%** | **92%** |

新增的测试文件：

| 测试文件 | 用例 | 覆盖什么 |
|---|---|---|
| `test_registry_cli.py` | 28 | **闸门失败退出码 1 / 无权重拒绝注册 / stdout 纯 JSON** |
| `test_kb_cli.py` | 25 | **校验失败退出码 1 / 导入一律 draft / 不覆盖已发布条目 / 导出不含 status / 导出可再导入** |
| `test_mkdata.py` | 18 | **划分按患者隔离 / 图像唯一 / 同 seed 可复现 / 能过自己的校验器** |
| `test_endpoints_rag.py` | 31 | **问答留痕 / 拒答如实返回 / 弃用不删 / 向量库如实上报** |
| `test_endpoints_ops.py` | 32 | **审计导出留痕 / 哈希链校验 / PACS 健康检查不误报** |
| `test_endpoints_registry.py` | 26 | **闸门失败 409 / 不泄露 weight_uri / 角色边界** |
| `test_endpoints_orders.py` | 24 | **患者姓名脱敏 / 已签发不可重复复核 / 异步推理 202** |
| `test_endpoints_three.py` | 14 | **3D 水印 / 无诊断输出字段 / 查看留痕** |

### 13.5.1 「CLI 是薄封装，不需要测」是个错误的判断

第一轮把两个 CLI 判为「0% 覆盖，价值有限」，理由是「薄封装」。
这个判断有个盲点：**CLI 的价值不在业务逻辑，而在参数解析与失败路径。**

具体说，这些行为**没有任何业务测试覆盖**，而它们出错时
运维会以为「模型上线成功了」而实际没有：

- `promote` 闸门未通过时返回 **1**（不是抛异常）——
  CI 脚本靠这个退出码判断成败
- `register` 在没有登记权重时**明确报错退出**，
  而不是注册出一个空壳模型
- `validate` 校验失败时返回 **1** —— 否则这条检查永远「通过」，
  而语料里可能全是未授权来源
- `import` 一律导入为 `draft` —— 这是**机制性**断言，
  直接导入为 `active` 等于绕过整套双人复核（FR-6-02）

「逻辑薄」和「不该测」是两回事。恰恰因为逻辑薄，
**约束是否被守住**就成了唯一的风险点。

### 13.5.2 又逼出三个真 bug

#### Bug 11. CLI 的日志混进 stdout，把 JSON 输出弄坏

`app/core/logging.py` 的 `configure_logging()` 默认写 **stdout**，
而它的 docstring 明确写着「CLI 工具应传 `sys.stderr`」——
但**两个 CLI 都没传**。

后果：`python -m app.kb snapshot | jq` 会失败 ——
jq 报的是解析错误，把人指向 jq，而真正的根因（日志混进 stdout）
根本看不出来。

修法：日志切到 stderr。而且**不只在 `main()` 里切** ——
直接在 `main()` 里切的话，测试/脚本复用场景下调用 `cmd_xxx()`
时日志仍然会混进 stdout。所以在**模块级**配置。

顺带补了回归测试：断言 stdout 是可解析的 JSON、且日志出现在 stderr。

#### Bug 12. 合成数据集在小样本量下过不了自己的校验器

`app/registry/mkdata.py` 的划分用 `j % 10` 分桶（60/20/20）。
样本量一小（比如 `n=12` -> 6 名患者 -> 桶号 0..5 **全部落进 train**），
`test` 划分就是空的 —— 而 `validate_dataset` 把
「缺少 test 划分」判为 **error**。

后果很实际：生成的数据集**过不了自己的校验器**，
那它对「验证注册 -> 评测 -> 闸门 -> 上线」这条链路就毫无用处 ——
而这正是这个脚本存在的唯一目的。

修法：改成**按患者数比例分配并保证每个划分至少一名患者**
（`n_patients` 下界从 1 提到 3）。默认 `n=200` 时仍是 60/20/20。

#### Bug 13. 知识库快照 ID 会撞主键

`create_snapshot` 的 ID 是 `KBS-{kb_version}-{条目数}` ——
只要条目数不变，同一版本下的第二次快照就撞
`UNIQUE constraint failed: knowledge_snapshots.id`。

而「发布前一次、发布后一次」是完全正常的运维节奏，
撞了就等于**第二次快照根本做不出来**。

修法：改用时间戳 + 随机后缀，既保留可读性又保证唯一。

### 13.5.3 一个 6.34% 概率失败的 flaky 测试

`test_patient_portal.py::TestToken::test_error_message_does_not_leak_reason`
写的是 `issue_token("o2")[:-1] + "x"` —— 把 base64 的**最后一个字符**换成 `x`。

32 字节 HMAC 的 base64（去 padding）长 43 字符：
`43 * 6 = 258` 位，而实际只有 `32 * 8 = 256` 位 ——
**最后 2 位是 padding 占位，不携带数据**。
所以 `w` / `x` / `y` / `z`（及大写变体）解码出来是**完全相同的字节**。

当签名末字符恰好落在这 4 个字符里时，「篡改」等于**什么都没改** ——
签名依然合法，`verify_token` 正常返回，断言里的 `msgs` 只剩 1 条 -> 失败。

实测 flake 率 **6.34%** —— 每 16 次全量测试就挂一次。

修法：改**中间**的字符（那里 6 位全是有效位），
并加了一个跑 50 轮的用例专门盯这个。

这类 bug 只有在大样本量下才暴露 ——
**单跑一次是绿的**，全量跑才偶尔红。这正是 flaky 测试最坏的地方：
它会让团队开始「重跑就好了」，从而掩盖真正的间歇性故障。

### 13.5.4 端点层的补测重点：不是「跑通」，是「守住」

端点层补的用例集中在**契约**而非功能：

| 契约 | 断言 |
|---|---|
| 数据域隔离（FR-10-01） | 技师访问他机构检查单 -> 403 |
| 患者姓名脱敏 | 详情响应里 `name_masked == "***"`，且**全文不含真实姓名** |
| 3D 合规护栏（PRD §18.7） | 恒带「不用于诊断与测量」水印；**不含**诊断/建议字段 |
| 审计导出留痕（FR-10-05） | 导出前后 `audit.export` 计数 +1 |
| 闸门失败语义 | 409（不是 200，否则调用方以为上线成功了） |
| 向量库如实上报 | 同时报 `configured_backend` 与 `effective_backend` |
| PACS 健康检查不误报 | 反映**实时**状态，不是 import 时的快照 |

最后一条值得单说：之前修过一个 bug —— 端点曾用
`from app.main import _dicom_scp`，那把**import 时刻**的值（`None`）
复制到了局部名字里，之后 `app.main._dicom_scp` 怎么赋值都不影响它。

结果：SCP 好好地在跑，健康检查**永远**报 `running: false`。
这是最坏的一类 bug —— 监控说一切正常，
运维据此判断「影像接入没问题」。现在有回归测试钉住。

### 13.6 「声明了但没接线」的第四例：挑战表只增不减

补齐三项时发现的三个缺陷（`must_2fa` 未被读、`overdue_plans` 无调用方、
CI 声称存在但仓库里没有）有同一个形状：**存在被当成了生效**。

写完 2FA 之后回头看，发现同一个形状还有第四例 ——
`app/core/twofactor.py` 里的 `purge_expired()`。

它的 docstring 自己写着：

> 过期挑战留着没害处（验的时候会被拒），但会**无限增长**。
> 定期清理是必要的 —— 这张表每天都会写入。

但全仓库搜索 `purge_expired`，**只有定义，没有调用方**。
`login_challenges` 表每次需要 2FA 的登录都会写一行（包括验证失败那次），
所以它只增不减。

修法：挂到失访预警的调度器上 —— 那个线程本来就在跑，
顺手做掉比再拉一个线程便宜。清理失败不影响扫描（两件事互不相干），
各自 `try/except` 包住。

**这一例的教训和前三例不同。** 前三例是**功能没生效**（用户会察觉），
这一例是**功能生效了但配套没跟上**（用户不会察觉，直到表爆掉）。
后者更难被发现，因为它不产生任何可见的错误。

这也说明：**一个函数被写出来并写好了 docstring，
不构成它在运行的证据。** 唯一的证据是有人调它。

### 13.6.1 顺序依赖的断言：全量跑才红

补测写完后跑全量，出现 `1 failed, 1115 passed`：

```
FAILED tests/test_two_factor.py::TestServiceLayer::test_purge_expired_removes_only_expired
E   assert 2 == 0
```

单跑这个文件是绿的。原因是断言写的是**全库计数**：

```python
assert purge_expired(app_db) == 0   # 期望"全库没有过期挑战"
```

但共享的 session 级测试库里躺着**别的用例留下的过期挑战** ——
登录流程每次都会写挑战，5 分钟后自然过期。全量跑要 11 分钟，
跑到这里时早就有一批过期行了。

这个断言实际在断言的是**别的用例的状态**，不是自己的。
单跑绿、全量红，是典型的顺序依赖。

修法：只看**自己那一条**挑战的生死，不看计数：

```python
purge_expired(app_db)
assert 自己这条还在          # 未过期不该被清
# 改成过期后再清
assert 自己这条没了          # 过期应被清
```

**教训**：断言计数时要问一句「这个数字是我的，还是全库的？」
只要用的是共享库（session 级 fixture），计数断言几乎必然踩坑。
断言**自己造的那条数据的属性**，永远安全。

### 13.7 清理死代码时挖出的三件事

补完前三项后，用 AST 脚本扫了 `app/` 下 324 个公共函数找**零引用**的。
58 个命中里大部分是 FastAPI 路由（走 HTTP 调用，不是 Python 调用），
但剩下几个逐个查过之后，发现了三件值得记的事。

#### 1. 两份字段结构会慢慢漂移

`notify_payload()`（预警载荷）和 `GET /followups/overdue` 端点
**各写了一份字段字典**。当时端点多了 `grade`/`status`，
载荷函数没有 —— 同一个概念两种形状，消费方要写两套解析。

而且 `run_overdue_scan()` 的结果又是**第三份**。

修法：三处统一由 `notify_payload()` 产出，扫描结果只多一个 `notified`
（清单是只读的，没有这个概念）。并加了一条用例钉住
「清单与扫描结果的字段集合必须相同」——
不然半年后又会漂回去。

#### 2. 清单登记的值被忽略，代码里写死了

`models/manifest.json` 每个权重都登记了 `meta.imgsz` / `meta.input_size`。
但推理代码是**写死 1024** 的 —— 清单登记的值从头到尾没被读过。

后果：换一个输入尺寸不是 1024 的模型（比如 640），
要改**代码**，而改代码不触发任何检查 ——
清单说 640、代码说 1024，两边不一致时**没有任何东西会报错**，
只会推理出垃圾结果。

修法：`_entry_input_size()` 统一从清单读，读不到或值非法才回落默认值。

顺带发现 `resize_for_model()`（**压扁**缩放，变形）
与 ONNX 路径里内联的 letterbox（**等比**缩放 + 补边，不变形）
是**两种不同的语义**。前者是死代码 —— 但它留着的风险是：
有人看到"有个 resize_for_model"就以为推理用的是它。

现在拆成两个函数，名字把语义写清楚：
`resize_for_model`（压扁，文档里说明为什么不该用于检测）
与 `letterbox_for_model`（等比补边，检测模型用这个）。

#### 3. 「导出语料」没有入口，但它的逆操作有

`export_entries_jsonl()` 能把索引导成 JSONL，
而它的逆操作 `kb import` 是**有的**（CLI 命令）。
导出没有对应的 CLI —— 于是这个函数是死的。

这类「有 A 没 B」的不对称有个实际后果：
运维能导入却不能导出，就没法做「重建语料基线」这件事。

修法：补 `python -m app.kb export --out <path>`。

导出时**刻意剔除 `status` 字段** —— 语料文件是基线，
状态由数据库决定；如果把状态写进基线，下次 `import` 时
这些条目会被当成「已存在的条目」而跳过，
「这条到底复核过没有」这个问题就被掩盖了。

#### 教训

清理死代码不只是删东西 —— 它会**顺手挖出真问题**。
这三个都不是「冗余但无害」：

- 两份字段结构 = 半年后消费方解析失败
- 清单被忽略 = 换模型时静默出错
- 有导入没导出 = 运维做不了该做的事

所以「这个函数没人调」值得追一层：
**是真的不需要，还是接线漏了？**

---

### 13.8 并发安全、鉴权缺口与未接线的 UI（2026-12-03）

这一轮是「再查查还有没有没实现的、或者需要改的 bug」。
用**三个手段**交叉验证：扫死代码、扫未接线的端点、
以及**在跑着的服务上实测**（而不是只读代码）。

三个真 bug 全部是**实测复现**的，不是推断出来的。

#### Bug 1：并发签名竞态（严重）

签名是终态且不可逆的操作（FR-7-04：签名后锁定）。
`app/workflow/service.py` 里 `_sign_report()` 检查的是
`report.signed_at is not None` —— 读的是**内存里那个对象**的属性。

没有行锁时，两个医师并发签名会**双双通过**：

```
线程A  读 report.signed_at is None  -> 通过
线程B  读 report.signed_at is None  -> 也通过（读的是同一份旧状态）
两个都写签名 -> 后写的覆盖先写的，但两条 ReviewRecord 都留着
```

**实测**（PostgreSQL + 两个并发请求）：两个都返回 **200**，
复核记录里有 **2 条 `signed=True`**，
而报告只剩一个签名 —— 一位医师的签名被**静默丢弃**。

修法：签名路径加**行锁**。

```python
def lock_order_for_review(db, order_id):
    stmt = select(ExamOrder).where(ExamOrder.id == order_id)
    if db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()   # PostgreSQL 真正加行锁
    return db.execute(stmt).scalars().first()
```

并在 `_sign_report()` 里**从数据库重读**真实签名状态
（`_assert_not_already_signed`），
而不是信任传入对象上可能已过期的属性。

修完实测：**1 个 200 + 1 个 409**，复核记录只有 1 条。

#### 关于测试的一个教训

第一版并发测试**是假阳性** —— 把修复移除后测试仍然通过。

原因：两个线程不一定真的重叠，加上新增的「实时重读签名状态」
把竞态窗口压得很窄，但没消除。

改成**确定性**验证：直接调用被测函数 `lock_order_for_review`，
用 SQLAlchemy 事件钩子**捕获实际执行的 SQL**，断言含 `FOR UPDATE`；
再开两个事务，断言第二个被阻塞。

移除修复后这两个用例**正确失败** —— 反证通过才算数。

顺带在 `conftest.py` 加了 `DR_TEST_DATABASE_URL` 逃生口，
让整套测试能跑在 PostgreSQL 上（SQLite 不支持行锁）。

#### Bug 2：SSE 端点漏了鉴权

`app/api/v1/endpoints/tasks.py` 里所有端点都有
`Depends(get_current_user)`，唯独 `GET /tasks/{job_id}/stream` 没有。

SSE 流会推送任务结果，其中包含分级与病灶信息，属于患者数据 ——
未授权访问等于绕过 RBAC 直接拿到 PHI。

属于**遗漏**而非设计（同一文件其他端点都有）。补上后：
未认证 `401`，已认证但任务不存在 `404`。

#### Bug 3：CORS 允许任意来源 + 带凭据

```python
# 旧实现
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, ...)
```

**实测**：`Origin: https://evil.example.com` 拿到了
`access-control-allow-origin: https://evil.example.com` 与
`access-control-allow-credentials: true` —— 任意网站的 JS 都能带着
用户凭据调我们的 API。

而且这个配置**完全没进配置项、也没进文档** —— 硬编码。

修法：改成 `DR_CORS_ALLOW_ORIGINS`（逗号分隔，默认只放行本机前端），
并在配成 `*` 时**打警告日志**而不是静默生效。

#### 三处「后端做完了，前端没入口」

扫了一遍 69 个端点 vs 前端调用，找出 39 个前端未调用。
其中大部分是运维/CLI 用途（`/registry/*`、`/metrics`、`/kb/snapshots`），
但有三处是**真的链路断裂**：

| 需求 | 后端 | 前端 | 处置 |
|---|---|---|---|
| FR-5-05 患者二维码 | `POST /patient/reports/{id}/token`、`GET /patient/orders/{id}/qr` 完整实现 | **无入口** | 阅片台加「患者报告链接」卡片 |
| FR-8-06 失访预警 | `GET /followups/overdue`、`POST /followups/scan` 完整实现 | **无入口** | 质控看板加「失访预警清单」卡片 |
| FR-12-02 真实病例 3D | `GET /three/order/{id}` 完整实现 | 只用了 `/three/demo/{grade}` 的**程序化演示数据** | 3D 页加「加载真实病例」 |

前两条是 PRD 明确承诺的功能，缺了 UI 等于**线上永远用不到**。

接 UI 时踩到一个**自己引入的 bug**：
质控看板原本用 `Promise.all` 一次拉 4 个端点，
而 `/audit/verify` 要 ADMIN/AUDITOR 角色 —— 医师登录时它 403，
导致 `Promise.all` **整组失败**，看板上一片空白
（连医师有权看的漂移告警也一起没了）。

改成逐个 `.catch(() => null)`：无权的部分静默跳过，有权的正常显示。

#### 顺带清掉的死配置

`patient_namespace_isolated: bool = True`，注释写着
「患者侧命名空间物理隔离（合规硬要求）」—— 但它**从未被任何代码读过**。

而且「物理隔离」的说法本身也不准确：患者侧的实际隔离是
`access_level` 硬过滤 + 患教域 K7 限定（两道都强制，与配置无关）。

删掉它是为了不让运维误以为「关掉它会放宽隔离」——
实际上开关与否行为完全一样。

---

## 14. §8 剩余四项的机制实现

本节记录 §8 第 5、6、7、8 项落地的机制与**踩到的坑**。
四项都是「机制已建成，剩下的是接真实资源」。

> **2026-11-30 补充**：§14.5 补齐了第 7 项的另一半（C-FIND 工作列表），
> §14.6 处理了 §13.4 里遗留的 `adapters.py` 与 EMPI 统一问题。

### 14.1 Redis 任务队列（§8 第 5 项）

**形态**：`app/workers/queue.py` + `app/workers/inference.py` + `app/workers/__main__.py`。

| 组件 | 职责 |
|---|---|
| `QueueBase` | 队列抽象（`submit` / `claim` / `publish_event` / `events_for`） |
| `MemoryQueue` | 内存兜底（无 Redis 时可用，单机开发） |
| `RedisQueue` | 生产实现，命名空间隔离 |
| `run_inference` | **共享推理逻辑**，同步 HTTP 与异步 worker 共用 |
| `/tasks/{id}/stream` | SSE 进度推送 |

#### 三个曾经很隐蔽的坑

**坑 1：Redis 事件倒序。**
`publish_event` 用 `LPUSH`、`events_for` 用 `LRANGE 0 limit-1` ——
两头一叠加，事件变成 **100% → 5% → 0%** 的倒序。
进度条在浏览器上是**倒退**的，但没有任何报错。

修法：`RPUSH` 追加 + `LTRIM -200 -1` 裁剪，
`LRANGE` 从头取即得**时序正序**。

**坑 2：队列 namespace 缺失。**
应用实例的 worker 与测试用例会抢**同一批任务**。
测试提交的假任务（`order_id="o1"`）被 worker 领走，
报「检查单不存在」，污染真实用例的结果。

修法：`DR_QUEUE_NAMESPACE` 配置项，测试用 `dr:test`，
单元测试用 `dr:test:queue`。

**坑 3：SQLite 库级写锁。**
API 请求线程与 worker 线程并发写，撞上 SQLite 的**库级**写锁，
5 秒 busy timeout 超时 → `OperationalError: database is locked`。

修法：`PRAGMA journal_mode=WAL` + `synchronous=NORMAL` + `timeout=30`。
**这只是缓解** —— 生产环境应该用 PostgreSQL（MVCC，行级锁）。

#### 事务边界

| 路径 | 会话来源 | 提交时机 |
|---|---|---|
| 同步 `/infer` | FastAPI 管理的 `get_db` | 请求结束时 |
| 异步 `/infer-async` → worker | worker 自己的 `SessionLocal` | 完成后显式 `commit()` |

`run_inference` 被两条路径**共用**，所以分级结果、风险分、
临床规则在同步与异步下**必然一致** —— 这是抽离它的全部意义。

### 14.2 患者端 H5（§8 第 6 项）

**形态**：`app/patient/service.py` + `app/api/v1/endpoints/patient.py` +
前端 `PatientReportPage`（路由 `/patient/report?token=...`，**不走**医师 JWT）。

| 端点 | 鉴权 | 说明 |
|---|---|---|
| `GET /patient/reports/{token}` | 限时令牌 | 患者看**通俗版**报告 |
| `GET /patient/reports/{token}/verify` | 限时令牌 | 逐项溯源校验 |
| `POST /patient/reports/{token}/ask` | 限时令牌 | 患教问答（强制 audience=patient，不回 citations） |
| `POST /patient/reports/{order_id}/token` | RBAC（眼科/全科） | 医师签发患者令牌 |
| `GET /patient/orders/{order_id}/qr` | RBAC | 二维码内容（FR-5-05） |

#### 设计约束一：患者看到的 ≠ 医生看到的

患者端**只返回** `patient_text` / `advice_text` / 风险等级 / 随访计划。
**不返回** `findings_text` / `evidence_text` / `citations` /
`sections` / 病灶坐标 / 规则冲突标记。

理由：患者看到专业判读细节会自行解读分级、自我诊断。
这条由 `test_dict_does_not_leak_professional_fields` 与
`test_dict_values_do_not_contain_findings` 双向钉住 ——
既查键名，也查**值里夹带**的文本。

#### 设计约束二：越权隔离是**结构性**的

一个令牌只能访问**一个订单** —— 令牌里只含一个 `order_id`
（HMAC-SHA256 签名，72 小时有效，不含任何患者隐私）。

这不是「代码里写了 if 判断」，而是**令牌本身的形状**决定的：
拿到 A 的令牌，在物理上无法表达「查 B」。
`test_token_cannot_access_other_order` 守住这条。

#### 设计约束三：签名哈希不能单独用于完整性验证

`signature_hash = SHA256(report_no | signer | timestamp | signature)`
只覆盖**签名元信息**，**不覆盖报告正文** ——
一份正文被改过的报告，`signature_hash` 依然原样。

所以完整性验证必须靠 `content_hash`（覆盖 summary + sections + citations）。
两者必须**一起**验证。`verification_detail()` 因此返回**逐项**结果，
而不是一个布尔值 —— 医院/监管方需要知道「哪一项没过」。

#### 失效原因不外泄

令牌过期、签名不对、格式非法，对外**统一** 404 + 同一句文案。
区分开就成了令牌探测的 oracle。

### 14.3 模型校准（§8 第 8 项）

**形态**：`app/registry/calibration.py`。

**为什么必须用多类温度标定而不是二分类**：
DR 分级是 **5 类**问题。对类置信度直接做二分类温度标定，
在「模型欠自信且预测正确」时会**数学上反转**。
真多类标定把概率映射回无归一化 logits（$z_i = \log p_i$），
按标量 $T$ 缩放后重归一化 ——
严格保持 $\arg\max$ 不变（$T > 0$ 时 $\arg\max(p') \equiv \arg\max(p)$），
**只改置信度，不改诊断结论**。

$T$ 由多类交叉熵损失优化，golden-section 搜索，
范围 $[0.5, 10.0]$，最小改进阈值 $10^{-4}$（防过饱和）。

**必须披露的偏差**：复核数据集来自 `ReviewRecord`
（`ADOPT` 取 `ai_grade`，`MODIFY` 取 `final_grade`，`REJECT`/`ESCALATE` 排除）。
因为复核是**低置信度或规则冲突**时触发优先的，
这个数据集存在**非随机抽样偏差** —— 校准报告会明确标注。

### 14.4 三个加密/脱敏的真 bug（本次顺带修掉）

写患者端时发现的。它们的共同特征：**不抛异常**。

#### Bug A：`AESGCM.encrypt()` 不返回 nonce

```python
# 旧实现
AESGCM(key).encrypt(nonce, plain.encode(), None).hex()   # ← 只返回 ciphertext||tag
# 解密时却按 data[:12] 当 nonce 切
data = bytes.fromhex(cipher)
AESGCM(key).decrypt(data[:12], data[12:], None)            # ← InvalidTag!
```

`AESGCM.encrypt(nonce, data, aad)` 返回的是 `ciphertext || tag`，
**不含 nonce**。于是**每次解密都失败**，走 except 分支返回原始 hex 串。

后果完全静默：不报错、不告警，只是**所有患者姓名在库里是一串十六进制**，
医师端列表与患者端脱敏拿到的都是乱码。

修法：显式拼接 `(nonce + blob).hex()`。

#### Bug B：加密兜底路径用 HMAC（单向）

`cryptography` 不可用时的兜底用 HMAC ——
HMAC 只能验证不能解密，`encrypt_field` 成功返回，
但 `decrypt_field` **永远拿不回原文**。

修法：兜底改成 **HMAC-CTR 流加密 + HMAC 完整性标签**，
格式 `v1:<nonce>:<ct>:<tag>`（带版本前缀，便于将来识别与迁移）。
两条路径都**必须可逆**。

#### Bug C：`mask_name` 对两字名完全不脱敏

```python
name[0] + "*" * (len(name) - 2) + name[-1]   # len==2 → "张三"，零个掩码
```

两字名（"张三"）在中文里非常常见 ——
这个洞等于「两字患者的姓名在列表页完全暴露」。

修法：两字名单独处理为 `名 + "*"`。

#### 附带：列宽不够会**静默截断**

`patients.name_enc` 原为 `VARCHAR(256)`，而 hex 密文长度是
`2 × (utf8字节 + 12 + 16)` —— 64 字中文名 = 192 字节 → **440 字符**，装不下。

SQLite **静默截断**（截掉的是密文尾部 → 解密必失败），
PostgreSQL 直接报错。修法：列宽改 512 + 迁移 `0003_patient_enc_width`，
并给 `PatientIn.id_card` 补上长度上限（原来**完全没限长**）。

---

### 14.5 PACS 集成（§8 第 7 项）

**形态**：`app/integration/pacs.py`（协议层）+ `app/integration/scp.py`
（DICOM 服务端）+ `app/integration/wiring.py`（业务接线）。

| 层 | 职责 | 对应文件 |
|---|---|---|
| 协议层 | MLLP 帧切分、HL7 解析、UID 净化、ACK 构造 | `pacs.py` |
| 服务层 | DICOM C-STORE SCP、HL7 MLLP 监听器 | `scp.py` / `pacs.py` |
| 业务层 | HL7 → 检查单、C-STORE → 影像资产 → 触发推理 | `wiring.py` |

#### 四个设计约束

**约束 1：TCP 是字节流，不是消息流。**
`MllpFrameBuffer` 做动态帧切分。恶意对端发一个永不结束的帧
会吃光内存，所以有 8MB 上限 + 丢弃状态机 —— 超限后寻找**下一个
`MLLP_START`** 而非 `MLLP_END`（找 END 会把超长帧之后那条
正常消息的结束符也吃掉）。

**约束 2：外部来源的 UID 一律先净化再进路径。**
DICOM 的 SOP Instance UID / Study UID 直接拼进文件路径
就是路径穿越漏洞（`../../etc/passwd`）。`sanitize_uid()` 只保留
`[0-9A-Za-z._-]` 并截断到 128 字符。

**约束 3：单条坏消息不能拖垮整个监听器。**
每条消息独立 try/except。这不是优雅性要求 ——
一条解析失败的 HL7 消息就足以让监听线程退出，
等于**任何人发个垃圾包就能让整个影像接入停摆**。

**约束 4：每条请求都要有 ACK。**
见下面的坑 1。

#### 六个踩到的坑

**坑 1：MLLP 监听器不回 ACK。**
这是这一项里**最严重**的一个问题，因为它**完全不报错**。

HL7 要求每条请求消息都有一条 ACK 回应。收不到 ACK 的 HIS
会把消息重发（通常 3~5 次），或者干脆把这条申请标成「传输失败」
从自己的工作列表里移走。

后果：检查单在 HIS 里显示「已发送」，在我们系统里**根本不存在**，
而且没有任何日志、没有异常、没有告警 —— 只有业务人员发现
「怎么一直没人接单」。

修法：监听器的回调返回值有明确语义 —— 返回 `str` 就作为 ACK 回发，
返回 `None` 就不回。回调抛异常时回一条 `AE`（应用错误），
而不是沉默 —— 沉默会让 HIS 无限重试。

**坑 2：pynetdicom 3.x 的 `EVT_C_STORE` 处理器签名变了。**

2.x 时代是 `handle_store(event, dataset)`，3.x 变成 `handle_store(event)`，
数据集从 `event.dataset` 取。写错签名在真跑 association 时
才会暴露：`TypeError: missing 1 required positional argument`。

**坑 3：`event.requestor` 不存在。**

pynetdicom 3.x 里 requestor 挂在 `event.assoc.requestor` 上。
`getattr(event, "requestor", None)` 不会报错，只会**静默返回 `None`** ——
于是 `calling_aet` 永远是空串，**「这张图是从哪台设备来的」这个问题
再也答不了**，而这恰恰是 DICOM 侧最需要留痕的字段。

**坑 4：`build_context()` 与 `add_supported_context()` 的 UID 不一致。**

DICOM 的 UI VR 要求 UID 长度为偶数，`set_uid()` 会给奇数长度
的 UID 补一个结尾 null。而 `build_context()` 不走 `set_uid()`，
**不补 null**。两边的 UID 于是字符串不同，
`negotiate_as_acceptor` 的 dict 查找永远匹配不上。

症状：SCP 起来了、端口在听，但**任何对端都连不上**，
而且报错指向"不支持这个抽象语法"，完全指不到真正原因。

**坑 5：眼别有两套词汇表。**

`map_laterality()` 输出 HL7/DICOM 风格的 `OD`/`OS`/`OU`，
而数据库枚举 `Laterality` 用的是 `R`/`L`/`U`。

直接 `Laterality(map_laterality(x))` 抛
`ValueError: 'OD' is not a valid Laterality`。
映射函数本身是对的、单测也全绿，但**一接数据库就炸**。

修法：加 `to_internal_eye()` 作为**唯一**转换点，
并写一条测试断言「转换结果直接就是合法枚举值」。

**坑 6：健康检查读的是「导入那一刻的值」。**

```python
from app.main import _dicom_scp   # ← 复制了当时的值（None）
```

`_dicom_scp` 是**在 lifespan 里被重新赋值的模块级变量**。
`from X import name` 把导入时刻的值复制过来，
之后 `main._dicom_scp = scp` 改的是 `main` 的属性，
而端点里的局部名字**永远停在 `None`**。

结果：SCP 好好地在跑，健康检查却**永远**报 `running: false`。

这是**最坏的一类 bug** —— 监控说一切正常，
运维据此判断「影像接入没问题」，问题被彻底掩盖。

修法：端点里用 `import app.main as main` 后按属性访问，
并补测试断言「启动后必须报 `running: true`」。

#### 业务接线的三个关键决策

**患者标识只用 PatientID，姓名不参与哈希。**

HL7 的 `PID-3` 与 DICOM 的 `PatientID` 是**同一个** HIS 患者标识，
必须能互相定位。如果把姓名掺进哈希，两边的格式差异
（`张^伟明` vs `张 伟明`）就会让**影像永远找不到检查单**，
而且没有任何报错。

跨医院 PatientID 撞车的风险由 `org_id` 隔离，不靠掺姓名。

**检查单匹配从严到宽。**

1. `StudyID` 精确匹配检查单号（最可靠）
2. 显式申请号匹配
3. 兜底：患者 + **尚未收图**的检查单

第 3 条里「尚未收图」这个条件不能省 ——
DR 是**双眼**检查，同一患者可能有两个检查单。
不排除已收图的检查单，第二只眼的影像会挂到第一个单上。
这是**最危险的错误类型**：结论串了，但没有任何报错。

**推理走队列，不阻塞协议事务。**

C-STORE 是同步协议事务，PACS 发完就等回应。
推理要跑几百毫秒到几秒，阻塞在协议处理里会让 PACS 超时重发。
所以收到影像 → 落盘 → 挂检查单 → **提交异步推理** → 立刻回 `0x0000`。

#### 开关与可观测性

| 配置 | 默认 | 作用 |
|---|---|---|
| `DR_ENABLE_PACS_SERVERS` | `false` | 是否在启动时拉起两个监听器 |
| `DR_HL7_MLLP_PORT` | `2575` | MLLP 监听端口 |
| `DR_HL7_AUTO_CREATE_ORDER` | `true` | 收到 ORM 是否自动建检查单 |
| `DR_DICOM_STORE_AET` | `DRSCREEN` | C-STORE 的 AE Title |
| `DR_DICOM_MWL_AET` | `DRSCREEN_MWL` | C-FIND 工作列表的 AE Title |

默认关闭 —— 这两个是**长驻网络监听器**，在开发机和测试里默认拉起
会占用固定端口。生产用 `DR_ENABLE_PACS_SERVERS=true` 打开。

> **旧环境变量兼容**：`DR_DICEM_STORE_AET`（注意是 `dicem`，拼写错误）
> 仍会被读取 —— 新名 `DR_DICOM_MWL_AET` 未显式配置时用旧名的值。
> 直接删掉旧字段的话，`extra="ignore"` 会**静默**忽略那个环境变量：
> 部署时不报错，但 AET 悄悄变回默认值，对接方按 `.env` 配的 AET
> 与我们实际用的对不上 → association 协商直接失败，且毫无头绪。

状态查询：`GET /api/v1/health/pacs`
（DICOM SCP 与 MLLP 各自的上报计数、错误数、运行状态，
以及 C-FIND 的查询数 / 匹配数 / 错误数）。

#### 诚实的边界

- **协议正确性 ≠ 业务正确性。** 测试证明「消息按设计被处理了」，
  不证明「真实 HIS/PACS 的字段布局与我们假设的一致」。
  真实联调时 `HL7_FIELD_POSITIONS` 大概率要按对方医院调整。

---

### 14.5 DICOM C-FIND 工作列表（补齐 §8 第 7 项的另一半）

#### 为什么必须有它

§14.4 做的 C-STORE 是**单向**的：
HIS 推申请 → PACS 推影像 → 我们处理。

缺了 C-FIND，PACS 侧的技师**看不到我们的检查单** ——
他们仍然只能按 HIS 的申请单排班。

这不是「少了个功能」，是「**对方的工作台里没有我们的数据**」。
技师要问「哪些 DR 筛查申请还没拍片子」，只能来问我们。

#### 形态

`app/integration/cfind.py` 新增。与 C-STORE **共用同一个 SCP**
（同一个端口、同一个 AE Title），但用**不同的 presentation context**：

| 上下文 | SOP Class UID | 用途 |
|---|---|---|
| C-STORE | `1.2.840.10008.5.1.4.1.1.7` 等存储类 | 接收影像 |
| C-FIND | `1.2.840.10008.5.1.4.1.2.1.1` | Patient Root Query/Retrieve - FIND |

**不能把查询类混进存储类那组 context** ——
presentation context 的 abstract syntax 必须对应该服务类的语义。

#### C-FIND 的流式状态语义

C-FIND 不是「成功/失败」二元，而是**流式**的：

```
(0xFF00, dataset)   Pending —— 这是第 N 条匹配，还有更多
...
(0xFF00, dataset)   Pending
(0x0000, None)      Success —— 全部发完
(0xA700, None)      Failure —— 资源耗尽
(0xA900, None)      标识与 SOP Class 不匹配
(0xFE00, None)      Cancel —— 对端发了 C-CANCEL
```

所以处理器必须是**生成器**，逐条 yield。

**坑：生成器里抛异常会让 association 异常终止**，
对端看到的是协议级错误而不是「查询失败」。
所有异常都必须兜住并 yield 一个 Failure 状态。

**坑 2：生成器在第一次迭代时才执行。**
写单测时如果只调 `handler(event)` 不真正迭代，
就发现不了「会话已关闭」这类问题 ——
必须真的 `for status, ds in handler(event)` 迭代一遍。

**坑 3：中文在网络传输时变成 `?`（字符集未声明）。**

DICOM 的默认字符集是 **ASCII (ISO-IR 6)**。
不声明 `SpecificCharacterSet` 的话，中文姓名被按 latin-1 编码 ——
对端收到的是一串 `?`。

症状极其隐蔽：**单测全绿**。
因为单测直接读 pydicom `Dataset` 对象，值是中文字符串；
编码是**传输时**才发生的，对象层面完全正常。

手工联调时的实际输出：

```
PatientName=?*?                        # 修复前
StudyDescription=??????????????        # 修复前
```

修法：每个响应数据集都加 `SpecificCharacterSet = "ISO_IR 192"`（UTF-8）。

**为什么不用 GB18030** —— 虽然它覆盖更全，
但绝大多数 PACS 的 DICOM 栈只认 UTF-8 与 ISO-IR 144/192，
声明 GB18030 的对端很可能直接回「Abstract Syntax Not Supported」
或者用错误的编码解码。

**这条 bug 是靠「真发一次网络包」抓到的** ——
所以端到端测试里必须有中文断言，不能只测字段存在。

#### 四个设计决策

**决策 1：只支持 PATIENT 与 STUDY 两个层级。**

`SERIES` 层级需要把 `ImageAsset` 映射成 DICOM Series，
而我们存的 `study_instance_uid` 多数来自 PACS 推送（可能为空），
硬做会返回一个字段大量为空的响应。

现在对 `SERIES` 查询**明确拒绝**（`0xA900`），
让对端知道要换层级 —— 这比返回一个空壳诚实。

**决策 2：响应里的 `PatientID` 必须是原始 HIS 标识，不是 EMPI 哈希。**

C-FIND 响应的 `PatientID` 是**给 PACS 用的** ——
PACS 拿到它去比对本地记录。

我们的 EMPI 是 SHA-256 哈希，**不可逆**也不匹配 PACS 侧的标识。
回哈希过去等于回了一个对方永远认不出的字符串。

所以回 `metadata_json["patient_id"]` 里存的**原始标识**。
老数据（手工建的检查单）没有原始标识，回退到哈希前缀 ——
总比空串强（空串让对端以为「这个患者在我们这儿没有记录」）。

**决策 3：工作列表里的姓名是脱敏的。**

DICOM 的 `PatientName` 是 PHI，而工作列表是**广域可见**的 ——
任何有权限连上这个端口的 SCU 都能拉走。

返回 `张*明` 而不是 `张伟明`。需要全名的一方走 REST 接口
（那条路径有 RBAC 保护）。

这是**刻意的取舍**，代价是技师可能核不了人 ——
记在 §13.4 的诚实边界里。

**决策 4：无条件查询被拒绝。**

DICOM 的 C-FIND **没有分页**。一个「匹配一切」的查询会把整张表拉出来
序列化 —— 拖垮数据库。

空查询（无任何筛选条件）直接返回 `0xC000`。
想查全表应该用 PATIENT 层级 + 日期区间。

`MAX_CFIND_RESULTS = 500` 是硬上限。

#### 查询条件

| DICOM key | 映射到 | 说明 |
|---|---|---|
| `QueryRetrieveLevel` | 查询层级 | `PATIENT` / `STUDY` |
| `PatientID` | EMPI 哈希 → `patients.id` | **必须**与建单用同一套哈希算法 |
| `StudyID` / `AccessionNumber` | `order_no` | 精确匹配 |
| `StudyDate` | `created_at` 区间 | DICOM 区间语法：`20260101-` / `-20260101` |

**未知 key 一律忽略** —— 真实 PACS 发来的 Identifier 里常带一堆
我们不认识的字段（`ReferringPhysicianName`、`RequestedProcedureDescription`...）。
遇到未知 key 就抛异常的话，整个查询直接失败 ——
而那些字段对我们根本无所谓。

**`PatientID` 查询必须复用建单时的哈希函数**（`_pacs_empi`）。
如果这里另写一套算法，查出来永远是空，
而且**没有任何报错** —— 最难查的一类 bug。

#### 诚实的边界

- **`StudyDate` 语义有偏差** —— DICOM 指**检查日期**，
  我们按 `created_at`（**建单时间**）过滤。两者通常很接近，
  但不是同一个东西。真实联调时如果 PACS 按检查日期查，可能漏掉一部分单。
- **没有 `ScheduledProcedureStepSequence`** —— 标准的工作列表响应
  应该带这个序列（PPS：`ScheduledStationName` / `ScheduledProcedureStepStartDate`...）。
  我们没有「排班」这个概念（预约在 HIS 侧），
  所以只返回扁平的检查级字段。真实 PACS 可能要求这个序列才能显示行 ——
  联调时需要确认。

---

### 14.6 `adapters.py` 的合并与 EMPI 统一（补齐 §13.4 的遗留项）

#### 合并策略：删重叠，而不是补覆盖率

`app/integration/adapters.py` 上一版被判定为「0% 覆盖，价值有限」，
原因是它是一份**与 `pacs.py` / `wiring.py` 重叠的死代码**
（全项目 grep 验证过，**零引用**）。

给死代码补测试让覆盖率好看，是**自欺欺人**。
所以这次做的是**合并**：

| 旧成员 | 处置 | 理由 |
|---|---|---|
| `DicomGateway.parse_cstore` | **删除** | 与 `pacs.parse_cstore_dataset` 重叠，且更差（不读 `SOPClassUID`/`TransferSyntaxUID`，字段名用 DICOM 关键字而非内部 snake_case） |
| `DicomGateway.build_cfind_query` | **删除** | 与 `cfind.parse_cfind_identifier` 重叠，且硬编码了 `RequestedProcedureID` 这种我们根本不映射的字段 |
| `HL7Adapter.parse_orm` | **删除** | 与 `pacs.parse_hl7_message` 重叠，且更差（眼别、科室、优先级都不解析） |
| `HL7Adapter.build_oru` | **保留并加强** | 报告回写 HIS 是**唯一**没有替代实现的 |
| `FhirAdapter` | **保留并加强** | FHIR R4 是 PRD §12 明确要求的对外接口 |
| `EmpiMatcher` | **保留并加强** | 见下面的 EMPI 统一 |
| `idempotency_key` / `DiagnosticEnvelope` | **保留并加强** | 通用工具 + 强制版本号的封装 |

`DicomGateway` 整体删除，`settings.dicem_store_aet`（拼写错误）的引用
也随之消失 —— 改名为 `settings.dicom_mwl_aet`。

#### 顺带发现的问题：三套 EMPI 哈希算法

合并时发现**同一项目里有三套 EMPI 哈希算法**：

| 位置 | 算法 | 用于 |
|---|---|---|
| `orders.py::_empi_hash` | `sha256(name\|id_card)` | 手工建检查单 |
| `wiring.py::_pacs_empi` | `sha256("pacs\|" + patient_id)` | HL7 / PACS 建单 |
| `adapters.py::EmpiMatcher.normalize_id` | `sha256(name\|id_card)` | 无人调用 |

**问题不是风格不一致，是数据分裂。**

手工建的检查单与 HL7 推来的检查单**对不上同一个患者** ——
同一个病人手工建一单、HL7 再推一单，
会产生两个 `Patient` 记录、两条 `ExamOrder`。

症状极隐蔽：两边各自都能正常跑，
只是「同一个人有两张单」，而**没有任何报错**。

修法：抽出 `app/core/empi.py` 作为**唯一**的实现，
两个函数用**不同的域前缀**：

```python
empi_for_person(name, id_card)   # "person|" + ...
empi_for_external(patient_id)    # "pacs|"  + ...
```

**域分隔是必要的** —— 两者的输入域不同
（临床姓名+身份证 vs 外部患者编号），
如果用同一个算法，两边的哈希空间会互相污染。

#### 顺带修的问题：`DiagnosticEnvelope` 不强制版本号

旧实现里 `model_version` / `kb_version` 只是普通字段，
漏填也不会报错。

PRD §12 要求「返回诊断相关数据**必须**携带 model_version 与 kb_version」。
漏掉的后果是「这份报告是哪个模型、哪个知识库版本生成的」**无法追溯** ——
在 AI 辅助诊断场景下这是**合规问题**（不是技术问题）。

修法：`__post_init__` 强制校验，缺版本号直接抛异常。

#### 顺带修的问题：ORU 不转义 HL7 特殊字符

旧 `build_oru` 直接把报告正文拼进去。
正文里出现 `|` / `^` / `&` / 换行时，对端解析会**静默错位** ——
病历正文被截断成几段，看着像「报告内容丢失」。

修法：加 `esc()` 转义，顺序是**先反斜杠、后分隔符**
（否则反斜杠自己产生的 `\E\` 会被二次转义成 `\E\\E\`）。

#### 诚实的边界

- **FHIR 只有资源构造，没有 HTTP 客户端** —— 具体对接哪家 FHIR 服务器
  尚未确定（院内自建 vs 国家区域平台 vs 厂商产品），
  硬编码一个客户端只会得到一个「看起来实现了、实际没人用过」的模块。
- **ORU 只有构造，没有发送路径** —— 真实回写需要知道对端的
  MLLP 监听地址与 ACK 约定。
- **FHIR extension 用的是自己的命名空间**（`http://dr-screen.local/`），
  **不冒用 HL7 官方 URI** —— 冒用意味着「符合 HL7 定义」，
  而它其实不符合，别的系统按官方定义读会读不懂。

---

## 15. 补齐"声明了但没接线"的三项（2026-12-01）

这一节记录的是一次**机制审计**的结果。

审计的问题不是"功能不够"，而是**功能看起来都在，但没有一条路径把它接上**。
这三项的共同特征是：**代码存在、文档写着、接口能返回数据**——
唯独在实际运行时**永远不会触发**。

这类缺陷比"没做"更危险：
"没做"会让人去找，"看起来做了"不会。

### 15.1 二次验证：`must_2fa` 从未被读过

#### 缺陷

`User.must_2fa` 字段从建表起就存在，`app/seed/__init__.py` 给 ADMIN
置了 `True`，而 `auth.py` 的登录流程**从头到尾没有读过这个字段**。

后果：管理员（唯一能改模型注册表、导出审计日志、签发患者令牌的角色）
**只需要密码**就能登录。

对 Class III SaMD 而言这不是"少了个功能"，
是**凭据泄露等于整条合规链路失守**。

#### 修法：两步登录，挑战令牌做中间态

```
POST /auth/login        密码正确 + 需要 2FA
  -> 200 {status:"2fa_required", challenge_token:"..."}    # 不给访问令牌
POST /auth/2fa/setup    换密钥 + 扫码载荷（还没绑定时）
POST /auth/2fa/verify   challenge_token + 6 位码
  -> 200 {access_token:"..."}                              # 挑战令牌一次性
```

**第一步绝不能签发访问令牌。** 否则"跳过第二步"就等于没开 2FA。
中间态用一个**只能调 2fa 端点**的挑战令牌，验完即焚。

#### 三个容易做错的地方

**1. 密钥必须能重算，所以不能像密码那样只存哈希。**

密码可以只存哈希 —— 因为只需**比对**。
TOTP 需要**重算**（服务端算一遍，和用户输的比），
所以密钥明文必须可恢复。

于是用 `encrypt_field`（AES-256-GCM）存密文，
与患者敏感字段同一套加密设施。
TOTP 密钥的明文等价于**第二把密码** —— 拿到库的人能直接算出所有 6 位码。

**2. 同一个 30 秒窗口内，同一账号不能登录两次。**

同一个时间步的 TOTP 码是**完全相同的值**。
防重放的标准做法是记录已消费的最大计数器，
新码的计数器必须**严格大于**它。

代价：30 秒内登两次，第二次被拒。
这是防重放的**固有代价**，不是缺陷 ——
要允许同码复用就得放弃重放保护。

但错误信息必须说清楚是"等下一个码"而不是"验证码错误"：
笼统的报错会让用户反复重输**同一个码**，每次都被拒，
他会以为账号坏了。所以 `TwoFactorReplayError` 是独立的异常类型，
端点返回"该验证码已使用过，请等待下一个验证码（最多 30 秒）"。

**3. `must_2fa` 的账号还没绑定密钥时，不能直接拒绝登录。**

直接拒绝会把管理员锁在门外（只能连数据库手改）。
所以返回 `needs_setup=True` 引导去绑定。

**注意：这条路径也不给访问令牌** —— 绑定前同样进不去系统。

而且"绑定"与"第一次验证"是**同一个动作**：
验过待确认的密钥即完成绑定，管理员第一次登录不用走两轮。

#### 手写 TOTP 而不引 `pyotp`

TOTP 的核心只有 30 行（HMAC-SHA1 + 动态截断），标准库就够。
引入新依赖意味着审计清单要多一项、镜像体积要多一层、供应链面要扩大。

对一个要私有化部署的医疗系统，**可审计性比省事重要**。

算法层对着 **RFC 4226 的官方测试向量**测
（`755224` / `287082` / `359152` …）——
不是"我们自己算的和自己算的一致"，而是"和我们算的和标准一致"。

#### 测试

`tests/test_two_factor.py`（57 例）：

| 组 | 覆盖什么 |
|---|---|
| RFC 向量 | 10 个官方 HOTP 值 + TOTP=HOF 关系 |
| 算法层 | base32 无 padding、6 位补零、窗口 ±1 步（±2 步拒绝） |
| 端点 | **登录不返回令牌**、挑战令牌不能当访问令牌用、一次性、过期拒绝 |
| 防重放 | 同码不能复用两次、错误信息区分"重放"与"输错"、审计可区分 |
| 服务层 | 密钥明文不落库、重复 setup 不换密钥、revoke 不退化成"免 2FA" |
| 审计 | 挑战签发 / 失败 / 成功都留痕 |

### 15.2 失访预警：`overdue_plans()` 无人调用

#### 缺陷

`app/followup/service.py::overdue_plans()` 早就实现了 FR-8-06，
但**全仓库没有任何地方调用它** —— 只有定义处那一处引用。

`/followups` 端点是自己按 `status` 查的，不走预警逻辑；
也没有任何定时任务去扫。

结果：FR-8-06 在线上**永远不触发**。

#### 修法：三层接线

| 层 | 文件 | 职责 |
|---|---|---|
| 业务规则 | `app/followup/reminder.py` | 哪些计划算"即将到期" |
| 发送留痕 | `app/followup/notify.py` | 写审计、发短信（可配） |
| 触发 | `app/workers/scheduler.py` | 周期性地跑上面的逻辑 |

#### 幂等是接线的关键

`mark_reminded()` 把状态改成 `reminded`（而不是加个计数），
所以"已提醒"与"还没提醒"**互斥**。

这让**多副本部署**下的定时器不会重复发提醒：
每个副本都扫，但同一条计划只会被处理一次。

（更严格的方案是加 Redis 分布式锁，那是另一个话题。）

#### 为什么用队列而不是 Celery beat

本项目已经有一个 Redis 队列。再引入 Celery 意味着两套队列语义、
两套重试逻辑、两套监控，以及**一个新的部署组件** ——
对要私有化部署的医院系统是实打实的成本。

代价是**没有精确的 cron 语义**（不是"每天 8:00 整"）。
对"提前 14 天提醒"这种场景，分钟级偏差无所谓。
但如果将来要做"每天 8 点整生成日报"，这个调度器就不够了，
那时应该换 Celery beat 或系统 cron。

#### 提醒文本不含患者姓名

提醒会经短信网关发到手机，**锁屏预览会直接露出内容**。
所以文本里只有检查单号，让医生回系统里查。

#### 短信网关是部署配置，不是代码

`DR_SMS_WEBHOOK` 没配时，提醒仍然会写入审计日志与随访提醒记录，
**只是不外发**。

理由：在医疗场景里，"该联系这个患者了"这件事本身就是一个**医疗行为**。
如果只发短信不留痕，三个月后审计问"为什么这个患者没有按时复查"，
没人能回答。所以**留痕是硬要求**，外发是加分项。

外发失败**也不能**让整次扫描失败 —— 留痕已经做了。

#### 一个必要的模型改动：`patients.phone_enc`

原来 `Patient` 表**没有手机号**。

没有手机号，失访预警只能变成一条躺在待办清单里的**死记录** ——
因为**没有任何办法联系到患者**。

所以加了 `phone_enc`（同样 AES-256-GCM 加密，理由同 `name_enc`），
并接到建单流程（`PatientIn.phone`）。

#### 测试

`tests/test_followup_overdue.py`（32 例）：
窗口内/外、已提醒不再收、已完成不再收、逾期标记、
按紧急度排序、扫描幂等、dry-run 不改状态、
审计留痕且含 `overdue` 标志、短信失败不中断扫描、
端点权限边界、调度器状态如实上报、**调度器清理过期挑战**。

### 15.3 CI：文档写着"已接入"，仓库里没有

#### 缺陷

`docs/ARCHITECTURE.md §11.3` 写着"漂移检测已接入 CI"，
但仓库里**根本没有任何 CI 配置**。

而且当时 `dr_screen/` 目录**完全未被 git 跟踪** ——
仓库根在上一层（一个无关的 `app_ui_automation` 项目），
`git ls-files dr_screen` 返回 0。

一个医疗系统的"CI 已接入"如果只存在于文档里，等于没有：
**没人会因为它存在而少犯一次错**。

#### 修法

**先解决仓库归属。** `dr_screen` 现在是**独立的 git 仓库**，
不挂在那个无关项目的目录下 —— 把医疗软件推进一个
UI 自动化测试项目的仓库，是错误的。

**再补上流水线**（`.github/workflows/ci.yml`）：

| 守门条件 | 为什么 |
|---|---|
| `ruff check` | 静态检查 |
| `ruff format --check` | 格式统一 |
| `pytest` | 全部单元与集成测试 |
| `python -m app.migrate check` | **模型改了但忘了写迁移** -> 退出码 1（§11.3 的承诺） |
| `python -m app.kb validate` | 来源未授权 / 缺元数据 -> 退出码非 0（§10 的承诺） |
| `alembic upgrade head --sql` | 离线生成 PG DDL，保证两种方言都能跑（§11.5） |

后三条是**这个项目特有的**守门条件，不是通用模板 ——
它们把架构文档里的两处承诺变成了真的会红的检查。

#### 漂移检测守门：先 upgrade，再 check

`python -m app.migrate check` 单独跑会**误报**：
它比较的是「模型 vs 当前库」，而 CI 上是全新 checkout，库是**空的**。
于是报出一堆「缺表」的假漂移 —— 守门第一条就红，红久了就没人看了。

正确顺序是**先 upgrade 到 head，再 check**：

```bash
python -m app.migrate upgrade   # 库跑到 head
python -m app.migrate check     # 此时才有意义的漂移检测
```

真正的漂移是「迁移跑完了，但模型还有没建的东西（或反过来）」。

实测验证过这条守门**真的会红**：
往 `User` 模型里加一个字段但不写迁移，`check` 立刻报
`add_column: users.drift_probe_col` 并以退出码 1 结束。

（顺便修了另两个坑：CI 里 `DR_STORAGE_ROOT` 指向容器路径 `/app/data`，
在 GitHub runner 上是只读文件系统，命令直接崩；以及漂移检测用的
SQLite 文件要用独立的临时路径，不能碰开发库。）

#### 守门条件抽成 `scripts/ci.sh`

流水线 YAML 里的命令散在各处，改一处忘另一处很常见；
而且 **YAML 本身跑不了** —— 开发者想验证"我这次提交会不会红"，
只能推上去等 CI 反馈，或者在本地手动敲六条命令（很容易漏）。

抽成 `scripts/ci.sh` 后，流水线只调用这一个入口，
本地 `bash scripts/ci.sh`（或 `make ci`）得到**同样的结论**。

向量库集成测试（pgvector / Milvus）**默认不跑**：
需要真实服务，太慢且容易因网络抖动误红。
只在手动触发或打 tag 时跑。

前端单独一个 job（ESLint + TypeScript 构建）。

#### 顺手修的：ruff format 全仓统一

流水线里加了 `ruff format --check`，
但仓库有 **48 个文件**不符合格式（都是历史遗留）。

与其让这条检查一上来就红，不如**先把 48 个文件格式化**，
再把检查加进流水线 —— 否则第一版 CI 永远是红的，
红久了就没人看了。

现在 `ruff format --check app tests` 报
`133 files already formatted`。

### 15.4 补：还有第四例（挑战表只增不减）

写完 2FA 之后回头查，发现同一个形状还有第四例 ——
`app/core/twofactor.py::purge_expired()`，**只有定义，没有调用方**。

它自己的 docstring 就写着"定期清理是必要的 —— 这张表每天都会写入"。

修法：挂到失访预警的调度器上（那个线程本来就在跑）。
详见 §13.6。

**这一例和前三例不同。** 前三例是**功能没生效**（用户会察觉），
这一例是**功能生效了但配套没跟上**（用户不会察觉，直到表爆掉）。
后者更难被发现，因为它不产生任何可见的错误。

### 15.5 这一节的元教训

四项缺陷的**根因是同一个**：

> **"存在"被当成了"生效"。**

- 字段存在 ≠ 流程读它
- 函数存在 ≠ 有人调用它
- 文档写着 ≠ 仓库里有

怎么发现？靠**从入口倒推**：
从"用户/对端实际会走的那条路径"出发，
一路往下问"这一步真的会发生吗"。

具体做法是三条可复用的检查：

1. **grep 定义处，看引用处** —— `overdue_plans` 只有 1 处引用（就是定义）
2. **列字段，读使用处** —— `must_2fa` 只出现在模型与种子里
3. **对照文档承诺，找实现** —— "已接入 CI" -> `ls .github` -> 空

这三条都不是"跑测试"能发现的 ——
因为**测试也是照着"看起来对"的实现写的**。

> **2026-12-01 补充**：还漏掉了第四条 ——
> "grep 引用处"这条检查**必须对每一个新写的公共函数都做**。
> 前三条是被审计问出来的（"这个字段谁在读？"），
> 第四条是写完 2FA 之后**顺手回头看**才发现的。
> 教训：**新写的函数，如果不记得谁调它，它大概率就没人调。**

---

## 16. 启停脚本：把「跑起来」变成一件可验证的事

`scripts/start.sh` 与 `scripts/stop.sh` 把原先散在
`Makefile`（`api` / `web` / `docker-up` / `docker-down`）
与 `docs/DEPLOY.md` 里的启动方式收成两个入口。

### 16.1 「启动成功」不等于「进程起来了」

原来的写法是 `uvicorn app.main:app --reload &` ——
进程 fork 出去就算成功。但下面这些情况**进程都在跑，健康检查也可能全绿**，
而服务**不能用**：

| 情况 | 表现 | 为什么难发现 |
|---|---|---|
| schema 落后于代码 | 第一次写操作才报错 | 启动日志没有异常 |
| 知识库语料缺失 | 检索永远返回空 | 健康检查里 `kb_version` 照常有值 |
| **种子数据没写** | **登录永远失败** | 健康检查全绿，只是没人能登录 |
| 代理目标指错 | 前端页面能开，`/api` 全 502 | 界面上是"登录一直转圈" |

最后一条尤其阴 —— 看起来像后端挂了，其实是 Vite 的代理还指着
`127.0.0.1:8000`，而 API 起在 8010（因为 8000 被 Docker 占了）。

所以脚本把「成功」定义为**可验证的状态**：

1. 跑迁移（`app.migrate upgrade`）
2. 写种子数据（`app.seed` —— 幂等，每次跑都安全）
3. 拉起 uvicorn，**轮询 `/api/v1/health` 直到 200**
4. 拉起 Vite，**验证 `/api/v1/health` 能通过前端代理到达**

第 4 步是刻意加的：只检查「端口开着」会漏掉代理配错的情况。

### 16.2 停止要「停干净」

uvicorn `--reload` 会 fork 一个 reloader 父进程和一个子进程。
子进程**可能不在**我们 kill 的进程组里 —— 那样它变成孤儿，
**继续占着端口**，下次启动立刻 "Address already in use"。

所以停止的顺序是：

1. 按 **PID 文件**停（连进程组）
2. 兜底按**端口**停
3. **再按端口清一次残留**（专门收拾 `--reload` 的孤儿）
4. **验证端口真的空了**才报"已停止"

第 4 步是硬要求 —— 「发了 kill」不等于「进程死了」。

实测里第 3 步确实抓到了东西：
主进程 PID 停了之后，端口 8010 上还挂着 2 个进程，
被这一步清掉，端口才真正释放。

### 16.3 三个实现上踩到的坑

#### 坑 1：PID 文件记的是中间那层 shell

```bash
( cd "$BACKEND" && nohup "$py" -m uvicorn ... & echo $! > f )   # ← 错
```

`$!` 记的是**子 shell** 的 PID（它退出后 PID 文件就指向一个死进程）。
真正的 uvicorn 成了孤儿，停服务时去杀一个已经退出的 shell。

修法：用 `exec` 让进程**取代**子 shell，`$!` 就是目标进程本身。

#### 坑 2：后台进程持有 stdout 管道

```bash
nohup cmd > log 2>&1 &     # ← 还差一个 < /dev/null
```

不重定向 stdin 时，后台进程会**继承脚本的 stdout 管道**。
于是 `bash scripts/start.sh | tail` 这种用法会**永远卡住** ——
管道等不到 EOF（脚本退出了，但后台进程还握着写端）。

#### 坑 3：Vite 绑 IPv6，`nc -z 127.0.0.1` 看不见它

Vite 默认绑 `localhost`，在 macOS 上解析成 IPv6 `::1`
（`lsof` 显示 `TCP [::1]:5174`）。只查 IPv4 的话：

- 端口检查说"空闲" → 脚本以为前端没起来 → 报"前端 60s 内没起来"，
  而它其实 300ms 就 ready 了
- 打印给用户的地址 `http://127.0.0.1:5174` → **访问不了**

修法：端口检查同时查 IPv4 与 IPv6，打印地址用 `localhost`。

### 16.4 顺带发现的一个真问题：`.env` 是给容器写的

仓库里的 `.env` 里有：

```
DR_DATABASE_URL=postgresql+psycopg://drscreen:drscreen@postgres:5432/dr_screen
DR_STORAGE_ROOT=/app/data
```

这两个值在**容器里是对的，在本机是错的** ——
`postgres` 主机名解析不了，`/app` 在 macOS 上是只读挂载点，
照抄会得到一句看不懂的 `OSError: [Errno 30] Read-only file system: '/app'`。

所以本地模式会**检测容器内部值并换成本地可用值，同时明确告知**。
（环境变量优先级高于 `.env`，所以想连真实 PG 时
自己 `export DR_DATABASE_URL=...` 再跑脚本即可。）

> 这类"配置在某个环境是对的、在另一个环境是错的"最费时间 ——
> 报错信息指向的是文件系统权限，真正的原因是配置串了环境。
> 脚本宁可**自己改并说明**，也不要让用户去猜。

### 16.5 两条路径不合并

`local`（本机 venv + uvicorn + vite）与 `docker`（compose 全套）
的依赖、配置、启动顺序完全不同，所以**不合并成一个脚本**。
`stop.sh` 提供 `all` 模式一次停两种。
