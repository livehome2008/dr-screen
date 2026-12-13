"""RAG 服务：报告依据检索 / 医生问答 / 患者问答（PRD §8）。

双通道入口（PRD §8.5 细节 1）：
  - 报告依据检索：结构化触发 → 规则模板查询（确定性高、可复现）
  - 问答：自然语言 → Query 改写 → 混合检索 → 重排 → 压缩 → 受控生成
"""

from __future__ import annotations

from typing import Any

from app.core.config import settings
from app.core.logging import get_logger
from app.models.entities import DMELevel, DRGrade
from app.rag.generator import (
    Citation,
    GeneratorOutput,
    build_patient_text,
    generate_qa_text,
    generate_report_text,
)
from app.rag.safety import SafetyDecision, classify_intent
from app.rag.store import knowledge_index

logger = get_logger(__name__)

#: 分级 → 知识库 tag 映射（K1/K6）
GRADE_TAGS: dict[int, list[str]] = {
    int(DRGrade.NO_DR): ["grade_0", "followup_12m"],
    int(DRGrade.MILD_NPDR): ["grade_1", "followup_6_12m"],
    int(DRGrade.MODERATE_NPDR): ["grade_2", "followup_3_6m", "referral"],
    int(DRGrade.SEVERE_NPDR): ["grade_3", "followup_1_3m", "referral"],
    int(DRGrade.PDR): ["grade_4", "referral_immediate"],
}

#: 分级 → 中文标签（报告用）
GRADE_TEXT = {
    0: "无糖尿病视网膜病变（无 DR）",
    1: "轻度非增殖期糖尿病视网膜病变（轻度 NPDR）",
    2: "中度非增殖期糖尿病视网膜病变（中度 NPDR）",
    3: "重度非增殖期糖尿病视网膜病变（重度 NPDR）",
    4: "增殖期糖尿病视网膜病变（PDR）",
}

DME_TEXT = {
    DMELevel.NONE.value: "未见糖尿病黄斑水肿提示",
    DMELevel.NON_CENTER.value: "疑似糖尿病黄斑水肿（非中心受累提示）",
    DMELevel.CENTER.value: "疑似糖尿病黄斑水肿（中心受累提示）",
}


class LLMClient:
    """本地 LLM 客户端（vLLM / OpenAI 兼容接口）。

    若 LLM 服务不可用，调用方自动降级到模板引擎（PRD §8.5 细节 6）。

    ## 为什么 `trust_env=False`

    `httpx` 默认 `trust_env=True` —— 它会**继承系统代理**
    （macOS 的系统代理设置会通过 `urllib.getproxies()` 变成
    `HTTP_PROXY` 环境变量，Linux 上则看 `http_proxy` 等）。

    这对访问**本机** LLM 服务是个实打实的坑：

        代理开着时：  127.0.0.1:8001 不可达 -> 请求被送到代理
                     -> 代理尝试连它自己那边 -> 超时 -> 2~3 秒才失败
        代理关着时：  127.0.0.1:8001 不可达 -> 立即 ConnectionRefused
                     -> 0.01 秒就失败

    差 200 多倍。而 LLM 不可用是**常态**（本地没起 vLLM 时），
    于是每次调用报告/问答都要白等好几秒 —— 在 CI 上则表现为
    「明明 LLM 没配，却在 RAG 用例上耗掉几十秒」。

    本地 LLM 在 `127.0.0.1`/`localhost` 时**绕过代理**是对的：
    代理本来就帮不上本机流量的忙。
    """

    def __init__(self) -> None:
        self.base_url = settings.llm_base_url
        self.model = settings.llm_model

    def _client(self, timeout: float):
        """构造一个**不走代理**的 httpx 客户端。"""
        import httpx

        return httpx.Client(trust_env=False, timeout=timeout)

    def available(self) -> bool:
        try:
            with self._client(timeout=2.0) as client:
                r = client.get(f"{self.base_url}/models")
            return r.status_code < 500
        except Exception:
            return False

    def _chat(self, messages: list[dict[str, str]], max_tokens: int = 800) -> str:
        from app.core import langfuse_tracing as lf

        params = {
            "temperature": settings.llm_temperature,
            "seed": settings.llm_seed,
            "max_tokens": max_tokens,
        }
        try:
            with self._client(timeout=60.0) as client:
                resp = client.post(
                    f"{self.base_url}/chat/completions",
                    json={
                        "model": self.model,
                        "messages": messages,
                        **params,
                    },
                )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
        except Exception as exc:
            lf.record_generation(
                name="llm.chat",
                model=self.model,
                messages=messages,
                output=None,
                metadata={"base_url": self.base_url},
                model_parameters=params,
                level="ERROR",
                status_message=str(exc),
            )
            raise

        lf.record_generation(
            name="llm.chat",
            model=self.model,
            messages=messages,
            output=content,
            metadata={"base_url": self.base_url},
            model_parameters=params,
        )
        return content

    def generate(
        self,
        *,
        structured: dict[str, Any],
        citations: list[Citation],
        temperature: float,
        seed: int,
    ) -> str:
        """报告正文生成。模板槽位已给定，模型只做文字组织。"""
        ctx = "\n\n".join(f"[{i}] {c.title}\n{c.snippet}" for i, c in enumerate(citations, start=1))
        sys_prompt = (
            "你是医学报告文字组织助手。严格基于【依据原文】组织语言，不得增加原文没有的结论、"
            "数字或治疗建议。每句话必须以 [序号] 标注所依据的条目编号。不得使用「确诊」「必须手术」"
            "「治愈」等断言性词汇。所有数字必须与原文完全一致。"
        )
        user_prompt = (
            f"【结构化输入】\n{structured}\n\n【依据原文】\n{ctx}\n\n"
            "请输出结构化报告正文（医生版），保留模板段落顺序。"
        )
        return self._chat(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=1200,
        )

    def answer(
        self,
        *,
        question: str,
        context: list[str],
        citations: list[Citation],
        audience: str,
        temperature: float,
        seed: int,
    ) -> str:
        sys_prompt = (
            "你是糖尿病视网膜病变领域的知识助手。只能依据【检索到的原文】回答，"
            "逐句标注引用编号 [n]。若原文不足以回答，直接说明无法回答并建议咨询医师。"
            "不得给出药物剂量，不得下达诊断。"
        )
        if audience == "patient":
            sys_prompt += " 面向患者，回答需通俗、避免术语、控制在 300 字以内。"
        ctx = "\n\n".join(
            f"[{i}] {c.title}\n{s}"
            for i, (c, s) in enumerate(zip(citations, context, strict=False), start=1)
        )
        return self._chat(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": f"【原文】\n{ctx}\n\n【问题】\n{question}"},
            ],
            max_tokens=900,
        )


class RAGService:
    """RAG 服务门面。"""

    def __init__(self) -> None:
        self.llm = LLMClient()

    # ---------- 报告依据检索（规则模板通道） ----------
    def retrieve_report_evidence(
        self,
        *,
        dr_grade: int,
        dme_level: str,
        population: str | None = None,
        has_nv: bool = False,
        has_irma: bool = False,
    ) -> tuple[list[Citation], list[str]]:
        """按结构化 finding 检索对应指南条目（FR-6-03）。"""
        citations: list[Citation] = []
        seen: set[str] = set()

        def _add(entry) -> None:
            if entry.id in seen:
                return
            seen.add(entry.id)
            snippet = knowledge_index.compress(entry, f"分级 {dr_grade} 随访 转诊")
            citations.append(
                Citation(
                    entry_id=entry.id,
                    title=entry.display_title,
                    clause_no=entry.clause_no,
                    source_doc=entry.source_doc,
                    version=entry.version,
                    effective_date=entry.effective_date,
                    publisher=entry.publisher,
                    domain=entry.domain,
                    score=1.0,
                    snippet=snippet,
                )
            )

        # K1 分级标准
        for entry in knowledge_index.query_by_rule(domain="K1", tag=f"grade_{dr_grade}"):
            _add(entry)
        # K6 随访路径
        for tag in GRADE_TAGS.get(dr_grade, []):
            for entry in knowledge_index.query_by_rule(domain="K6", tag=tag):
                _add(entry)
            for entry in knowledge_index.query_by_rule(domain="K2", tag=tag):
                _add(entry)
        # DME 相关
        if dme_level != DMELevel.NONE.value:
            for entry in knowledge_index.query_by_rule(domain="K6", tag="dme"):
                _add(entry)
            for entry in knowledge_index.query_by_rule(domain="K2", tag="dme"):
                _add(entry)
        # 特殊病灶
        if has_nv:
            for entry in knowledge_index.query_by_rule(domain="K2", tag="nv"):
                _add(entry)
        if has_irma:
            for entry in knowledge_index.query_by_rule(domain="K1", tag="irma"):
                _add(entry)
        # 特殊人群
        if population:
            for entry in knowledge_index.query_by_rule(domain="K6", tag=f"population_{population}"):
                _add(entry)

        # K9 病例卡不作为报告依据（PRD §8.2 关键约束）
        citations = [c for c in citations if c.domain != "K9"]
        return citations, [c.entry_id for c in citations]

    # ---------- 报告生成 ----------
    def build_report(
        self,
        *,
        dr_grade: int,
        grade_label: str,
        confidence: float,
        dme_level: str,
        quality_label: str,
        lesion_text: str,
        evidence_text: str,
        model_version: str,
        kb_version: str,
        population: str | None = None,
        has_nv: bool = False,
        has_irma: bool = False,
        doctor_opinion: str | None = None,
        use_llm: bool = True,
    ) -> dict[str, Any]:
        from app.core import langfuse_tracing as lf

        with lf.trace(
            name="rag.build_report",
            metadata={
                "dr_grade": dr_grade,
                "dme_level": dme_level,
                "population": population,
                "use_llm": use_llm,
                "kb_version": kb_version,
                "model_version": model_version,
            },
            tags=["rag", "report"],
            input={"dr_grade": dr_grade, "dme_level": dme_level},
        ) as tr:
            retrieve_span = tr.span(
                name="retrieve_report_evidence",
                input={"dr_grade": dr_grade, "dme_level": dme_level},
            )
            citations, entry_ids = self.retrieve_report_evidence(
                dr_grade=dr_grade,
                dme_level=dme_level,
                population=population,
                has_nv=has_nv,
                has_irma=has_irma,
            )
            retrieve_span.end(output={"entry_ids": entry_ids, "n": len(citations)})

            summary = (
                f"AI 辅助分级结果为{GRADE_TEXT.get(dr_grade, grade_label)}，置信度 {confidence:.2f}。"
            )
            structured = {
                "dr_grade": dr_grade,
                "grade_label": GRADE_TEXT.get(dr_grade, grade_label),
                "dme_label": DME_TEXT.get(dme_level, dme_level),
                "quality_label": quality_label,
                "lesion_text": lesion_text,
                "evidence_text": evidence_text,
                "doctor_opinion": doctor_opinion or "（待医师填写）",
                "model_version": model_version,
                "kb_version": kb_version,
                "summary_line": summary,
                "advice": self._advice_text(dr_grade, dme_level, citations),
            }
            out: GeneratorOutput = generate_report_text(
                structured=structured,
                citations=citations,
                llm_client=self.llm if use_llm else None,
                use_llm=use_llm,
            )
            # 患者版（来自已审核患教知识 K7）
            patient_edu = [c.snippet for c in citations if c.domain == "K7" and c.snippet]
            patient_text = build_patient_text(
                grade_label=GRADE_TEXT.get(dr_grade, grade_label),
                dme_label=DME_TEXT.get(dme_level, dme_level),
                advice=structured["advice"],
                patient_knowledge=patient_edu[:1],
            )
            sections = out.text
            result = {
                "summary_line": summary,
                "sections": {
                    "raw": sections,
                    "advice": structured["advice"],
                    "patient": patient_text,
                    "structured": structured,
                },
                "citations": [c.to_dict() for c in citations],
                "generator": out.generator,
                "degraded": out.degraded,
                "confidence": out.confidence,
                "warnings": out.warnings,
                "advice_text": structured["advice"],
                "patient_text": patient_text,
                "trace_id": tr.id,
            }
            tr.update(
                output={
                    "generator": out.generator,
                    "degraded": out.degraded,
                    "n_citations": len(citations),
                }
            )
            return result

    def _advice_text(self, dr_grade: int, dme_level: str, citations: list[Citation]) -> str:
        """随访建议文本，数值来自引用条目（FR-8-01 间隔不硬编码）。"""
        follow = [c for c in citations if c.domain == "K6" and c.snippet]
        if follow:
            return follow[0].snippet
        # 兜底静态说明（知识库缺失时的最后降级）
        return (
            "请依据分级结果与临床情况，遵临床医师安排进行复查或转诊。"
            "如出现视力突然下降、视野遮挡等紧急症状，请立即就诊。"
        )

    # ---------- 问答 ----------
    def ask(
        self,
        *,
        question: str,
        audience: str = "doctor",
        population: str | None = None,
        order_id: str | None = None,
        use_llm: bool = True,
        include_contexts: bool = False,
    ) -> dict[str, Any]:
        """自然语言问答。

        `include_contexts=True` 时额外返回压缩后的 `contexts` 列表，
        供 RAGAS 等评测使用（HTTP `/ask` 默认不带，避免泄漏长文本）。

        若启用 Langfuse，返回体的 `trace_id` 为上报的 trace id。
        """
        from app.core import langfuse_tracing as lf

        with lf.trace(
            name="rag.ask",
            session_id=order_id,
            metadata={
                "audience": audience,
                "population": population,
                "use_llm": use_llm,
                "order_id": order_id,
            },
            tags=["rag", "ask", audience],
            input={"question": question},
        ) as tr:
            result = self._ask_inner(
                question=question,
                audience=audience,
                population=population,
                use_llm=use_llm,
                include_contexts=include_contexts,
                trace_id=tr.id,
                lf_trace=tr,
            )
            tr.update(
                output={
                    "refused": result.get("refused"),
                    "generator": result.get("generator"),
                    "confidence": result.get("confidence"),
                    "n_citations": len(result.get("citations") or []),
                }
            )
            return result

    def _ask_inner(
        self,
        *,
        question: str,
        audience: str,
        population: str | None,
        use_llm: bool,
        include_contexts: bool,
        trace_id: str | None,
        lf_trace: Any,
    ) -> dict[str, Any]:
        decision: SafetyDecision = classify_intent(question, audience)

        def _pack(payload: dict[str, Any], contexts: list[str] | None = None) -> dict[str, Any]:
            if include_contexts:
                payload = {**payload, "contexts": list(contexts or [])}
            return payload

        if decision.refused:
            return _pack(
                {
                    "answer": decision.guidance or "该问题超出本系统可回答范围，请咨询眼科医师。",
                    "citations": [],
                    "confidence": 0.0,
                    "refused": True,
                    "refusal_reason": decision.reason,
                    "generator": "safety",
                    "degraded": False,
                    "trace_id": trace_id,
                }
            )

        access = "patient" if audience == "patient" else "doctor"
        # 患者侧仅检索患教域 K7，避免混入医生域内容
        domains = ["K7"] if audience == "patient" else None
        retrieve_span = lf_trace.span(
            name="retrieve",
            input={"question": question, "domains": domains, "access": access},
        )
        hits = knowledge_index.search(
            question,
            domains=domains,
            access_level=access,
            population=population,
            top_k=settings.rerank_top_k,
        )
        retrieve_span.end(
            output={
                "n_hits": len(hits),
                "entry_ids": [e.id for e, _ in hits],
            }
        )
        if not hits:
            return _pack(
                {
                    "answer": "知识库中未检索到可支撑该问题的条目，建议咨询专科医师以获得准确判断。",
                    "citations": [],
                    "confidence": 0.0,
                    "refused": True,
                    "refusal_reason": "检索置信度不足",
                    "generator": "static",
                    "degraded": True,
                    "trace_id": trace_id,
                }
            )

        # 患者侧若未命中 K7，不得回退到医生域（命名空间隔离硬约束）
        if audience == "patient" and not any(e.domain == "K7" for e, _ in hits):
            return _pack(
                {
                    "answer": "该问题超出患教内容范围，建议咨询眼科医师以获得准确判断。",
                    "citations": [],
                    "confidence": 0.0,
                    "refused": True,
                    "refusal_reason": "患教域未命中",
                    "generator": "static",
                    "degraded": True,
                    "trace_id": trace_id,
                }
            )

        snippets = [knowledge_index.compress(e, question) for e, _ in hits]
        citations = [
            Citation(
                entry_id=e.id,
                title=e.display_title,
                clause_no=e.clause_no,
                source_doc=e.source_doc,
                version=e.version,
                effective_date=e.effective_date,
                publisher=e.publisher,
                domain=e.domain,
                score=score,
                snippet=snip,
            )
            for (e, score), snip in zip(hits, snippets, strict=False)
        ]

        top_score = citations[0].score
        if top_score < settings.rag_min_relevance:
            return _pack(
                {
                    "answer": "相关知识条目相关度不足，为避免误导不予作答，建议咨询专科医师。",
                    "citations": [c.to_dict() for c in citations],
                    "confidence": top_score,
                    "refused": True,
                    "refusal_reason": "检索置信度不足",
                    "generator": "static",
                    "degraded": True,
                    "trace_id": trace_id,
                },
                snippets,
            )
        out = generate_qa_text(
            question=question,
            context_snippets=snippets,
            citations=citations,
            audience=audience,
            llm_client=self.llm if use_llm else None,
        )
        answer = out.text
        if audience == "patient":
            from app.rag.generator import truncate

            answer = truncate(answer, 300)
        return _pack(
            {
                "answer": answer,
                "citations": [c.to_dict() for c in citations],
                "confidence": min(0.95, top_score),
                "refused": False,
                "refusal_reason": decision.reason,
                "generator": out.generator,
                "degraded": out.degraded,
                "trace_id": trace_id,
            },
            snippets,
        )


rag_service = RAGService()
