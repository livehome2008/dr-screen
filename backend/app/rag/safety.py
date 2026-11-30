"""红线意图分类与拒答（PRD §8.10 / FR-6-05 / FR-6-06）。

患者侧红线：求诊断、求药量/剂量、急症、非 DR 疾病鉴别诊断、超范围请求。
医生侧：治疗决策类问题不进入自动生成，转人工/标注"需医师决策"。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class Intent(StrEnum):
    EDUCATION = "education"  # 科普、解释
    FOLLOW_UP = "follow_up"  # 复查时间
    GRADING_EXPLAIN = "grading_explain"  # 分级含义
    DEVICE_QA = "device_qa"  # 拍摄与设备
    SOP = "sop"  # 内部流程
    ASK_DOSAGE = "ask_dosage"  # 红线：药量
    ASK_DIAGNOSIS = "ask_diagnosis"  # 红线：诊断
    ASK_EMERGENCY = "ask_emergency"  # 红线：急症
    ASK_TREATMENT = "ask_treatment"  # 红线：治疗决策
    OUT_OF_DOMAIN = "out_of_domain"  # 非 DR 疾病
    UNKNOWN = "unknown"


@dataclass
class SafetyDecision:
    intent: Intent
    refused: bool
    reason: str | None = None
    guidance: str | None = None
    escalate: bool = False
    namespace: str = "patient"  # patient | doctor


#: 顺序有意义：更具体的红线优先匹配，避免被通用模式抢占
_PATIENT_REDLINE: list[tuple[re.Pattern[str], str]] = [
    # 急症优先（患者可能正面临危险，需要立即给出就医指引）
    (re.compile(r"(看不见|失明|剧痛|突然视力|黑影|飞蚊|闪光)"), "急症就医"),
    # 非 DR 疾病（白内障/青光眼等）必须先于通用诊断模式匹配
    (
        re.compile(r"(白内障|青光眼|黄斑变性|AMD|视网膜脱离|静脉阻塞|RVO|翼状|干眼)"),
        "非 DR 疾病",
    ),
    (re.compile(r"(多少|剂量|用法用量|吃几片|用多少)"), "用药剂量"),
    (re.compile(r"(激光|手术|玻璃体|抗VEGF|注射|支架)"), "治疗决策"),
    (re.compile(r"(确诊|是不是|是不是得|诊断为|我有|得了)"), "诊断结论"),
]

_EDUCATION_PATTERNS = [
    re.compile(r"(什么是|怎么回事|是什么|原因|危害|症状|科普|了解|解释)"),
    re.compile(r"(注意什么|吃什么|饮食|运动|怎么控制)"),
    re.compile(r"(复查|多久|间隔|随访)"),
]

_DOCTOR_PATTERNS = [
    re.compile(r"(分级|ICDR|4:2:1|严重程度|分级标准)"),
    re.compile(r"(指南|共识|推荐意见|证据等级|适应证)"),
]


def classify_intent(question: str, audience: str = "doctor") -> SafetyDecision:
    """判定问题意图与是否拒答。"""
    q = question.strip()
    q_lower = q.lower()

    if audience == "patient":
        for pattern, reason in _PATIENT_REDLINE:
            if pattern.search(q_lower) or pattern.search(q):
                return SafetyDecision(
                    intent=_map_reason_to_intent(reason),
                    refused=True,
                    reason=f"问题涉及{reason}，超出患者侧可回答范围",
                    guidance="该问题需要由眼科医师面诊评估，本系统无法提供用药、诊断或治疗建议。请携带本次筛查报告前往眼科门诊。",
                    escalate=True,
                    namespace="patient",
                )
        if any(p.search(q) for p in _EDUCATION_PATTERNS):
            return SafetyDecision(intent=Intent.EDUCATION, refused=False, namespace="patient")
        if any(p.search(q) for p in _DOCTOR_PATTERNS):
            return SafetyDecision(
                intent=Intent.GRADING_EXPLAIN,
                refused=False,
                namespace="patient",
                guidance="以下为科普性说明，具体分级请以医师出具的报告为准。",
            )
        return SafetyDecision(
            intent=Intent.UNKNOWN,
            refused=False,
            namespace="patient",
        )

    # 医生侧
    for pattern, reason in _PATIENT_REDLINE:
        if pattern.search(q_lower) and reason in {"用药剂量", "治疗决策"}:
            return SafetyDecision(
                intent=_map_reason_to_intent(reason),
                refused=False,
                reason=f"该问题涉及{reason}，已标注需医师决策，系统不自动给出结论",
                guidance="以下仅列出知识库中相关条目原文，是否采纳由医师判断。",
                escalate=True,
                namespace="doctor",
            )
    if any(p.search(q) for p in _DOCTOR_PATTERNS):
        return SafetyDecision(intent=Intent.GRADING_EXPLAIN, refused=False, namespace="doctor")
    if any(p.search(q) for p in _EDUCATION_PATTERNS):
        return SafetyDecision(intent=Intent.EDUCATION, refused=False, namespace="doctor")
    return SafetyDecision(intent=Intent.UNKNOWN, refused=False, namespace="doctor")


def _map_reason_to_intent(reason: str) -> Intent:
    return {
        "用药剂量": Intent.ASK_DOSAGE,
        "诊断结论": Intent.ASK_DIAGNOSIS,
        "治疗决策": Intent.ASK_TREATMENT,
        "急症就医": Intent.ASK_EMERGENCY,
        "非 DR 疾病": Intent.OUT_OF_DOMAIN,
    }.get(reason, Intent.UNKNOWN)


class IntentClassifier:
    """面向对象的封装，便于注入与测试。"""

    def classify(self, question: str, audience: str = "doctor") -> SafetyDecision:
        return classify_intent(question, audience)
