"""受控生成层（PRD §8.6）。

控制手段：
  模板槽位化（12 个固定段落模板，LLM 只填槽位）
  temperature = 0 + 固定 seed（可复现）
  引用绑定（每句绑定 ≥1 个 chunk id，否则丢弃）
  词表约束（禁止"确诊/必须手术/治愈"等断言）
  数字白名单（结构化输入 ∪ 引用原文）
  长度约束（患者版 ≤ 300 字，依据段 ≤ 500 字）
  后置审核模型（引用支撑性二分类；不可用时用规则校验替代）
  降级链：LLM → 模板引擎 → 静态说明
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

#: 禁止出现的断言性词汇（词表约束）
BANNED_TERMS = (
    "确诊",
    "必须手术",
    "治愈",
    "一定能",
    "保证",
    "诊断为",
    "已确诊",
    "无需就医",
    "不用去医院",
)

#: 允许替代的说法
TERM_REPLACEMENTS = {
    "确诊": "提示",
    "诊断为": "提示为",
    "已确诊": "提示存在",
    "治愈": "控制",
    "必须手术": "需进一步评估是否需要",
    "一定能": "可能",
    "保证": "尽可能",
}

NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")

#: 报告的 12 个固定段落模板（FR-5-01）
REPORT_SECTIONS = (
    "exam_info",
    "image_quality",
    "lesion_findings",
    "grading_conclusion",
    "dme_note",
    "follow_up_advice",
    "evidence",
    "doctor_opinion",
    "patient_summary",
    "compliance_note",
    "model_version",
    "signature",
)


@dataclass
class Citation:
    entry_id: str
    title: str
    clause_no: str | None
    source_doc: str
    version: str
    effective_date: str | None
    publisher: str | None
    domain: str
    score: float = 0.0
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "title": self.title,
            "clause_no": self.clause_no,
            "source_doc": self.source_doc,
            "version": self.version,
            "effective_date": self.effective_date,
            "publisher": self.publisher,
            "domain": self.domain,
            "score": round(self.score, 4),
        }


@dataclass
class GeneratorOutput:
    text: str
    citations: list[Citation] = field(default_factory=list)
    generator: str = "template"  # llm | template | static
    degraded: bool = False
    confidence: float = 0.0
    warnings: list[str] = field(default_factory=list)
    trace: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "citations": [c.to_dict() for c in self.citations],
            "generator": self.generator,
            "degraded": self.degraded,
            "confidence": self.confidence,
            "warnings": self.warnings,
            "trace": self.trace,
        }


def enforce_vocabulary(text: str) -> tuple[str, list[str]]:
    """词表约束：替换断言性词汇并记录告警。"""
    warnings: list[str] = []
    out = text
    for banned, repl in TERM_REPLACEMENTS.items():
        if banned in out:
            warnings.append(f"命中禁用词「{banned}」，已替换为「{repl}」")
            out = out.replace(banned, repl)
    return out, warnings


def enforce_number_whitelist(text: str, allowed: set[str]) -> tuple[str, list[str]]:
    """数字白名单：只允许出现结构化输入 ∪ 引用原文中的数字。"""
    warnings: list[str] = []
    out = text
    for num in set(NUMBER_RE.findall(text)):
        if num not in allowed:
            warnings.append(f"数字「{num}」不在白名单内，已移除")
            out = re.sub(rf"(?<![\d.]){re.escape(num)}(?![\d.])", "〔数值已校验移除〕", out)
    return out, warnings


def build_number_whitelist(structured: dict[str, Any], citation_snippets: list[str]) -> set[str]:
    """从结构化输入与引用原文收集允许出现的数字。"""
    allowed: set[str] = set()

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, (list, tuple, set)):
            for v in obj:
                _walk(v)
        elif isinstance(obj, bool):
            return
        elif isinstance(obj, (int, float)):
            allowed.add(str(obj))
            allowed.add(str(int(obj)) if float(obj).is_integer() else str(obj))
        elif isinstance(obj, str):
            for n in NUMBER_RE.findall(obj):
                allowed.add(n)

    _walk(structured)
    for snip in citation_snippets:
        for n in NUMBER_RE.findall(snip):
            allowed.add(n)
    return allowed


def truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def post_check_support(text: str, citations: list[Citation]) -> tuple[bool, list[str]]:
    """后置审核：引用支撑性二分类的规则实现。

    规则：文本中的每个"断言性句子"（含数字或等级词）都必须能被至少一条引用的
    snippet 关键词覆盖，否则视为支撑不足。
    """
    issues: list[str] = []
    if not citations:
        return False, ["无任何引用绑定"]
    corpus = " ".join(c.snippet for c in citations if c.snippet)
    if not corpus:
        return False, ["引用缺少原文片段，无法校验支撑性"]
    sentences = [s for s in re.split(r"(?<=[。！？])", text) if s.strip()]
    key_terms = set(re.findall(r"[一-鿿]{2,6}|[A-Za-z]{3,}", corpus))
    for s in sentences:
        nums = NUMBER_RE.findall(s)
        if not nums and len(s) < 8:
            continue
        terms = set(re.findall(r"[一-鿿]{2,6}", s))
        if not (terms & key_terms) and not any(n in corpus for n in nums):
            issues.append(f"句子缺少引用支撑: {s.strip()[:30]}")
    return (len(issues) == 0), issues


# ------------------------------------------------------------------
# 模板引擎（降级路径，永远可用）
# ------------------------------------------------------------------
def render_template_sections(
    *,
    structured: dict[str, Any],
    citations: list[Citation],
    patient_text: str = "",
    summary: str = "",
) -> dict[str, str]:
    """按 12 段模板渲染报告正文。"""
    grade_label = structured.get("grade_label", "")
    structured.get("dr_grade", 0)
    dme_label = structured.get("dme_label", "")
    quality_label = structured.get("quality_label", "")
    advice = structured.get("advice", "")
    evidence_lines = []
    for i, c in enumerate(citations, start=1):
        evidence_lines.append(
            f"[{i}] {c.title}；来源：{c.source_doc}"
            f"{'（' + c.version + '）' if c.version else ''}"
            f"{'；生效日期 ' + c.effective_date if c.effective_date else ''}"
            f"{'；发布机构 ' + c.publisher if c.publisher else ''}"
        )
    evidence_text = (
        "\n".join(evidence_lines)
        if evidence_lines
        else "（本次结论未匹配到有效的指南条目，需人工补充依据）"
    )

    sections = {
        "exam_info": (
            f"检查项目：糖尿病视网膜病变 AI 辅助筛查（免散瞳彩色眼底照相）\n"
            f"分级结论：{grade_label}\n"
            f"DME 提示：{dme_label}"
        ),
        "image_quality": (
            f"图像质量评估：{quality_label}\n"
            f"说明：图像质量结论由自动质控模型给出，供技师复拍决策与医师参考。"
        ),
        "lesion_findings": structured.get("lesion_text", "未检出明确病灶。"),
        "grading_conclusion": (
            f"{summary or f'AI 辅助分级结果为{grade_label}。'}\n"
            f"判定依据：{structured.get('evidence_text', '')}"
        ),
        "dme_note": (
            f"{dme_label}。本结论基于彩色眼底照相的替代指标，仅为提示级别，"
            f"中心受累情况建议 OCT 进一步确认。"
        ),
        "follow_up_advice": advice,
        "evidence": evidence_text,
        "doctor_opinion": structured.get("doctor_opinion", "（待医师填写）"),
        "patient_summary": patient_text or structured.get("summary_line", ""),
        "compliance_note": (
            "本报告由 AI 辅助生成，仅供具有执业资质的医师临床决策参考，"
            "不作为唯一诊断依据，不用于糖尿病诊断，不提供治疗方案。"
        ),
        "model_version": (
            f"模型版本：{structured.get('model_version', '')}；"
            f"知识库版本：{structured.get('kb_version', '')}"
        ),
        "signature": "（待签名。未经医师签发的报告不可推送患者）",
    }
    return {k: sections.get(k, "") for k in REPORT_SECTIONS}


def build_patient_text(
    *,
    grade_label: str,
    dme_label: str,
    advice: str,
    patient_knowledge: list[str] | None = None,
) -> str:
    """患者版说明（≤300 字，初中阅读水平，不含专业术语堆砌）。"""
    parts = [
        f"本次眼底检查结果显示为「{grade_label}」。",
        "眼底照相可以让医生在没有散瞳的情况下看到眼底的情况，从而发现早期病变。",
    ]
    if "center" in (dme_label or "") or "non_center" in (dme_label or ""):
        parts.append("黄斑区可能存在水肿迹象，医生会安排进一步检查以确认。")
    if advice:
        parts.append(advice)
    if patient_knowledge:
        parts.append(" ".join(patient_knowledge))
    parts.append("请以医师签署的报告为准，本内容仅供理解参考。")
    text = "".join(parts)
    return truncate(text, 300)


def generate_report_text(
    *,
    structured: dict[str, Any],
    citations: list[Citation],
    llm_client: Any | None = None,
    use_llm: bool = True,
) -> GeneratorOutput:
    """受控生成主入口，含完整降级链。

    降级链：LLM → 模板引擎 → 静态说明
    """
    warnings: list[str] = []
    snippets = [c.snippet for c in citations if c.snippet]
    whitelist = build_number_whitelist(structured, snippets)

    if use_llm and llm_client is not None:
        try:
            raw = llm_client.generate(
                structured=structured,
                citations=citations,
                temperature=settings.llm_temperature,
                seed=settings.llm_seed,
            )
            text, w1 = enforce_vocabulary(raw)
            text, w2 = enforce_number_whitelist(text, whitelist)
            warnings.extend(w1 + w2)
            ok, issues = post_check_support(text, citations)
            if not ok:
                logger.info("llm_output_rejected_fallback_to_template", issues=issues[:3])
                warnings.extend(issues)
            else:
                return GeneratorOutput(
                    text=text,
                    citations=citations,
                    generator="llm",
                    degraded=False,
                    confidence=0.9,
                    warnings=warnings,
                    trace={
                        "llm_model": settings.llm_model,
                        "temperature": 0.0,
                        "seed": settings.llm_seed,
                    },
                )
        except Exception as exc:
            logger.warning("llm_generation_failed_fallback", error=str(exc))
            warnings.append(f"LLM 生成失败，已降级为模板输出：{exc}")

    # 模板引擎
    sections = render_template_sections(structured=structured, citations=citations)
    text = "\n\n".join(f"【{k}】\n{sections[k]}" for k in REPORT_SECTIONS if sections.get(k))
    text, w = enforce_vocabulary(text)
    warnings.extend(w)
    degraded = bool(warnings)
    return GeneratorOutput(
        text=text,
        citations=citations,
        generator="template",
        degraded=degraded,
        confidence=0.75 if citations else 0.4,
        warnings=warnings,
        trace={"fallback": "template", "citations": len(citations)},
    )


def generate_qa_text(
    *,
    question: str,
    context_snippets: list[str],
    citations: list[Citation],
    audience: str,
    llm_client: Any | None = None,
) -> GeneratorOutput:
    """问答生成（医生侧/患者侧），同样受控且可降级。"""
    if not context_snippets:
        return GeneratorOutput(
            text="知识库中未检索到可支撑该问题的条目。建议咨询专科医师以获得准确判断。",
            citations=[],
            generator="static",
            degraded=True,
            confidence=0.1,
            warnings=["检索置信度不足，已拒答"],
        )

    warnings: list[str] = []
    if llm_client is not None:
        try:
            raw = llm_client.answer(
                question=question,
                context=context_snippets,
                citations=citations,
                audience=audience,
                temperature=settings.llm_temperature,
                seed=settings.llm_seed,
            )
            text, w1 = enforce_vocabulary(raw)
            warnings.extend(w1)
            # 每句必须绑定引用
            sentences = [s for s in re.split(r"(?<=[。！？\n])", text) if s.strip()]
            unsourced = [
                s
                for s in sentences
                if len(s.strip()) > 6
                and not any(
                    (c.clause_no and c.clause_no in s)
                    or (c.entry_id and c.entry_id in s)
                    or any(ch in s for ch in set(c.snippet[:12]) if len(ch) > 1)
                    for c in citations
                )
            ]
            if unsourced:
                warnings.append(f"存在 {len(unsourced)} 个无引用句，已降级为抽取式回答")
            else:
                return GeneratorOutput(
                    text=text,
                    citations=citations,
                    generator="llm",
                    degraded=False,
                    confidence=0.85,
                    warnings=warnings,
                    trace={"llm_model": settings.llm_model},
                )
        except Exception as exc:
            logger.warning("qa_llm_failed_fallback", error=str(exc))
            warnings.append(f"LLM 问答失败，已降级：{exc}")

    # 抽取式降级：直接引用原文片段
    lines = []
    for _i, (snip, c) in enumerate(zip(context_snippets, citations, strict=False), start=1):
        lines.append(f"{snip}（依据：{c.title}，{c.source_doc}）")
    text = "\n".join(lines)
    text, w = enforce_vocabulary(text)
    warnings.extend(w)
    return GeneratorOutput(
        text=text,
        citations=citations,
        generator="template",
        degraded=True,
        confidence=0.6,
        warnings=warnings,
        trace={"fallback": "extractive"},
    )
