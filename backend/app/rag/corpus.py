"""知识域定义与元数据校验（PRD §8.2 / FR-6-01 / FR-6-02）。

K1 分级标准 / K2 诊疗指南 / K3 治疗与用药 / K4 影像与设备 /
K5 报告规范 / K6 随访路径 / K7 患教素材 / K8 内部 SOP / K9 疑难病例
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class KnowledgeDomain(StrEnum):
    K1 = "K1"  # 分级标准
    K2 = "K2"  # 诊疗指南
    K3 = "K3"  # 治疗与用药
    K4 = "K4"  # 影像与设备
    K5 = "K5"  # 报告规范
    K6 = "K6"  # 随访路径
    K7 = "K7"  # 患教素材
    K8 = "K8"  # 内部 SOP
    K9 = "K9"  # 疑难病例


@dataclass(frozen=True)
class DomainSpec:
    code: str
    name: str
    description: str
    access_level: str  # staff | doctor | patient
    update_frequency: str
    default_status: str
    #: K9 病例卡不得作为诊断依据引用（PRD §8.2 关键约束）
    citable_in_report: bool = True


DOMAINS: dict[str, DomainSpec] = {
    "K1": DomainSpec(
        "K1", "分级标准", "ICDR 分级定义、4:2:1 规则、NSC R0-R4", "staff", "低（3-5 年）", "active"
    ),
    "K2": DomainSpec(
        "K2", "诊疗指南", "DR 诊疗指南推荐意见（含证据等级）", "doctor", "中（1-3 年）", "active"
    ),
    "K3": DomainSpec(
        "K3", "治疗与用药", "抗 VEGF 说明书、激光与手术适应证（不出剂量）", "doctor", "中", "active"
    ),
    "K4": DomainSpec(
        "K4", "影像与设备", "拍摄规范、设备参数、免散瞳注意事项", "staff", "低", "active"
    ),
    "K5": DomainSpec(
        "K5", "报告规范", "结构化报告模板、术语规范、编码映射", "doctor", "低", "active"
    ),
    "K6": DomainSpec(
        "K6", "随访路径", "分级-间隔映射表、失访处理、特殊人群路径", "doctor", "中", "active"
    ),
    "K7": DomainSpec(
        "K7",
        "患教素材",
        "疾病科普、饮食运动、复查重要性、常见误区",
        "patient",
        "高（季度）",
        "active",
    ),
    "K8": DomainSpec("K8", "内部 SOP", "复核流程、争议处理、危急值上报", "staff", "中", "active"),
    "K9": DomainSpec(
        "K9",
        "疑难病例",
        "脱敏疑难病例的影像特征-结论-理由三元组",
        "doctor",
        "持续",
        "draft",
        citable_in_report=False,
    ),
}

#: 权限级别
ACCESS_LEVELS = {"staff", "doctor", "patient"}

#: 必需元数据字段（缺失禁止发布）
REQUIRED_METADATA = (
    "domain",
    "title",
    "content",
    "source_doc",
    "version",
    "effective_date",
    "access_level",
    "status",
)


def validate_entry_metadata(entry: dict[str, Any]) -> list[str]:
    """返回缺失/非法的元数据字段列表；空列表表示可发布。"""
    errors: list[str] = []
    for field in REQUIRED_METADATA:
        value = entry.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            errors.append(f"缺失必需元数据: {field}")

    domain = entry.get("domain")
    if domain and domain not in DOMAINS:
        errors.append(f"未知知识域: {domain}")

    access = entry.get("access_level")
    if access and access not in ACCESS_LEVELS:
        errors.append(f"非法权限级别: {access}")

    status = entry.get("status")
    if status and status not in {"draft", "review", "active", "deprecated"}:
        errors.append(f"非法状态: {status}")

    exp = entry.get("expiry_date")
    eff = entry.get("effective_date")
    if exp and eff and exp < eff:
        errors.append("失效日期早于生效日期")

    return errors
