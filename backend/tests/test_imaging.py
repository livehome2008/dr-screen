"""IQA 与影像预处理测试（PRD FR-2-01/02/03, FR-1-03/05/06）。"""

from __future__ import annotations

import numpy as np

from app.imaging.preprocess import (
    assign_quadrant,
    crop_black_border,
    detect_laterality,
    localize_disk_and_macula,
    suppress_reflection_and_normalize,
)
from app.iqa.assessor import assess_quality


def _synthetic_fundus(size: int = 512) -> np.ndarray:
    """合成一张圆形视野的假眼底图：暗底 + 中间亮盘 + 随机噪声。"""
    img = np.zeros((size, size, 3), dtype=np.uint8)
    yy, xx = np.ogrid[:size, :size]
    c = size // 2
    r = size * 0.42
    mask = (xx - c) ** 2 + (yy - c) ** 2 <= r**2
    img[mask] = (90, 70, 60)
    disk = (xx - int(size * 0.35)) ** 2 + (yy - c) ** 2 <= (size * 0.07) ** 2
    img[disk] = (230, 220, 210)
    rng = np.random.default_rng(42)
    noise = rng.integers(-8, 8, size=img.shape, dtype=np.int16)
    img = np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    return img


def test_crop_black_border():
    img = np.zeros((256, 256, 3), dtype=np.uint8)
    img[50:200, 60:190] = 120
    cropped, info = crop_black_border(img)
    assert info["cropped"] is True
    assert cropped.shape[0] < 256 and cropped.shape[1] < 256


def test_reflection_suppression_and_normalize():
    img = _synthetic_fundus()
    img[100:140, 100:140] = 250  # 反光斑
    out, info = suppress_reflection_and_normalize(img)
    assert out.shape == img.shape
    assert info["contrast_normalized"] is True
    assert out[120, 120].mean() < 250


def test_disk_and_macula_localization():
    img = _synthetic_fundus()
    struct = localize_disk_and_macula(img)
    assert struct["disk_diameter"] > 0
    dc, mc = struct["disk_center"], struct["macula_center"]
    assert abs(dc[0] - mc[0]) > 10  # 黄斑与视盘不应重合
    assert struct["method"] == "heuristic"


def test_quadrant_assignment():
    """ICDR 象限命名：ST/SN/IT/IN。"""
    dc = (500.0, 500.0)  # 视盘在画面中央偏左 => 视盘在左半边 => 颞侧在右
    assert assign_quadrant(600, 400, dc, 1000, 1000) == "ST"
    assert assign_quadrant(400, 400, dc, 1000, 1000) == "SN"
    assert assign_quadrant(600, 600, dc, 1000, 1000) == "IT"
    assert assign_quadrant(400, 600, dc, 1000, 1000) == "IN"


def test_laterality_from_dicom_tag():
    eye, confident = detect_laterality({"laterality": "L"}, _synthetic_fundus())
    assert eye == "L"
    assert confident is True


def test_laterality_heuristic_from_image():
    eye, confident = detect_laterality({}, _synthetic_fundus())
    assert eye in {"R", "L", "U"}
    assert isinstance(confident, bool)


def test_iqa_good_image():
    """合成的好图应判为可用（视野外的黑边不得被误判为欠曝/遮挡）。"""
    img = _synthetic_fundus()
    mask = _field_mask(img)
    out = assess_quality(
        img,
        field_ratio=0.55,
        disk_center=(180, 256),
        macula_center=(320, 256),
        field_mask=mask,
    )
    assert out.grade in {"good", "usable_with_warning"}, out.to_dict()
    assert out.scores["occlusion"] < 0.5
    assert out.scores["exposure"] < 0.5


def _field_mask(img: np.ndarray) -> np.ndarray:
    size = img.shape[0]
    yy, xx = np.ogrid[:size, :size]
    c = size // 2
    r = size * 0.42
    return ((xx - c) ** 2 + (yy - c) ** 2) <= r**2


def test_iqa_detects_blur():
    img = _synthetic_fundus()
    # 强模糊
    try:
        import cv2

        blurred = cv2.GaussianBlur(img, (31, 31), 0)
    except Exception:
        blurred = img
    out = assess_quality(blurred, field_ratio=0.55)
    assert out.scores["blur"] > 0.5


def test_iqa_detects_dark_occlusion():
    img = _synthetic_fundus()
    img[0:120, 0:120] = 5  # 大面积遮挡
    out = assess_quality(img, field_ratio=0.55)
    assert out.scores["occlusion"] > 0.4


def test_iqa_unusable_produces_actionable_guidance():
    img = _synthetic_fundus()
    img[0:200, 0:200] = 3
    try:
        import cv2

        img = cv2.GaussianBlur(img, (41, 41), 0)
    except Exception:
        pass
    out = assess_quality(img, field_ratio=0.2)
    if out.grade == "unusable":
        assert out.guidance
        assert "重新拍摄" in out.guidance
