"""推理流水线（PRD §6.1 主流程）。

  去伪影 -> IQA -> 病灶检测 -> 病灶分割 -> 结构定位 -> DR 分级 -> DME -> 置信度 -> finding 组装
不可用图像在 IQA 处阻断，绝不输出"无 DR"（PRD R7 最危险错误类型）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from app.ai.service import AIService, Lesion
from app.core.logging import get_logger
from app.grading.decision import decide
from app.imaging.preprocess import PreprocessResult, preprocess_image
from app.iqa.assessor import IQAOutcome, assess_quality
from app.models.entities import DMELevel

logger = get_logger(__name__)


@dataclass
class PipelineResult:
    ok: bool
    blocked: bool = False
    quality: IQAOutcome | None = None
    lesions: list[Lesion] = field(default_factory=list)
    decision: dict[str, Any] | None = None
    prep: PreprocessResult | None = None
    segmentation: dict[str, Any] = field(default_factory=dict)
    latency_ms: int = 0
    engines: dict[str, str] = field(default_factory=dict)


class InferencePipeline:
    """确定性推理流水线。"""

    def __init__(self, ai: AIService | None = None) -> None:
        self.ai = ai or AIService()

    def run(self, image_path: str, *, quality_override: bool = False) -> PipelineResult:
        t0 = time.perf_counter()

        prep = preprocess_image(image_path)

        quality = assess_quality(
            prep.raw_rgb if prep.raw_rgb is not None else prep.rgb,
            field_ratio=float(prep.meta.get("field_ratio", 1.0)),
            disk_center=prep.disk_center,
            macula_center=prep.macula_center,
            field_mask=prep.field_mask,
        )
        if quality.grade == "unusable" and not quality_override:
            latency = int((time.perf_counter() - t0) * 1000)
            logger.info("inference_blocked_by_iqa", path=image_path, defects=quality.defects)
            return PipelineResult(
                ok=False,
                blocked=True,
                quality=quality,
                prep=prep,
                latency_ms=latency,
                engines=self.ai.engines(),
            )

        lesions, det_info = self.ai.detector.detect(prep)
        segmentation = self.ai.segmenter.segment(prep, lesions)
        model_probs, grade_info = self.ai.grader.predict(prep, lesions)

        decision = decide(
            model_probs=model_probs,
            lesions=[x.to_dict() for x in lesions],
            macula_center=prep.macula_center,
            disk_diameter=prep.disk_diameter,
            model_probs_source=str(grade_info.get("engine", "unknown")),
        ).to_dict()

        latency = int((time.perf_counter() - t0) * 1000)
        decision["latency_ms"] = latency
        decision["segmentation"] = segmentation
        decision["detector_info"] = det_info

        try:
            from app.api.v1.endpoints.metrics import observe_inference

            observe_inference(
                engine=str(grade_info.get("engine") or decision.get("engine") or "unknown"),
                latency_ms=latency,
            )
        except Exception:
            pass

        return PipelineResult(
            ok=True,
            blocked=False,
            quality=quality,
            lesions=lesions,
            decision=decision,
            prep=prep,
            segmentation=segmentation,
            latency_ms=latency,
            engines=self.ai.engines(),
        )


def referral_required(decision: dict[str, Any]) -> bool:
    """转诊级判定（FR-4-02）：中度 NPDR 及以上 或 疑似 DME。"""
    if decision.get("dr_grade", 0) >= 2:
        return True
    dme = decision.get("dme_level")
    return dme in (DMELevel.CENTER.value, DMELevel.NON_CENTER.value)


pipeline = InferencePipeline()
