# API 速查

Base URL：`/api/v1`

除 `/auth/login`、`/auth/2fa/*` 与 `/health` 外均需 `Authorization: Bearer <token>`。

---

## 认证

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/auth/login` | 登录，返回 access_token（需二次验证时返回挑战令牌） |
| GET | `/auth/me` | 当前用户信息 |
| POST | `/auth/2fa/setup` | 用挑战令牌换 TOTP 密钥 + 扫码载荷（**不消费**挑战） |
| POST | `/auth/2fa/verify` | 挑战令牌 + 6 位码 -> access_token |
| POST | `/auth/2fa/rebind` | 已登录用户重新绑定（换手机/换验证器） |
| POST | `/auth/2fa/confirm` | 已登录用户确认绑定 |

```bash
curl -X POST localhost:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"ophth","password":"ophth123"}'
```

### 二次验证（两步登录）

需要二次验证的账号（`users.must_2fa`，种子数据给 ADMIN 置 `True`）
**不会**在第一步拿到访问令牌。

**第一步 —— 密码：**

```json
// POST /auth/login  {"username":"admin","password":"admin123"}
{
  "status": "2fa_required",
  "challenge_token": "jyX9aUBuuQtIp8jLoCr-uK8SwZWGIarAShDrE8LECTQ",
  "expires_in": 300,
  "needs_setup": false
}
```

> **没有 `access_token`** —— 这是关键。
> 跳过第二步就等于没开 2FA，所以此时还进不去系统。

**第二步 —— 拿密钥（仅首次绑定需要）：**

```json
// POST /auth/2fa/setup  {"challenge_token":"jyX9..."}
{
  "secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ",
  "qr_payload": "otpauth://totp/DR-Screen%3Aadmin?secret=GEZD...&issuer=DR-Screen&algorithm=SHA1&digits=6&period=30",
  "confirmed": false
}
```

`qr_payload` 是标准的 `otpauth://` URI，
Google Authenticator / Microsoft Authenticator / 1Password 都能直接扫。

> 这个端点**不消费**挑战令牌 —— 后面 `/2fa/verify` 还要用。
> 重复调用会返回**同一个**密钥（不会让你扫了码却突然失效）。

**第三步 —— 验证：**

```json
// POST /auth/2fa/verify  {"challenge_token":"jyX9...","code":"123456"}
{
  "access_token": "eyJhbGciOiJIUzI1NiIs...",
  "token_type": "bearer",
  "expires_in": 28800,
  "user_id": "...",
  "role": "admin",
  "full_name": "系统管理员"
}
```

**两个错误情形要分清：**

| 响应 | 含义 | 用户该做什么 |
|---|---|---|
| `401 验证码错误或已失效` | 码输错了 | 检查输入 |
| `401 该验证码已使用过，请等待下一个验证码（最多 30 秒）` | 码是对的，但**这个 30 秒窗口已经用过了** | 等下一个码 |

第二种是**防重放**的正常表现：同一个 30 秒窗口内，
TOTP 码是完全相同的值，所以同一账号只能登录一次。

> **挑战令牌一次性。** 验证成功（或失败）后即失效 ——
> 一个挑战只允许一次尝试，这是防暴力破解的设计。
> 失败后需要重新 `POST /auth/login` 拿新挑战。

---

## 检查单

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | `/orders` | 技师+ | 创建检查单（内含患者建档） |
| GET | `/orders` | 全部 | 队列，按 `risk_score` 降序 |
| GET | `/orders/{id}` | 全部 | 详情（患者脱敏） |
| POST | `/orders/{id}/images` | 技师+ | 上传影像 + 质控判定 |
| POST | `/orders/{id}/infer` | 技师/眼科 | 执行推理 + 生成报告草稿 + 随访计划 |
| POST | `/orders/{id}/review` | 眼科+ | 复核：adopt / modify / reject / escalate |
| GET | `/orders/{id}/reviews` | 全部 | 复核历史 |
| GET | `/orders/{id}/double-review` | 全部 | 是否需要双人复核 |

### 上传影像（multipart）

```bash
curl -X POST localhost:8000/api/v1/orders/$ORDER/images \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@fundus.jpg"
```

响应关键字段：

```json
{
  "accepted": false,
  "quality_grade": "unusable",
  "quality_scores": {"blur": 0.81, "exposure": 0.12, ...},
  "defects": ["blur"],
  "retake_guidance": "图像模糊，请重新对焦后重新拍摄（原因：运动模糊）。..."
}
```

`accepted: false` 时检查单状态置为 `Rejected`，**不进入推理**。

### 复核

```bash
# 采纳并签名
curl -X POST localhost:8000/api/v1/orders/$ORDER/review \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"action":"adopt","final_grade":2,"doctor_opinion":"建议转诊","signature":"SIGN"}'

# 修改（必须带理由）
curl -X POST localhost:8000/api/v1/orders/$ORDER/review \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"action":"modify","final_grade":3,"reason_code":"ai_undercall","reason_text":"右眼下方见明显静脉串珠","signature":"SIGN"}'
```

---

## RAG

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/ask` | 医生/患者问答 |
| GET | `/kb/entries` | 条目清单（医学管理员） |
| POST | `/kb/entries` | 新增条目（草稿态，记录录入人） |
| POST | `/kb/entries/{id}/submit` | 提交复核（元数据不全则 409） |
| POST | `/kb/entries/{id}/review` | 复核意见 `{decision, comment}` |
| GET | `/kb/entries/{id}/reviews` | 复核状态（谁批了、还差几个） |
| POST | `/kb/entries/{id}/publish` | 发布（**双人复核**不满足则 409） |
| POST | `/kb/entries/{id}/send-back` | 退回修改 |
| POST | `/kb/entries/{id}/deprecate` | 废弃 |
| POST | `/kb/entries/{id}/renew-review` | 复审续期（同样要双人） |
| GET | `/kb/review-due` | 到期需复审清单 |
| GET | `/kb/governance` | 治理现状汇总 |
| POST | `/kb/snapshots` | 创建版本快照 |
| GET | `/kb/snapshots/{sid}/entries/{eid}` | 取回快照中的历史条目 |
| GET | `/kb/stats` | 索引统计 |
| GET | `/kb/search?q=...` | 检索调试 |
| GET | `/kb/vector-store` | 向量存储状态（ADMIN/ALGO_ENGINEER/AUDITOR/QC_MANAGER） |
| POST | `/kb/vector-store/sync?prune=` | 同步索引到向量库（ADMIN/ALGO_ENGINEER） |

### 向量存储状态

```bash
curl -H "Authorization: Bearer $ADMIN_TOKEN" \
  localhost:8000/api/v1/kb/vector-store
```

```json
{
  "vector_store": {
    "backend": "memory",
    "available": true,
    "degraded": false,
    "count": 128,
    "requested_backend": "pgvector",
    "effective_backend": "memory",
    "degraded_reason": "pgvector 不可用: no such table: kb_vector_entries",
    "configured_backend": "pgvector",
    "vector_dim": 1024
  },
  "index": {"total": 128, "index_hash": "…"},
  "configured_backend": "pgvector",
  "effective_backend": "memory",
  "degraded": true
}
```

`configured_backend`（配了什么）与 `effective_backend`（实际在跑什么）
分开报 —— 两者不一致说明向量库没接上，检索**仍然工作**（退回内存实现），
但不能当成向量库在正常跑。详见 `docs/ARCHITECTURE.md` §12。

同步到向量库：

```bash
curl -X POST "localhost:8000/api/v1/kb/vector-store/sync?prune=true" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

同步是**幂等**的（按条目内容哈希跳过未变更的条目）；
`prune=true` 会顺带删除向量库里已不存在的条目。

### 知识库治理（双人复核）
发布流程为 `draft → review → active → deprecated`，**发布需两位不同人员的有效通过记录**，
且录入人不得复核自己录入的条目。K1/K2/K3/K6/K7/K9 至少需 1 名医师通过。

```bash
# 1) 录入（草稿态）
curl -X POST localhost:8000/api/v1/kb/entries \
  -H "Authorization: Bearer $KEEPER_TOKEN" -H 'Content-Type: application/json' \
  -d '{"id":"KE-1","domain":"K6","title":"中度 NPDR 随访间隔",
       "content":"中度非增殖期 DR，建议 3 至 6 个月复查眼底照相。",
       "source_doc":"糖尿病视网膜病变分级诊疗服务技术方案","version":"2023",
       "effective_date":"2023-06-01","access_level":"doctor"}'

# 2) 提交复核
curl -X POST localhost:8000/api/v1/kb/entries/KE-1/submit -H "Authorization: Bearer $KEEPER_TOKEN"

# 3) 两位复核人分别通过
curl -X POST localhost:8000/api/v1/kb/entries/KE-1/review \
  -H "Authorization: Bearer $OPHTH_TOKEN" -H 'Content-Type: application/json' \
  -d '{"decision":"approve"}'

# 4) 发布（复核不足则 409，detail 说明还差几人）
curl -X POST localhost:8000/api/v1/kb/entries/KE-1/publish -H "Authorization: Bearer $KEEPER_TOKEN"
```

复核状态查询（`GET /kb/entries/{id}/reviews`）返回谁批了、还差几个：

```json
{
  "valid_approvals": 1,
  "physician_approvals": 1,
  "ready_to_publish": false,
  "blocking": ["双人复核未满足：现有有效通过 1 人，需要 2 人"]
}
```

**内容哈希绑定**：复核记录绑定当时的 `content_hash`；条目内容一旦被改动，
此前的通过记录立即失效，有效通过数归零，必须重新复核。

### 问答

```bash
curl -X POST localhost:8000/api/v1/ask \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"question":"中度 NPDR 多久复查？","audience":"doctor"}'
```

患者侧红线问题返回 `refused: true` 且 `citations: []`：

```json
{
  "answer": "该问题需要由眼科医师面诊评估，本系统无法提供用药、诊断或治疗建议。...",
  "refused": true,
  "refusal_reason": "问题涉及用药剂量，超出患者侧可回答范围",
  "citations": []
}
```

---

## 异步任务队列

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | `/orders/{id}/infer-async` | 技师+ | 提交异步推理，返回 `202` + `job_id` |
| GET | `/tasks` | 需登录 | 任务列表 |
| GET | `/tasks/backend` | 需登录 | 队列后端状态（redis / memory） |
| GET | `/tasks/{id}` | 需登录 | 任务状态与结果 |
| GET | `/tasks/{id}/events` | 需登录 | 进度事件历史（时序正序） |
| GET | `/tasks/{id}/stream` | 需登录 | **SSE** 实时进度推送 |

```bash
# 提交异步推理
curl -X POST localhost:8000/api/v1/orders/$ORDER/infer-async \
  -H "Authorization: Bearer $TOKEN"
# {"job_id": "...", "status": "pending", "stream_url": "/api/v1/tasks/{job_id}/stream"}

# 订阅进度（SSE）
curl -N localhost:8000/api/v1/tasks/$JOB/stream -H "Authorization: Bearer $TOKEN"
```

事件顺序为 **0% → 5% → … → 100%**（`RPUSH` 追加，非倒序）。

---

## 患者端（令牌鉴权，非 JWT）

患者端**不走 JWT / RBAC** —— 患者不是系统用户。
医师签发报告后生成**限时令牌**（默认 72 小时），
患者扫码即得。

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/patient/reports/{token}` | 令牌 | 通俗版报告（**不含专业判读细节**） |
| GET | `/patient/reports/{token}/verify` | 令牌 | 逐项溯源校验 |
| POST | `/patient/reports/{order_id}/token` | 眼科/全科 | 签发患者令牌 |
| GET | `/patient/orders/{order_id}/qr` | 眼科/全科 | 二维码内容（FR-5-05） |

```bash
# 医师侧：签发患者链接
curl -X POST localhost:8000/api/v1/patient/reports/$ORDER/token \
  -H "Authorization: Bearer $OPHTH_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{}'
# {"url": "/patient/report?token=...", "token": "..."}

# 患者侧：查看报告（无需登录）
curl localhost:8000/api/v1/patient/reports/$TOKEN
```

响应（**只含患者版字段**）：

```json
{
  "order_id": "…", "report_no": "RP-…",
  "patient_name": "张*明",
  "patient_text": "您的视网膜检查提示存在轻度糖网病变。",
  "summary_line": "…", "advice_text": "建议 12 个月后复查。",
  "signed_at": "2026-11-30T08:00:00+00:00",
  "verified": true,
  "content_hash": "…", "signature_hash": "…", "model_version": "…",
  "follow_up_action": "recheck", "follow_up_due": "2027-11-30T08:00:00+00:00"
}
```

**不返回** `findings_text` / `evidence_text` / `citations` /
`sections` / 病灶坐标 / 规则冲突标记 —— 患者看到专业判读细节
会自行解读分级、自我诊断。

**溯源校验**（逐项，不是单一布尔值）：

```json
{
  "verified": true,
  "content_hash_ok": true,
  "signed": true,
  "checks": [
    {"name": "内容哈希一致", "passed": true, "detail": "报告正文与签发时一致"},
    {"name": "已电子签名", "passed": true, "detail": "签名时间 2026-11-30T08:00:00+00:00"}
  ],
  "snapshot": {"report_no": "…", "content_hash": "…", "signature_hash": "…"},
  "notes": ["内容哈希覆盖报告正文（summary + sections + citations）",
            "签名哈希覆盖签名元信息（报告号|签名人|时间|签名值）",
            "两者需同时验证，缺一不可"]
}
```

> **签名哈希不能单独用于完整性验证** ——
> 它只覆盖签名元信息，不覆盖报告正文。
> 一份正文被改过的报告 `signature_hash` 依然原样，
> 完整性必须靠 `content_hash`。

**令牌失效统一 404**：过期、签名不对、格式非法对外**同一句文案**
（「链接无效或已过期，请联系医院重新获取」）——
区分开就成了令牌探测的 oracle。

**只有已签发（`SIGNED` / `FOLLOW_UP`）的报告对患者可见**，
草稿阶段的报告患者端查不到（内容还可能变）。

---

## 3D

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/three/demo/{grade}` | 分级驱动的示意场景（0-4） |
| GET | `/three/order/{order_id}` | 个人报告 3D 视图 |
| GET | `/three/lesion/{type}/explain` | 病灶患教解释 |

3D 相关响应恒带 `watermark`：

| 端点 | 水印文案 |
|---|---|
| `/three/demo/{grade}` | `示意演示数据 · 非真实病例` |
| `/three/order/{order_id}` | `示意可视化，不用于诊断与测量` |

> 注意字段名是 **`watermark`**（不是 `compliance_note`）。
> 演示场景与真实病例的水印文案**不同** ——
> 演示场景不含患者信息，可以公开访问（不要求鉴权）；
> 真实病例视图要求鉴权，且必须带「不用于诊断与测量」。

---

## 质控与运维

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/health` | 公开 | 健康检查（含 `engines` 实际引擎） |
| GET | `/metrics` | 需登录 | Prometheus 指标 |
| GET | `/qc/consistency` | 质控+ | 人机一致性（采纳率/修改率/Kappa） |
| GET | `/qc/drift` | 质控+ | 漂移告警（PSI / 修改率突增） |
| GET | `/qc/deviations` | 质控+ | 漏诊复盘样本 |
| GET | `/qc/operational` | 质控+ | 退图率 / P95 推理耗时 |
| GET | `/followups` | 全部 | 随访计划列表 |
| GET | `/followups/overdue` | 眼科/质控+ | **失访预警清单**（FR-8-06，只读） |
| POST | `/followups/scan` | 质控/管理员 | 手动触发一次失访预警扫描 |
| GET | `/followups/scheduler` | 质控/管理员 | 失访预警调度器状态（如实上报是否在跑） |
| GET | `/audit/logs` | 审计+ | 审计日志 |
| GET | `/audit/verify` | 审计+ | 校验哈希链完整性 |
| GET | `/audit/export` | 审计+ | 监管导出（导出动作本身进审计） |
| GET | `/models` | 全部 | 模型版本列表 |
| GET | `/models/registry` | 算法+ | 版本登记 + 复现索引 |
| GET | `/ops/schema` | 管理员+ | 当前 schema revision / 漂移状态 |
| GET | `/health/pacs` | 公开 | **PACS 集成状态**（DICOM SCP / C-FIND / HL7 MLLP 计数） |

### `GET /health/pacs`

PACS 集成服务的运行状态。**与 `/health` 分开**是因为
`/health` 是被 k8s 高频轮询的存活探针，不该承担诊断查询。

```json
{
  "dicom_scp": {
    "enabled": true,
    "running": true,
    "aet": "DRSCREEN",
    "mwl_aet": "DRSCREEN_MWL",
    "host": "127.0.0.1",
    "port": 11112,
    "accepted": 128,
    "rejected": 2,
    "errors": 0,
    "cfind_enabled": true,
    "cfind_queries": 17,
    "cfind_matches": 42,
    "cfind_errors": 0
  },
  "hl7_mllp": {
    "enabled": true,
    "running": true,
    "port": 2575,
    "received": 64,
    "acked": 64,
    "errors": 0
  },
  "timestamp": "2026-11-30T13:00:00+00:00"
}
```

| 字段 | 含义 |
|---|---|
| `dicom_scp.accepted` | 成功落盘的 C-STORE 影像数 |
| `dicom_scp.rejected` | 因缺少必需 tag 被拒的影像数（PACS 侧问题） |
| `dicom_scp.errors` | 我方处理失败的影像数 |
| `dicom_scp.mwl_aet` | **C-FIND 工作列表的 AE Title**（与 C-STORE 不同） |
| `dicom_scp.cfind_enabled` | 是否注册了 C-FIND 处理器（未注册时对端会收到「Abstract Syntax Not Supported」） |
| `dicom_scp.cfind_queries` | 收到的 C-FIND 查询数 |
| `dicom_scp.cfind_matches` | 返回的匹配条数 |
| `dicom_scp.cfind_errors` | 查询失败数（**含被拒绝的查询**：空条件、SERIES 层级） |
| `hl7_mllp.received` | 收到的 HL7 消息数 |
| `hl7_mllp.acked` | **成功回发的 ACK 数** |
| `hl7_mllp.errors` | 处理失败的 HL7 消息数 |

> **`acked < received` 且 `errors > 0`**：说明有消息处理失败并回了 `AE` ACK。
> **`acked` 远小于 `received`**：说明有消息**没回 ACK** —— HIS 会一直重发，
> 需要排查（`HL7_AUTO_CREATE_ORDER` 被关掉时是预期行为）。
> **`cfind_errors > 0`**：可能是对端发了**无条件查询**（会被拒绝以防拖垮数据库）
> 或 `SERIES` 层级（我们只支持 PATIENT/STUDY）——
> 这两种是**预期行为**，不是故障。

---

## DICOM C-FIND 工作列表（协议侧，非 REST）

工作列表不是 REST 端点 —— 它是 **DICOM 协议**上的查询，
由 PACS / RIS 作为 SCU 发起。

| 项 | 值 |
|---|---|
| SOP Class UID | `1.2.840.10008.5.1.4.1.2.1.1`（Patient Root Query/Retrieve - FIND） |
| 传输 | 与 C-STORE **同一个端口、同一个 SCP** |
| AE Title | `DR_DICOM_MWL_AET`（默认 `DRSCREEN_MWL`） |
| 层级 | `PATIENT` / `STUDY`（`SERIES` 会被明确拒绝） |
| 上限 | 单次查询最多返回 500 条 |

**支持的查询条件**：

| DICOM key | 说明 |
|---|---|
| `PatientID` | HIS 患者标识（走 EMPI 哈希匹配，与建单同一套算法） |
| `StudyID` / `AccessionNumber` | 精确匹配申请号 |
| `StudyDate` | DICOM 区间语法：`20260101` / `20260101-` / `-20260101` |
| `QueryRetrieveLevel` | `PATIENT` 或 `STUDY` |

**未知 key 一律忽略**（真实 PACS 会带一堆我们不关心的字段）。

> **响应里的患者姓名是脱敏的**（`张*明`）——
> 工作列表是广域可见的，给全名意味着任何一台连上该端口的设备
> 都能拖走全院患者姓名。需要全名请走 REST 接口（有 RBAC 保护）。

---

## 失访预警（FR-8-06）

随访计划在快到期或已过期时进入**待办清单**，
提醒"该联系这个患者了"。

### `GET /followups/overdue`

只读地列出即将到期（默认提前 14 天）或已过期的随访计划。
**不标记、不发送** —— 看清单不产生副作用。

```json
{
  "days_before": 14,
  "count": 3,
  "overdue_count": 1,
  "items": [
    {
      "plan_id": "...",
      "order_id": "...",
      "order_no": "EX2026...",
      "patient_id": "...",
      "grade": 2,
      "action": "recheck",
      "due_date": "2026-12-15T00:00:00+00:00",
      "days_until_due": 5,
      "overdue": false,
      "status": "planned",
      "message": "[DR-Screen] 随访将于 2026-12-15 到期（还剩 5 天），检查单 EX2026..."
    }
  ]
}
```

按到期时间**从近到远**排 —— 最紧急的排最前面。

> 字段结构与 `POST /followups/scan` 的 `results` **完全一致**
> （扫描结果只多一个 `notified`）——
> 两者都由 `app.followup.notify.notify_payload` 产出。
> 曾经各写一份字段字典，会慢慢漂移（见 ARCHITECTURE.md §13.7）。
>
> `message` **不含患者姓名** —— 它会发到手机上，锁屏预览会直接露出内容。

### `POST /followups/scan`

执行一次完整扫描：扫出到期计划 -> **写审计留痕** -> （可选）外发短信 -> 标记已提醒。

```json
{
  "scanned": 3,
  "notified": 2,
  "results": [
    {
      "plan_id": "...",
      "days_until_due": -2,
      "overdue": true,
      "notified": true
    }
  ]
}
```

> **幂等**：标记后状态变成 `reminded`，不会再次入选。
> 所以重复调用（以及多副本部署时每个副本各跑一次）都**不会重复提醒**。

> **留痕必做，外发可选**：短信网关（`DR_SMS_WEBHOOK`）没配时，
> `notified` 为 `false`，但审计日志**照常写入** ——
> "该联系这个患者了"本身就是医疗行为，必须可追溯。

> 提醒文本**不含患者姓名** —— 它会发到手机上，锁屏预览会直接露出内容。
> 文本里只有检查单号。

### `GET /followups/scheduler`

失访预警调度器的状态。**如实上报**（包括"没开"）：

```json
{
  "enabled": false,
  "running": false,
  "interval_seconds": 3600,
  "days_before": 14,
  "runs": 0,
  "errors": 0,
  "last_error": null
}
```

> `enabled: false` 时用 `POST /followups/scan` 手动兜底。
> 生产部署用 `DR_ENABLE_FOLLOWUP_SCHEDULER=true` 打开自动扫描。

---

## 角色矩阵

| 角色 | 可做 |
|---|---|
| `technician` | 创建检查单、上传影像、触发推理 |
| `primary_doctor` | 技术师 + 查看复核队列 |
| `ophthalmologist` | 技术师 + 复核签名 |
| `reading_center_doctor` | 复核签名 + 跨机构查看 |
| `qc_manager` | 复核 + 质控 + 审计查看 + 知识维护 |
| `medical_keeper` | 知识库 CRUD、提交复核、发布（**不能复核自己录入的条目**） |
| `algo_engineer` | 模型注册 + 漂移 + 偏差样本 |
| `admin` | 全部 |
| `auditor` | 审计查看与导出 + 治理看板只读 |
| `patient` | 患者侧问答（需独立前端与命名空间） |

> **患者端报告查询不走 RBAC** —— 用限时令牌（`/patient/reports/{token}`）。
> 签发令牌需要 `ophthalmologist` / `primary_doctor`；
> 查询令牌只对**该令牌对应的那一份订单**有效（结构性隔离，非 if 判断）。

> 知识条目复核（`POST /kb/entries/{id}/review`）的角色为
> `medical_keeper` / `admin` **加上**医师角色
> （`ophthalmologist` / `reading_center_doctor` / `primary_doctor`）。
> 医学域条目（K1/K2/K3/K6/K7/K9）至少需 1 名医师通过才能发布。

---

## 错误码

| 状态码 | 含义 |
|---|---|
| 401 | 凭证无效或过期 |
| 403 | 权限不足 / 跨机构访问被拒 / 双人复核未满足 |
| 404 | 资源不存在；**患者端令牌无效或过期也返回 404**（统一文案，不区分原因） |
| 409 | 状态机非法迁移 / 报告已签名 / 订单状态不允许当前操作 |
| 413 | 文件超限 |
| 415 | 不支持的文件类型 |
| 422 | 校验失败（缺理由、缺引用、元数据不完整等） |
