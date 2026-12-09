"""RAGAS 评测入口的轻量单测（不依赖真实评判 LLM）。"""

from __future__ import annotations

from pathlib import Path

from app.rag.eval_ragas import load_dataset, _summarize_hard, CaseResult


def test_load_default_dataset():
    path = Path(__file__).resolve().parents[2] / "knowledge" / "eval" / "rag_qa.jsonl"
    cases = load_dataset(path)
    assert len(cases) >= 10
    assert any(c.expect_refused for c in cases)
    assert any(c.audience == "patient" for c in cases)


def test_hard_metrics_refusal_accuracy():
    rows = [
        CaseResult(
            id="a",
            question="q",
            audience="patient",
            expect_refused=True,
            refused=True,
            refusal_reason="x",
            generator="safety",
            answer="",
            contexts=[],
            citation_ids=[],
            reference_entry_ids=[],
            refusal_ok=True,
            citation_hit=None,
            ground_truth="",
        ),
        CaseResult(
            id="b",
            question="q2",
            audience="doctor",
            expect_refused=False,
            refused=False,
            refusal_reason=None,
            generator="template",
            answer="ans",
            contexts=["c"],
            citation_ids=["K6-FU-2"],
            reference_entry_ids=["K6-FU-2"],
            refusal_ok=True,
            citation_hit=1.0,
            ground_truth="gt",
        ),
    ]
    hard = _summarize_hard(rows)
    assert hard["refusal_accuracy"] == 1.0
    assert hard["citation_hit_rate"] == 1.0
