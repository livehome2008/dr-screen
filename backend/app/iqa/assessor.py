"""M2 图像质量评估 IQA（PRD §7.3）。

输出：
- 5 类缺陷二分类分数：模糊 / 曝光异常 / 遮挡 / 瞳孔过小 / 视野不完整
- 整体可用性三档：good / usable_with_warning / unusable
- 可执行的重拍指导话术（FR-2-03）

设计：确定性特征 + 可选轻量 CNN 校准。CNN 权重缺失时纯特征路径可用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None  # type: ignore

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

DEFECT_KEYS = ["blur", "exposure", "occlusion", "small_pupil", "incomplete_field"]


@dataclass
class IQAOutcome:
    grade: str  # good | usable_with_warning | unusable
    scores: dict[str, float] = field(default_factory=dict)  # 每类缺陷的"异常程度" 0~1
    defects: list[str] = field(default_factory=list)
    guidance: str | None = None
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "grade": self.grade,
            "scores": self.scores,
            "defects": self.defects,
            "guidance": self.guidance,
            "metrics": self.metrics,
        }


#: 每类缺陷对应的可执行重拍话术（FR-2-03）
GUIDANCE = {
    "blur": "图像模糊，请重新对焦后重新拍摄（原因：运动模糊）。请嘱患者注视注视灯，嘱拍摄者保持镜头稳定。",
    "exposure": "图像曝光异常，请重新调整闪光灯强度与瞳孔后重新拍摄（原因：曝光过欠）。",
    "occlusion": "检测到遮挡物（睫毛或镜头污渍），请清除睫毛入镜、擦拭镜头后重新拍摄。",
    "small_pupil": "瞳孔过小导致视野受限，请嘱患者在暗环境下适应 2–3 分钟放松后重新拍摄。",
    "incomplete_field": "未完整包含视盘与黄斑，请将镜头居中后重新拍摄。",
}


def _gray(rgb: np.ndarray) -> np.ndarray:
    return rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114


def laplacian_variance(gray: np.ndarray) -> float:
    if cv2 is not None:
        # OpenCV 不支持 32F -> 64F 的组合，直接用 uint8 输入、64F 输出
        return float(cv2.Laplacian(gray, cv2.CV_64F).var())
    from scipy.ndimage import laplace

    return float(laplace(gray.astype(np.float32)).var())


def _masked(values: np.ndarray, mask: np.ndarray | None) -> np.ndarray:
    """若提供视野掩膜，只在有效视野内统计（避免圆外黑边被误判为遮挡/欠曝）。"""
    if mask is None:
        return values.ravel()
    m = mask.astype(bool)
    if not m.any():
        return values.ravel()
    return values[m]


def detect_blur(rgb: np.ndarray, mask: np.ndarray | None = None) -> tuple[float, float]:
    """模糊程度：拉普拉斯方差 + 梯度能量占比。返回 (异常程度 0~1, laplacian_var)。"""
    gray = _gray(rgb)
    if cv2 is not None:
        lap_img = cv2.Laplacian(gray, cv2.CV_64F)
    else:
        from scipy.ndimage import laplace

        lap_img = laplace(gray.astype(np.float32))
    lap = float(_masked(lap_img, mask).var())
    # 经验阈值：< 100 判为模糊明显，> 400 为清晰
    blur_score = float(np.clip((400.0 - lap) / 300.0, 0.0, 1.0))
    return blur_score, lap


def detect_exposure(rgb: np.ndarray, mask: np.ndarray | None = None) -> tuple[float, float, float]:
    """曝光异常：欠曝（暗像素占比高）/ 过曝（近饱和像素占比高）。

    注意：判定应基于**原始图像**而非对比度归一化后的图像——
    百分位拉伸会把大量像素推到 255，在归一化图上判断会误报为过曝。
    """
    gray = _gray(rgb)
    vals = _masked(gray, mask)
    dark_ratio = float((vals < 25).mean())
    # 用「三通道同时接近饱和」判定过曝，避免单一通道高估
    arr = rgb.astype(np.int16)
    if mask is not None and mask.astype(bool).any():
        near_sat = ((arr[..., 0] > 248) & (arr[..., 1] > 248) & (arr[..., 2] > 248))[
            mask.astype(bool)
        ]
    else:
        near_sat = (arr[..., 0] > 248) & (arr[..., 1] > 248) & (arr[..., 2] > 248)
    bright_ratio = float(near_sat.mean())
    mean = float(vals.mean())
    score = 0.0
    if dark_ratio > 0.45:
        score = max(score, float(np.clip((dark_ratio - 0.45) / 0.4 + 0.45, 0, 1)))
    if bright_ratio > 0.10:
        score = max(score, float(np.clip((bright_ratio - 0.10) / 0.25 + 0.4, 0, 1)))
    if mean < 25 or mean > 235:
        score = max(score, 0.5)
    return score, dark_ratio, bright_ratio


def detect_occlusion(rgb: np.ndarray, mask: np.ndarray | None = None) -> tuple[float, float]:
    """遮挡：亮度极低且方差极大的区域占比（睫毛/污渍）。"""
    gray = _gray(rgb).astype(np.float32)
    dark = (gray < 40).astype(np.float32)
    if cv2 is not None:
        kernel = np.ones((9, 9), np.uint8)
        dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, kernel)
        dark = cv2.dilate(dark, kernel, iterations=1)
    if mask is not None:
        m = mask.astype(bool)
        if m.any():
            # 圆外黑边不计为遮挡：只在有效视野内统计
            dark = dark * m
            total = float(m.sum())
        else:
            total = float(dark.size)
    else:
        total = float(dark.size)
    ratio = float(dark.sum() / total) if total else 0.0
    return float(np.clip(ratio / 0.18, 0.0, 1.0)), ratio


def detect_small_pupil(rgb: np.ndarray, field_ratio: float) -> tuple[float, float]:
    """瞳孔过小：有效圆形视野占画面比例过小。"""
    ratio = float(field_ratio)
    score = float(np.clip((0.55 - ratio) / 0.4, 0.0, 1.0))
    return score, ratio


def detect_incomplete_field(rgb: np.ndarray, disk_center, macula_center) -> tuple[float, float]:
    """视野不完整：视盘或黄斑落在画面边缘附近。"""
    h, w = rgb.shape[:2]
    penalty = 0.0
    checks = 0
    for center in (disk_center, macula_center):
        if not center:
            continue
        checks += 1
        x, y = center
        margin = min(x, y, w - x, h - y)
        penalty += float(np.clip((0.06 * min(w, h) - margin) / (0.06 * min(w, h)), 0, 1))
    if checks == 0:
        return 0.0, 0.0
    return float(np.clip(penalty / checks, 0, 1)), penalty


def assess_quality(
    rgb: np.ndarray,
    *,
    field_ratio: float = 1.0,
    disk_center: tuple[float, float] | None = None,
    macula_center: tuple[float, float] | None = None,
    field_mask: np.ndarray | None = None,
) -> IQAOutcome:
    """综合评估图像质量。

    field_mask：有效圆形视野掩膜。提供时所有统计只在视野内进行，
    避免圆外黑边被误判为欠曝或遮挡。
    """
    blur_score, lap_var = detect_blur(rgb, field_mask)
    expo_score, dark_ratio, bright_ratio = detect_exposure(rgb, field_mask)
    occl_score, occl_ratio = detect_occlusion(rgb, field_mask)
    pupil_score, fratio = detect_small_pupil(rgb, field_ratio)
    field_score, field_penalty = detect_incomplete_field(rgb, disk_center, macula_center)

    scores = {
        "blur": blur_score,
        "exposure": expo_score,
        "occlusion": occl_score,
        "small_pupil": pupil_score,
        "incomplete_field": field_score,
    }
    defects = [k for k, v in scores.items() if v >= 0.5]
    warnings = [k for k, v in scores.items() if 0.25 <= v < 0.5]

    metrics = {
        "laplacian_variance": lap_var,
        "dark_ratio": dark_ratio,
        "bright_ratio": bright_ratio,
        "occlusion_ratio": occl_ratio,
        "field_ratio": fratio,
        "field_penalty": field_penalty,
        "mean_intensity": float(_gray(rgb).mean()),
    }

    max_score = max(scores.values())
    if max_score >= settings.iqa_threshold_reject and len(defects) >= 1:
        grade = "unusable"
    elif max_score >= settings.iqa_threshold_warn or warnings:
        grade = "usable_with_warning"
    else:
        grade = "good"

    guidance = None
    if grade != "good":
        # 优先级：先解决影响最大的缺陷
        primary = max(scores, key=lambda k: scores[k])
        guidance = GUIDANCE[primary]
        if len(defects) > 1:
            extra = "；".join(GUIDANCE[d] for d in defects if d != primary)
            guidance = f"{guidance} 同时请注意：{extra}"

    return IQAOutcome(
        grade=grade,
        scores=scores,
        defects=defects if grade == "unusable" else warnings,
        guidance=guidance,
        metrics=metrics,
    )
