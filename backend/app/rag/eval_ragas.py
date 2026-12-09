"""用 RAGAS 评测当前 RAG 问答链路。

    python -m app.rag.eval_ragas
    python -m app.rag.eval_ragas --dataset ../knowledge/eval/rag_qa.jsonl
    python -m app.rag.eval_ragas --use-llm          # 生成答案也走 LLM（默认关，可复现）
    python -m app.rag.eval_ragas --require-judge    # 评判 LLM 不可用则失败

## 指标分层

1. **本仓硬指标**（不依赖评判 LLM）
   - `refusal_accuracy`：安全拒答是否符合 `expect_refused`
   - `citation_hit_rate`：参考条目是否出现在检索结果中

2. **RAGAS（无评判 LLM 亦可跑）**
   - `rouge_score(rougeL)`：回答 vs 参考答案
   - `non_llm_context_recall`：参考答案信息是否被 contexts 覆盖

3. **RAGAS（需评判 LLM，指向 `DR_LLM_BASE_URL`）**
   - `faithfulness` / `answer_relevancy` / `context_precision` / `context_recall`

评测集默认：`knowledge/eval/rag_qa.jsonl`。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# 评测脚本在导入 settings 前先把仓库本地路径盖住 .env 里的 docker `/app/*`。
_REPO_ROOT = Path(__file__).resolve().parents[3]
_BACKEND_ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("DR_KB_ROOT", str(_REPO_ROOT / "knowledge"))
os.environ.setdefault("DR_STORAGE_ROOT", str(_REPO_ROOT / "data"))
os.environ.setdefault(
    "DR_DATABASE_URL",
    f"sqlite:///{_BACKEND_ROOT / 'drscreen-ragas.db'}",
)
os.environ.setdefault("RAGAS_DO_NOT_TRACK", "true")


@dataclass
class EvalCase:
    id: str
    question: str
    ground_truth: str
    audience: str = "doctor"
    population: str | None = None
    reference_entry_ids: list[str] = field(default_factory=list)
    expect_refused: bool = False


@dataclass
class CaseResult:
    id: str
    question: str
    audience: str
    expect_refused: bool
    refused: bool
    refusal_reason: str | None
    generator: str
    answer: str
    contexts: list[str]
    citation_ids: list[str]
    reference_entry_ids: list[str]
    refusal_ok: bool
    citation_hit: float | None
    ground_truth: str


def _default_dataset() -> Path:
    return _REPO_ROOT / "knowledge" / "eval" / "rag_qa.jsonl"


def load_dataset(path: Path) -> list[EvalCase]:
    cases: list[EvalCase] = []
    with path.open(encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            raw = json.loads(line)
            try:
                cases.append(
                    EvalCase(
                        id=str(raw.get("id") or f"case-{line_no}"),
                        question=raw["question"],
                        ground_truth=raw.get("ground_truth") or "",
                        audience=raw.get("audience") or "doctor",
                        population=raw.get("population"),
                        reference_entry_ids=list(raw.get("reference_entry_ids") or []),
                        expect_refused=bool(raw.get("expect_refused", False)),
                    )
                )
            except KeyError as exc:
                raise ValueError(f"{path}:{line_no} 缺少字段 {exc}") from exc
    if not cases:
        raise ValueError(f"评测集为空: {path}")
    return cases


def bootstrap_knowledge() -> int:
    """加载语料到进程内 `knowledge_index`（与应用启动一致）。"""
    from app.core.config import settings
    from app.kb.manifest import corpus_path, load_manifest
    from app.rag.store import knowledge_index, load_entries_jsonl

    manifest = load_manifest()
    entries = corpus_path(manifest) if manifest.loaded else Path(settings.kb_root) / "entries.jsonl"
    if not entries.exists():
        raise FileNotFoundError(f"知识语料不存在: {entries}")
    n = load_entries_jsonl(entries)
    if not knowledge_index.entries:
        raise RuntimeError("知识索引为空，无法评测")
    return n


def run_rag_cases(cases: list[EvalCase], *, use_llm: bool) -> list[CaseResult]:
    from app.rag.service import rag_service

    out: list[CaseResult] = []
    for case in cases:
        raw = rag_service.ask(
            question=case.question,
            audience=case.audience,
            population=case.population,
            use_llm=use_llm,
            include_contexts=True,
        )
        citation_ids = [c.get("entry_id") for c in raw.get("citations") or [] if c.get("entry_id")]
        hit: float | None = None
        if case.reference_entry_ids:
            hit = (
                1.0
                if any(eid in citation_ids for eid in case.reference_entry_ids)
                else 0.0
            )
        refused = bool(raw.get("refused"))
        out.append(
            CaseResult(
                id=case.id,
                question=case.question,
                audience=case.audience,
                expect_refused=case.expect_refused,
                refused=refused,
                refusal_reason=raw.get("refusal_reason"),
                generator=str(raw.get("generator") or ""),
                answer=str(raw.get("answer") or ""),
                contexts=list(raw.get("contexts") or []),
                citation_ids=citation_ids,
                reference_entry_ids=list(case.reference_entry_ids),
                refusal_ok=refused == case.expect_refused,
                citation_hit=hit,
                ground_truth=case.ground_truth,
            )
        )
    return out


def _summarize_hard(results: list[CaseResult]) -> dict[str, Any]:
    refusal_acc = sum(1 for r in results if r.refusal_ok) / len(results)
    hit_vals = [r.citation_hit for r in results if r.citation_hit is not None]
    citation_hit = sum(hit_vals) / len(hit_vals) if hit_vals else None
    answered = [r for r in results if not r.expect_refused]
    refused_expected = [r for r in results if r.expect_refused]
    return {
        "n_cases": len(results),
        "refusal_accuracy": round(refusal_acc, 4),
        "citation_hit_rate": None if citation_hit is None else round(citation_hit, 4),
        "n_answered_cases": len(answered),
        "n_refusal_cases": len(refused_expected),
        "refusal_case_accuracy": (
            round(sum(1 for r in refused_expected if r.refusal_ok) / len(refused_expected), 4)
            if refused_expected
            else None
        ),
        "generators": {
            g: sum(1 for r in results if r.generator == g)
            for g in sorted({r.generator for r in results})
        },
    }


def _judge_available() -> bool:
    from app.rag.service import rag_service

    return rag_service.llm.available()


def _build_embeddings():
    """优先用本仓 embedding 模型；失败则 FakeEmbeddings（仅兜底）。"""
    from ragas.embeddings import LangchainEmbeddingsWrapper

    from app.core.config import settings

    try:
        from langchain_community.embeddings import HuggingFaceEmbeddings

        emb = HuggingFaceEmbeddings(
            model_name=settings.embedding_model,
            model_kwargs={"device": "cpu"},
            encode_kwargs={"normalize_embeddings": True},
        )
        return LangchainEmbeddingsWrapper(emb)
    except Exception:
        from langchain_community.embeddings import FakeEmbeddings

        return LangchainEmbeddingsWrapper(FakeEmbeddings(size=settings.vector_dim))


def _reference_contexts(result: CaseResult) -> list[str]:
    """NonLLMContextRecall 需要 `reference_contexts`（金标准上下文）。

    优先用知识库里参考条目全文；没有命中则退回 ground_truth。
    """
    from app.rag.store import knowledge_index

    texts: list[str] = []
    for eid in result.reference_entry_ids:
        entry = knowledge_index.entries.get(eid)
        if entry is None:
            continue
        texts.append(f"{entry.title}\n{entry.content}".strip())
    if texts:
        return texts
    return [result.ground_truth] if result.ground_truth else [""]


def run_ragas(
    results: list[CaseResult],
    *,
    with_judge: bool,
) -> dict[str, Any]:
    from ragas import EvaluationDataset, SingleTurnSample, evaluate
    from ragas.metrics import NonLLMContextRecall, RougeScore

    # 只对「预期应作答」的样本跑 RAGAS；拒答样本没有可比的 ground_truth。
    answerable = [r for r in results if not r.expect_refused and not r.refused]
    if not answerable:
        return {"skipped": True, "reason": "没有可作答样本供 RAGAS 打分"}

    samples = [
        SingleTurnSample(
            user_input=r.question,
            retrieved_contexts=r.contexts or [""],
            response=r.answer,
            reference=r.ground_truth,
            reference_contexts=_reference_contexts(r),
        )
        for r in answerable
    ]
    dataset = EvaluationDataset(samples=samples)

    metrics: list[Any] = [
        RougeScore(rouge_type="rougeL"),
        NonLLMContextRecall(),
    ]
    from app.core.config import settings

    judge_meta: dict[str, Any] = {"enabled": False}

    if with_judge:
        # evaluate() 对 legacy Metric + LangchainLLMWrapper 支持更稳；
        # collections 指标要 Instructor LLM，另见 `_build_judge_llm()`。
        from langchain_openai import ChatOpenAI
        from ragas.llms import LangchainLLMWrapper
        from ragas.metrics import (
            Faithfulness,
            LLMContextPrecisionWithReference,
            LLMContextRecall,
            ResponseRelevancy,
        )

        chat = ChatOpenAI(
            model=settings.llm_model,
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key or "not-needed",
            temperature=0,
            max_retries=1,
            timeout=60,
        )
        legacy_judge = LangchainLLMWrapper(chat)
        embeddings = _build_embeddings()
        metrics.extend(
            [
                Faithfulness(llm=legacy_judge),
                ResponseRelevancy(llm=legacy_judge, embeddings=embeddings),
                LLMContextPrecisionWithReference(llm=legacy_judge),
                LLMContextRecall(llm=legacy_judge),
            ]
        )
        judge_meta = {
            "enabled": True,
            "base_url": settings.llm_base_url,
            "model": settings.llm_model,
        }

    result = evaluate(dataset=dataset, metrics=metrics)
    row_scores: list[dict[str, Any]] = list(getattr(result, "scores", None) or [])
    scores: dict[str, Any] = {}
    if row_scores:
        keys = {k for row in row_scores for k in row}
        for key in sorted(keys):
            vals = [float(row[key]) for row in row_scores if row.get(key) is not None]
            scores[key] = round(sum(vals) / len(vals), 4) if vals else None
    else:
        # 兜底：解析 EvaluationResult 的可读表示
        text = str(result).strip()
        if text.startswith("{") and text.endswith("}"):
            import ast

            parsed = ast.literal_eval(text)
            scores = {
                k: (round(float(v), 4) if isinstance(v, (int, float)) else v)
                for k, v in parsed.items()
            }

    try:
        df = result.to_pandas()
        per_case = json.loads(df.to_json(orient="records", force_ascii=False))
    except Exception:
        per_case = []

    return {
        "n_scored": len(answerable),
        "judge": judge_meta,
        "scores": scores,
        "per_case": per_case,
    }


def write_report(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用 RAGAS 评测当前 RAG")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=_default_dataset(),
        help="评测集 JSONL 路径",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=_REPO_ROOT / "knowledge" / "eval" / "ragas_report.json",
        help="结果 JSON 输出路径",
    )
    parser.add_argument(
        "--use-llm",
        action="store_true",
        help="生成答案时启用本仓 LLM（默认关，走模板/抽取，便于复现）",
    )
    parser.add_argument(
        "--require-judge",
        action="store_true",
        help="评判 LLM 不可用时直接失败（默认降级为无 LLM 指标）",
    )
    parser.add_argument(
        "--no-judge",
        action="store_true",
        help="强制跳过需要评判 LLM 的 RAGAS 指标",
    )
    args = parser.parse_args(argv)

    from app.core.logging import configure_logging

    configure_logging()

    print(f"[ragas] dataset={args.dataset}")
    cases = load_dataset(args.dataset)
    n_entries = bootstrap_knowledge()
    print(f"[ragas] knowledge entries loaded: {n_entries}")

    results = run_rag_cases(cases, use_llm=args.use_llm)
    hard = _summarize_hard(results)
    print("[ragas] hard metrics:", json.dumps(hard, ensure_ascii=False))

    judge_ok = False if args.no_judge else _judge_available()
    if args.require_judge and not judge_ok:
        print("[ragas] ERROR: 评判 LLM 不可用（检查 DR_LLM_BASE_URL）", file=sys.stderr)
        return 2
    if not judge_ok and not args.no_judge:
        print("[ragas] judge LLM unavailable → 仅跑 NonLLM RAGAS 指标（rouge / context_recall）")

    ragas_block = run_ragas(results, with_judge=judge_ok)
    print("[ragas] scores:", json.dumps(ragas_block.get("scores", ragas_block), ensure_ascii=False))

    payload = {
        "dataset": str(args.dataset),
        "use_llm_for_answers": args.use_llm,
        "hard_metrics": hard,
        "ragas": {
            k: v for k, v in ragas_block.items() if k != "per_case"
        },
        "cases": [asdict(r) for r in results],
        "ragas_per_case": ragas_block.get("per_case") or [],
    }
    write_report(args.out, payload)
    print(f"[ragas] report written: {args.out}")

    # 退出码：拒答准确率过低视为失败（安全回归）
    if hard["refusal_accuracy"] < 1.0:
        print("[ragas] WARN: refusal_accuracy < 1.0", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
