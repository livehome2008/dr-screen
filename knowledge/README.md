# 知识库（Knowledge Base）

> 本目录的语料是**工程演示语料**。正式注册版本必须由医学部基于**获授权的指南原文**
> 逐条录入，并执行双人复核发布流程（PRD §16 R6 版权风险）。

## 目录

```
knowledge/
├── manifest.json     # 治理清单：授权来源登记 + 复审策略 + 知识库版本
├── entries.jsonl     # 知识条目（每行一条 JSON）
└── snapshot.json     # 版本快照元数据
```

## 条目结构

每条条目携带**三元组元数据**（来源 + 版本 + 生效日期），这是 PRD 原则 3 的落地：

```json
{
  "id": "K6-FU-2",
  "domain": "K6",
  "title": "中度 NPDR 随访间隔",
  "clause_no": "11.3",
  "section_path": "随访路径",
  "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
  "publisher": "国家卫生健康委相关专家共识",
  "version": "2023",
  "effective_date": "2023-06-01",
  "evidence_level": "推荐意见",
  "population": [],
  "access_level": "doctor",
  "status": "active",
  "next_review_date": "2027-11-29",
  "tags": ["grade_2", "followup_3_6m", "referral"],
  "content": "中度非增殖期 DR，建议 3 至 6 个月复查眼底照相，同时应转诊至上级医疗机构眼科。"
}
```

`next_review_date` 是**下次复审到期日**：到期未复审的条目会被检索层直接排除
（既不出现在问答结果里，也不得作为报告依据）。

## 九个知识域

| 域 | 名称 | 权限 | 用途 | 可作报告依据 | 复审周期 |
|---|---|---|---|---|---|
| K1 | 分级标准 | staff | ICDR 定义、4:2:1 规则 | ✅ | 36 月 |
| K2 | 诊疗指南 | doctor | 推荐意见、证据等级 | ✅ | 24 月 |
| K3 | 治疗与用药 | doctor | 适应证范围（**不含剂量**） | ✅ | 24 月 |
| K4 | 影像与设备 | staff | 拍摄规范、设备参数 | ✅ | 12 月 |
| K5 | 报告规范 | doctor | 模板、术语、合规要求 | ✅ | 12 月 |
| K6 | 随访路径 | doctor | 分级-间隔映射 | ✅ | 12 月 |
| K7 | 患教素材 | patient | 科普、饮食运动、就医提示 | ✅ | 3 月 |
| K8 | 内部 SOP | staff | 复核流程、争议处理 | ✅ | 12 月 |
| K9 | 疑难病例 | doctor | 脱敏病例三元组 | ❌ **不可作为报告依据** | 12 月 |

复审周期同时登记在 `manifest.json` 的 `review_policy.interval_months`，
两侧必须一致 —— 不一致时以清单为准，`python -m app.kb validate` 会报出来。

## 权限模型

`access_level` 决定可见性，与 `UserRole` 解耦：

- `staff`：全体员工（技师、SOP）
- `doctor`：医师及以上
- `patient`：患者侧（仅 K7）

检索阶段做**硬过滤**（先于语义排序）：患者永远检索不到 doctor/staff 域条目。
这比在生成后再过滤更安全——过滤后的条目根本不会进入 top-k，挤不掉相关结果。

## 发布流程：双人复核

```
草稿(draft) → 提交复核(review) → 双人通过 → 生效(active) → 废弃(deprecated)
                    ↑                                    │
                    └──────────── 退回修改 ────────────────┘
```

这是「知识库正式化」（`docs/ARCHITECTURE.md` §8 第 2 项）的**机制层**。四条硬约束：

| 约束 | 实现 | 违反时 |
|---|---|---|
| **双人复核** | 至少 2 位**不同人员**的有效通过记录 | 409，差几人说清 |
| **职责分离** | 录入人不得复核自己录入的条目 | 409「职责分离」 |
| **医师复核** | K1/K2/K3/K6/K7/K9 至少 1 名医师通过 | 409「医师复核」 |
| **内容绑定** | 复核记录绑定 `content_hash`，内容一改旧记录失效 | 有效通过数归零 |
| **元数据完整** | `domain/title/content/source_doc/version/effective_date/access_level/status` | 禁止提交复核 |

关键设计：**审核通过记录绑定内容哈希**。审过 A、改成 B、直接上线 ——
这是一条真实存在的事故路径；绑定哈希后，改内容自动使旧通过记录失效，必须重新复核。

### 状态机

`draft → review → active → deprecated`，迁移显式且单向（`app/kb/service.py::ALLOWED_TRANSITIONS`）。
`deprecated` 不物理删除，保证历史报告的依据可复现（FR-6-07）。

### API

| 端点 | 说明 |
|---|---|
| `POST /kb/entries` | 新建（草稿态，记录录入人） |
| `POST /kb/entries/{id}/submit` | 提交复核（元数据不全则拒绝） |
| `POST /kb/entries/{id}/review` | 提交复核意见（approve / reject） |
| `GET /kb/entries/{id}/reviews` | 复核状态（谁批了、还差几个） |
| `POST /kb/entries/{id}/publish` | 发布（双人复核不满足则 409） |
| `POST /kb/entries/{id}/send-back` | 退回修改 |
| `POST /kb/entries/{id}/deprecate` | 废弃 |
| `POST /kb/entries/{id}/renew-review` | 复审续期（同样要双人） |
| `GET /kb/review-due` | 到期需复审清单 |
| `GET /kb/governance` | 治理现状汇总 |
| `POST /kb/snapshots` | 创建版本快照（内容副本） |
| `GET /kb/snapshots/{sid}/entries/{eid}` | 取回快照中的历史条目 |

审批角色：录入/发布为 `medical_keeper` / `admin`；复核为上述角色**加上**医师角色
（`ophthalmologist` / `reading_center_doctor` / `primary_doctor`）。

## 治理清单 `manifest.json`

登记三件事：

1. **`kb_version`** —— 报告与 finding 上报的知识库版本标识
2. **`sources`** —— 哪些指南/共识/说明书是**获授权可录入**的。
   语料中出现的 `source_doc` 必须在清单内，否则无法证明该条目的版权与
   医学来源合法（PRD §16 R6）。未登记 = 未授权（默认拒绝，不是默认放行）。
3. **`review_policy`** —— 各域复审周期与到期处理方式（`exclude` / `warn`）

## 命令行

```bash
cd backend

python -m app.kb manifest     # 查看治理清单
python -m app.kb validate     # 校验语料与清单一致性（来源授权 / 元数据 / 复审日）
python -m app.kb governance   # 数据库侧治理现状
python -m app.kb due          # 列出到期需复审的条目
python -m app.kb snapshot     # 创建知识库版本快照
python -m app.kb import       # 把语料导入数据库（草稿态，需复核后发布）
```

`validate` 的退出码非 0 表示校验未通过 —— 可直接挂到 CI 上，
防止未授权来源的条目被合入。

## 随访间隔的来源

FR-8-01 要求随访间隔**可追溯到具体条目**，因此不在代码里硬编码。
`followup/service.py::find_follow_up_rule()` 从 K6 中按 `grade_{n}` 标签检索条目，
再用正则解析其中的"X 至 Y 个月"。解析失败才使用 `FALLBACK_INTERVALS` 兜底，
且兜底记录的 `knowledge_entry_id` 为 `None`，便于质检发现配置缺失。

## 生成语料

```bash
cd backend && python -m app.seed.knowledge_seed
```

**注意**：当前 `entries.jsonl` 是**工程演示语料**，按 PRD 结构编写，用于打通链路与建立评测基线。
正式注册版本必须由医学部基于**获授权的指南原文**逐条录入，并执行双人复核发布流程。
版权风险见 PRD §16 R6。

## 生产环境建议

1. 条目内容与元数据分离存储到受控的医学知识库，检索层只保留索引副本
2. 索引同步到 Milvus/pgvector（`rag/store.py::KnowledgeIndex` 已抽象为可替换接口）
3. 发布流程接入审批工作流，发布者与审核者不可为同一人（**当前已由服务层强制**）
4. 定期复审：条目的 `expiry_date` / `next_review_date` 到期后自动从检索中排除（**已实现**）
5. 快照内容副本目前存在数据库 JSON 列里；生产建议转对象存储并做 WORM 留存
