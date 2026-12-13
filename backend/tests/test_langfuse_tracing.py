"""Langfuse 追踪：未配置时 no-op；启用时挂到 ask / LLM 调用。"""

from __future__ import annotations

from typing import Any

import pytest


@pytest.fixture(autouse=True)
def _reset_langfuse():
    from app.core import langfuse_tracing as lf

    lf.reset_for_tests()
    yield
    lf.reset_for_tests()


class TestLangfuseDisabledByDefault:
    def test_enabled_false_without_keys(self, monkeypatch):
        from app.core import langfuse_tracing as lf
        from app.core.config import settings

        monkeypatch.setattr(settings, "langfuse_enabled", False)
        monkeypatch.setattr(settings, "langfuse_public_key", None)
        monkeypatch.setattr(settings, "langfuse_secret_key", None)
        assert lf.enabled() is False
        assert lf.get_client() is None

    def test_enabled_flag_alone_not_enough(self, monkeypatch):
        from app.core import langfuse_tracing as lf
        from app.core.config import settings

        monkeypatch.setattr(settings, "langfuse_enabled", True)
        monkeypatch.setattr(settings, "langfuse_public_key", None)
        monkeypatch.setattr(settings, "langfuse_secret_key", "sk")
        assert lf.enabled() is False

    def test_trace_noop_when_disabled(self, monkeypatch):
        from app.core import langfuse_tracing as lf
        from app.core.config import settings

        monkeypatch.setattr(settings, "langfuse_enabled", False)
        with lf.trace(name="t", input={"q": 1}) as tr:
            assert tr.id is None
            span = tr.span(name="s")
            span.end(output={"ok": True})
            lf.record_generation(
                name="g",
                model="m",
                messages=[{"role": "user", "content": "hi"}],
                output="bye",
            )
        assert lf.status()["active"] is False


class _FakeGeneration:
    def __init__(self) -> None:
        self.ended: dict[str, Any] | None = None

    def end(self, **kwargs: Any) -> None:
        self.ended = kwargs


class _FakeTrace:
    def __init__(self, tid: str = "tr-1") -> None:
        self.id = tid
        self.spans: list[dict[str, Any]] = []
        self.generations: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []

    def span(self, **kwargs: Any) -> Any:
        self.spans.append(kwargs)

        class _Span:
            def end(self, **kw: Any) -> None:
                kwargs["ended"] = kw

        return _Span()

    def generation(self, **kwargs: Any) -> _FakeGeneration:
        gen = _FakeGeneration()
        self.generations.append({"kwargs": kwargs, "gen": gen})
        return gen

    def update(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)


class _FakeClient:
    def __init__(self) -> None:
        self.traces: list[_FakeTrace] = []
        self.flushed = 0
        self.orphan_gens: list[dict[str, Any]] = []

    def trace(self, **kwargs: Any) -> _FakeTrace:
        t = _FakeTrace(tid=f"tr-{len(self.traces)+1}")
        self.traces.append(t)
        t._create_kwargs = kwargs  # type: ignore[attr-defined]
        return t

    def generation(self, **kwargs: Any) -> _FakeGeneration:
        gen = _FakeGeneration()
        self.orphan_gens.append({"kwargs": kwargs, "gen": gen})
        return gen

    def flush(self) -> None:
        self.flushed += 1


class TestLangfuseEnabled:
    def test_trace_records_and_flush(self, monkeypatch):
        from app.core import langfuse_tracing as lf
        from app.core.config import settings

        fake = _FakeClient()
        monkeypatch.setattr(settings, "langfuse_enabled", True)
        monkeypatch.setattr(settings, "langfuse_public_key", "pk")
        monkeypatch.setattr(settings, "langfuse_secret_key", "sk")
        monkeypatch.setattr(lf, "_client", fake)
        monkeypatch.setattr(lf, "_client_failed", False)

        with lf.trace(name="rag.ask", input={"question": "q"}, tags=["ask"]) as tr:
            assert tr.id == "tr-1"
            sp = tr.span(name="retrieve", input={"q": "q"})
            sp.end(output={"n": 1})
            lf.record_generation(
                name="llm.chat",
                model="qwen",
                messages=[{"role": "user", "content": "q"}],
                output="a",
                model_parameters={"temperature": 0},
            )

        assert fake.flushed == 1
        assert len(fake.traces) == 1
        assert fake.traces[0].spans[0]["name"] == "retrieve"
        assert fake.traces[0].generations[0]["kwargs"]["name"] == "llm.chat"
        assert fake.traces[0].generations[0]["gen"].ended["output"] == "a"

    def test_ask_attaches_trace_id(self, monkeypatch):
        """启用 Langfuse 时 ask 返回体带上 trace_id。"""
        from app.core import langfuse_tracing as lf
        from app.core.config import settings
        from app.rag.service import rag_service
        from app.rag.store import knowledge_index

        # 最小索引，避免依赖 seed
        knowledge_index.build(
            [
                {
                    "id": "K6-FU-2",
                    "domain": "K6",
                    "title": "中度 NPDR 随访",
                    "content": "中度非增殖期 DR，建议 3 至 6 个月复查眼底照相。",
                    "clause_no": "11.3",
                    "source_doc": "指南",
                    "version": "v1",
                    "effective_date": "2023-01-01",
                    "access_level": "doctor",
                    "status": "active",
                    "tags": ["grade_2", "followup_3_6m", "followup"],
                }
            ]
        )

        fake = _FakeClient()
        monkeypatch.setattr(settings, "langfuse_enabled", True)
        monkeypatch.setattr(settings, "langfuse_public_key", "pk")
        monkeypatch.setattr(settings, "langfuse_secret_key", "sk")
        monkeypatch.setattr(lf, "_client", fake)
        monkeypatch.setattr(lf, "_client_failed", False)

        result = rag_service.ask(
            question="中度 NPDR 多久复查？",
            audience="doctor",
            use_llm=False,
        )
        assert result["trace_id"] == "tr-1"
        assert fake.flushed >= 1
        assert any(s["name"] == "retrieve" for s in fake.traces[0].spans)
