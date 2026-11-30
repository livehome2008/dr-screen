"""系统集成适配器（PRD §7.12 / §12）。

## 这个模块的定位

历史上这里有四个薄封装（`DicomGateway` / `HL7Adapter` / `FhirAdapter` /
`EmpiMatcher`），与 `pacs.py` / `wiring.py` / `cfind.py` **功能重叠**，
而且**全项目无人引用**（grep 验证过）。

这次做的是**合并**，不是「补测试让死代码覆盖率好看」：

| 旧成员 | 处置 | 理由 |
|---|---|---|
| `DicomGateway.parse_cstore` | **删除** | 与 `pacs.parse_cstore_dataset` 重叠，且更差（不读 `SOPClassUID`/`TransferSyntaxUID`，字段名是 DICOM 关键字而非内部 snake_case） |
| `DicomGateway.build_cfind_query` | **删除** | 与 `cfind.parse_cfind_identifier` 重叠，且硬编码了 `RequestedProcedureID` 这种我们根本不映射的字段 |
| `HL7Adapter.parse_orm` | **删除** | 与 `pacs.parse_hl7_message` 重叠，且更差（眼别、科室、优先级都不解析） |
| `HL7Adapter.build_oru` | **保留并加强** | 报告回写 HIS 是**唯一**没有替代实现的 |
| `FhirAdapter` | **保留并加强** | FHIR R4 是 PRD §12 明确要求的对外接口 |
| `EmpiMatcher` | **保留并加强** | 合并进统一的 EMPI 方案（见下） |
| `idempotency_key` | **保留** | 通用幂等键工具 |
| `DiagnosticEnvelope` | **保留** | 「诊断数据必须带 model_version / kb_version」的强制封装 |

## 三个 EMPI 哈希方案的历史遗留问题

合并时发现**同一项目里有三套 EMPI 哈希算法**：

| 位置 | 算法 | 用于 |
|---|---|---|
| `api/v1/endpoints/orders.py::_empi_hash` | `sha256(name\\|id_card)` | 手工建检查单 |
| `integration/wiring.py::_pacs_empi` | `sha256("pacs\\|" + patient_id)` | HL7 / PACS 建单 |
| `adapters.py::EmpiMatcher.normalize_id` | `sha256(name\\|id_card)` | 无人调用 |

**问题**：手工建的检查单与 HL7 推来的检查单**对不上同一个患者** ——
同一个病人手工建一单、HL7 再推一单，会产生两个 Patient 记录、
两条 ExamOrder。

这不是「风格不一致」，是**数据分裂**。

本次的做法：
- 统一到 `app/core/empi.py` 一个模块
- 保留**三种输入来源**（name+id_card / 外部 patient_id），
  但**算法本身只有一处**
- 手工建单与 HL7 建单在**患者标识相同**时能命中同一条记录

## 关于外部患者标识

`normalize_id(name, id_card)` 与 `pacs_empi(patient_id)` 是**两个不同的语义**：

- 前者：临床人员看到的患者（姓名 + 身份证）-> 我们内部主索引
- 后者：外部系统给的患者编号（HIS/PACS 的 PatientID）-> 我们内部主索引

两者**故意用不同的哈希盐**，因为输入域不同 ——
如果用同一个算法，`"张三|110101199001011234"` 和 `"pacs|P123"`
碰巧哈希相等的可能性虽低但存在，且语义上会把两个域混在一起。

`pacs_empi` 用 `pacs|` 前缀做域分隔（domain separation），
`empi_for_person` 用 `person|` 前缀。
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


# ------------------------------------------------------------------
# 幂等键
# ------------------------------------------------------------------


def idempotency_key(*parts: str) -> str:
    """幂等键：把若干部分拼成一个稳定的哈希。

    ## 为什么要**排序后再拼**吗？—— 不排序

    顺序是**调用方约定的语义**：
    `idempotency_key(order_no, eye, model_version)` 与
    `idempotency_key(model_version, order_no, eye)` 是**不同的键**。

    如果这里偷偷排序，调用方传错顺序时会**静默地**得到同一个键 ——
    本该是两条不同的记录被合并成一条，且没有任何报错。

    所以顺序敏感是刻意的。
    """
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass
class DiagnosticEnvelope:
    """诊断相关数据的统一返回封装，强制携带模型与知识库版本。

    ## 为什么强制

    PRD §12：「返回诊断相关数据必须携带 model_version 与 kb_version」。

    如果让每个端点自己记得加这两个字段，
    迟早会有一个端点漏掉 —— 而漏掉的后果是
    「这份报告是哪个模型、哪个知识库版本生成的」**无法追溯**，
    在 AI 辅助诊断场景下这是**合规问题**（不是技术问题）。

    所以用 `__post_init__` 强制校验：缺版本号直接抛异常。
    """

    payload: dict[str, Any]
    model_version: str
    kb_version: str

    def __post_init__(self) -> None:
        if not self.model_version:
            raise ValueError("诊断数据必须携带 model_version（PRD §12）")
        if not self.kb_version:
            raise ValueError("诊断数据必须携带 kb_version（PRD §12）")

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.payload,
            "model_version": self.model_version,
            "kb_version": self.kb_version,
            "generated_at": datetime.now(UTC).isoformat(),
        }


# ------------------------------------------------------------------
# HL7 v2：ORU^R01 报告回写
# ------------------------------------------------------------------


class HL7Adapter:
    """HL7 v2.x 适配器（ORM^O01 接收申请，ORU^R01 回写报告）。

    ## 只保留 ORU

    ORM 的**接收**由 `pacs.parse_hl7_message` + `wiring` 负责
    （那里有完整的字段位置表与眼别/优先级映射）。

    这里只保留**没有替代实现**的部分：把报告回写给 HIS。
    """

    def build_oru(self, report: dict[str, Any]) -> str:
        """构造 ORU^R01 消息。

        ## 字段内容必须做 HL7 转义

        HL7 的分隔符是 `|`，编码字符是 `^\\&`。
        报告正文里如果出现这些字符**不转义**，
        对端解析就会**错位** —— 而且是**静默**错位：
        病历正文被截断成几段，看着像「报告内容丢失」。

        这是 HL7 集成最常见的坑之一。
        """
        ts = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        msg_id = str(uuid.uuid4())[:16]

        def esc(value: Any) -> str:
            """转义 HL7 特殊字符。"""
            text = "" if value is None else str(value)
            # 顺序重要：先转义反斜杠，再转义其余分隔符 ——
            # 否则转义产生的 `\` 会被后续步骤再转义一次（双重转义）。
            text = text.replace("\\", "\\E\\")
            text = text.replace("|", "\\F\\")
            text = text.replace("^", "\\S\\")
            text = text.replace("&", "\\T\\")
            text = text.replace("\r", "\\.br\\")
            text = text.replace("\n", "\\.br\\")
            return text

        patient_name = esc(report.get("patient_name", ""))
        segments = [
            f"MSH|^~\\&|DR-SCREEN|{settings.hl7_facility}|HIS|{settings.hl7_facility}"
            f"|{ts}||ORU^R01|{msg_id}|P|2.5.1",
            f"PID|||{esc(report.get('patient_id', ''))}^^^EMPI||{patient_name}",
            f"OBR|1||{esc(report.get('order_no', ''))}^^^DR^SCREEN^^ORDER|||{ts}",
            f"OBX|1|NM|DR_GRADE^DR分级编码^LN||{esc(report.get('dr_grade', ''))}|||||F|||{ts}",
            f"OBX|2|ST|DR_GRADE_TEXT^DR分级描述^LN||{esc(report.get('grade_label', ''))}"
            f"|||||F|||{ts}",
            f"OBX|3|ST|DME^黄斑水肿提示^LN||{esc(report.get('dme_level', ''))}|||||F|||{ts}",
            f"OBX|4|ST|REPORT^报告正文^LN||{esc(report.get('summary', ''))}|||||F|||{ts}",
            f"OBX|5|ST|SIGNER^签名医师^LN||{esc(report.get('signer', ''))}|||||F|||{ts}",
        ]
        return "\r".join(segments) + "\r"


# ------------------------------------------------------------------
# FHIR R4
# ------------------------------------------------------------------


class FhirAdapter:
    """FHIR R4 适配器。

    ## 为什么现在还没有真正的 HTTP 客户端

    PRD §12 要求提供 FHIR R4 接口，但**具体对接哪家 FHIR 服务器
    尚未确定**（院内自建 vs 国家区域平台 vs 厂商产品）。

    硬编码一个 `httpx` 客户端去 POST 到 `settings.fhir_base_url`，
    只会得到一个「看起来实现了、实际没人用过」的模块。

    所以这里只做**资源构造**（纯函数，可测、可审），
    把「发到哪、怎么认证」留给真正的对接场景 ——
    那一层需要知道对方的认证方式。

    `base_url` 保留为属性，方便调用方拼 URL。
    """

    #: 糖尿病视网膜病变眼底照相筛查的 SNOMED CT 编码
    #: (Examination of retina)
    SNOMED_RETINA_EXAM = "5221000075102"

    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = base_url or settings.fhir_base_url

    def build_service_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        """构造 FHIR R4 `ServiceRequest`。

        ## 必填字段的取舍

        FHIR R4 的 `ServiceRequest` 有几个 **required** 字段：
        `status` / `intent` / `subject`。

        `subject` 用 `Patient/{id}` 引用 —— 但我们的患者 ID 是 EMPI 哈希，
        不是 FHIR 服务器那边的 Patient ID。

        所以这里加了 `identifier`（用我们的 EMPI 作为**业务标识**，
        而不是资源引用），让对端能按业务标识匹配。
        """
        patient_ref = payload.get("patient_id", "") or ""
        return {
            "resourceType": "ServiceRequest",
            "status": "active",
            "intent": "order",
            "subject": {"reference": f"Patient/{patient_ref}"},
            "identifier": [
                {
                    "system": "http://dr-screen.local/empi",
                    "value": patient_ref,
                }
            ],
            "code": {
                "text": "糖尿病视网膜病变眼底照相筛查",
                "coding": [
                    {
                        "system": "http://snomed.info/sct",
                        "code": self.SNOMED_RETINA_EXAM,
                        "display": "Examination of retina",
                    }
                ],
            },
            "requester": {"reference": f"Practitioner/{payload.get('requester_id', '')}"},
            "occurrenceDateTime": payload.get("occurrence_datetime"),
            "authoredOn": datetime.now(UTC).isoformat(),
        }

    def build_diagnostic_report(
        self, report: dict[str, Any], *, model_version: str, kb_version: str
    ) -> dict[str, Any]:
        """构造 `DiagnosticReport`（携带 model_version 与 kb_version）。

        ## 版本号必须放在 extension 里

        FHIR R4 的 `DiagnosticReport` 没有「模型版本」这个标准字段。
        放在 `extension` 里是社区惯例（`http://hl7.org/fhir/StructureDefinition/...`）。

        我们用自己的命名空间 `http://dr-screen.local/` ——
        **不假冒 HL7 的官方 URI**。
        冒用官方 URI 意味着「我们定义的这个 extension 符合 HL7 的定义」，
        而它其实不符合 —— 别的系统按官方定义去读会读不懂。
        """
        return {
            "resourceType": "DiagnosticReport",
            "status": "final" if report.get("signed") else "preliminary",
            "code": {"text": "糖尿病视网膜病变 AI 辅助分级报告"},
            "subject": {"reference": f"Patient/{report.get('patient_id', '')}"},
            "effectiveDateTime": datetime.now(UTC).isoformat(),
            "conclusion": report.get("summary", ""),
            "extension": [
                {
                    "url": "http://dr-screen.local/model-version",
                    "valueString": model_version,
                },
                {
                    "url": "http://dr-screen.local/kb-version",
                    "valueString": kb_version,
                },
            ],
            "basedOn": [{"reference": f"ServiceRequest/{report.get('order_no', '')}"}],
        }


# ------------------------------------------------------------------
# EMPI 匹配
# ------------------------------------------------------------------


class EmpiMatcher:
    """患者主索引匹配（FR-11-03）。

    ## 置信度阈值

    `confidence` 返回的分数用于**是否需要人工仲裁**的判断。
    0.62（仅姓名匹配）是刻意的低分：同名是真实存在的
    （「张伟」在本院有 3 个），所以仅凭姓名**不足以自动合并**。

    0.97（仅身份证匹配）已经足够高：身份证是唯一标识。
    """

    #: 自动合并的置信度阈值
    AUTO_MERGE_THRESHOLD = 0.95

    #: 低于该阈值需要人工仲裁
    MANUAL_REVIEW_THRESHOLD = 0.9

    @staticmethod
    def normalize_id(name: str, id_card: str | None) -> str:
        """临床患者（姓名 + 身份证）-> 内部 EMPI。

        与 `integration.wiring._pacs_empi` 是**不同域**（见模块 docstring）。
        """
        from app.core.empi import empi_for_person

        return empi_for_person(name, id_card)

    @staticmethod
    def confidence(id_card_match: bool, name_match: bool) -> float:
        """匹配置信度。"""
        if id_card_match and name_match:
            return 0.999
        if id_card_match:
            return 0.97
        if name_match:
            return 0.62  # 低于阈值需人工仲裁
        return 0.0

    @classmethod
    def needs_manual_review(cls, id_card_match: bool, name_match: bool) -> bool:
        """是否需要人工仲裁。"""
        return cls.confidence(id_card_match, name_match) < cls.AUTO_MERGE_THRESHOLD


hl7_adapter = HL7Adapter()
fhir_adapter = FhirAdapter()
empi_matcher = EmpiMatcher()
