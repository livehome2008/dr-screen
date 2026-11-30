"""RAG 知识中枢（PRD §8）。

模块：
  - corpus.py      知识域定义与条目元数据校验（FR-6-01/02）
  - store.py       知识条目存储 + 向量/BM25 混合索引 + RRF 融合 + 重排 + 压缩
  - generator.py   受控生成：模板槽位 + 引用绑定 + 数字白名单 + 降级链
  - safety.py      红线意图分类与拒答（FR-6-05/06）
  - service.py     对外服务：报告依据检索 / 医生问答 / 患者问答
"""

from __future__ import annotations

from app.rag.corpus import (
    ACCESS_LEVELS,
    DOMAINS,
    REQUIRED_METADATA,
    KnowledgeDomain,
    validate_entry_metadata,
)
from app.rag.generator import Citation, GeneratorOutput, generate_report_text
from app.rag.safety import IntentClassifier, classify_intent
from app.rag.safety import SafetyDecision as SafetyDecision
from app.rag.service import RAGService, rag_service
from app.rag.store import KnowledgeIndex, knowledge_index

__all__ = [
    "ACCESS_LEVELS",
    "DOMAINS",
    "REQUIRED_METADATA",
    "Citation",
    "GeneratorOutput",
    "IntentClassifier",
    "KnowledgeDomain",
    "KnowledgeIndex",
    "RAGService",
    "SafetyDecision",
    "classify_intent",
    "generate_report_text",
    "knowledge_index",
    "rag_service",
    "validate_entry_metadata",
]
