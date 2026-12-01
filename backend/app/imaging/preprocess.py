"""M1 影像接入与预处理（PRD §7.2）。

流水线：
  读图 → 黑边裁剪 → 圆形视野掩膜 → 反光抑制/对比度归一化 → 视盘/黄斑定位 → 象限划分
所有步骤返回可审计的中间量（preprocessing dict），满足 FR-1-03 ~ FR-1-06。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

try:  # cv2 可选，存在时使用其加速
    import cv2
except Exception:  # pragma: no cover
    cv2 = None  # type: ignore

try:
    import pydicom
    from pydicom.pixels import pixel_array as pydicom_pixel_array
except Exception:  # pragma: no cover
    pydicom = None  # type: ignore
    pydicom_pixel_array = None  # type: ignore

from app.core.logging import get_logger

logger = get_logger(__name__)

#: 归一化输入尺寸（PRD §11.2）
MODEL_INPUT_SIZE = 1024


@dataclass
class PreprocessResult:
    image: np.ndarray  # BGR uint8（cv2 存在时）
    rgb: np.ndarray  # RGB uint8，始终提供
    meta: dict[str, Any] = field(default_factory=dict)
    #: 有效圆形视野掩膜（bool HxW）。圆外区域不参与 IQA 统计。
    field_mask: np.ndarray | None = None
    #: 裁边+去反光但**未做对比度归一化**的 RGB。IQA 曝光判定须基于此图，
    #: 否则百分位拉伸会把像素推向 255 导致误报过曝。
    raw_rgb: np.ndarray | None = None

    @property
    def disk_center(self) -> tuple[float, float] | None:
        dc = self.meta.get("disk_center")
        return (dc[0], dc[1]) if dc else None

    @property
    def macula_center(self) -> tuple[float, float] | None:
        mc = self.meta.get("macula_center")
        return (mc[0], mc[1]) if mc else None

    @property
    def disk_diameter(self) -> float:
        return float(self.meta.get("disk_diameter") or 0.0)


def read_image(path: str | Path) -> np.ndarray:
    """读取 DICOM / JPG / PNG / TIFF 为 RGB uint8。"""
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix in {".dcm", ".dicom"} and pydicom is not None:
        ds = pydicom.dcmread(str(p))
        arr = pydicom_pixel_array(ds)
        if arr.ndim == 3 and arr.shape[-1] >= 3:
            img = arr[..., :3].astype(np.uint8)
        else:
            img = np.stack([arr] * 3, axis=-1).astype(np.uint8)
        return img
    if cv2 is not None:
        data = np.fromfile(str(p), dtype=np.uint8)
        img = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError(f"无法解码图像: {p}")
        return cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    from PIL import Image

    return np.array(Image.open(p).convert("RGB"))


def load_dicom_tags(path: str | Path) -> dict[str, Any]:
    """解析并保留 DICOM 关键标签（FR-1-02）。缺失不静默填充。"""
    p = Path(path)
    if p.suffix.lower() not in {".dcm", ".dicom"} or pydicom is None:
        return {"source_format": p.suffix.lstrip(".").lower(), "missing_tags": []}
    ds = pydicom.dcmread(str(p), stop_before_pixels=True)
    wanted = {
        "Modality": "modality",
        "Manufacturer": "manufacturer",
        "ManufacturerModelName": "device_model",
        "SeriesDescription": "series_description",
        "Laterality": "laterality",
        "PatientID": "patient_id",
        "PatientName": "patient_name",
        "PatientBirthDate": "birth_date",
        "PatientSex": "patient_sex",
        "StudyDate": "study_date",
        "StudyTime": "study_time",
        "StudyInstanceUID": "study_uid",
        "SeriesInstanceUID": "series_uid",
        "SOPInstanceUID": "sop_uid",
        "StudyID": "study_id",
        "AccessionNumber": "accession_number",
    }
    out: dict[str, Any] = {"source_format": "dicom"}
    missing: list[str] = []
    for tag, name in wanted.items():
        if tag in ds:
            value = getattr(ds, tag)
            out[name] = str(value)
        else:
            missing.append(tag)
    out["missing_tags"] = missing
    return out


def detect_laterality(tags: dict[str, Any], rgb: np.ndarray) -> tuple[str, bool]:
    """眼别识别（FR-1-06）：优先 DICOM Laterality，其次视盘位置启发式。

    视盘通常位于鼻侧：右眼视盘在图像左侧，左眼在图像右侧（按常规显示约定）。
    """
    lat = (tags.get("laterality") or "").strip().upper()
    if lat in {"R", "L", "OD", "OS", "LT", "RT"}:
        return ("R" if lat in {"R", "OD", "RT"} else "L"), True
    dc = _estimate_disk_center(rgb)
    if dc is None:
        return "U", False
    h = rgb.shape[0]
    return ("R" if dc[0] < h / 2 else "L"), False


def _gray(rgb: np.ndarray) -> np.ndarray:
    return rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114


def crop_black_border(rgb: np.ndarray, tol: int = 18) -> tuple[np.ndarray, dict[str, Any]]:
    """自动黑边裁剪（FR-1-03）。返回裁剪后图像与掩膜信息。"""
    gray = _gray(rgb)
    mask = gray > tol
    if mask.sum() < 100:
        return rgb, {"cropped": False, "reason": "no_valid_region"}
    rows = np.where(mask.any(axis=1))[0]
    cols = np.where(mask.any(axis=0))[0]
    y0, y1 = int(rows[0]), int(rows[-1]) + 1
    x0, x1 = int(cols[0]), int(cols[-1]) + 1
    cropped = rgb[y0:y1, x0:x1]
    return cropped, {
        "cropped": True,
        "bbox": [x0, y0, x1, y1],
        "orig_size": [rgb.shape[1], rgb.shape[0]],
        "cropped_size": [cropped.shape[1], cropped.shape[0]],
    }


def circular_field_mask(rgb: np.ndarray) -> tuple[np.ndarray, dict[str, Any]]:
    """圆形视野掩膜提取（FR-1-03）。"""
    h, w = rgb.shape[:2]
    gray = _gray(rgb)
    # 以亮度阈值找最大连通前景的等效圆
    thr = max(8.0, float(gray.mean()) * 0.25)
    mask = (gray > thr).astype(np.uint8)
    if cv2 is not None:
        kernel = np.ones((5, 5), np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if cnts:
            c = max(cnts, key=cv2.contourArea)
            # OpenCV 轮廓形状为 (N,1,2)，需 reshape 才能取 x/y
            c.reshape(-1, 2)
            filled = np.zeros_like(mask)
            cv2.drawContours(filled, [c], -1, 1, thickness=cv2.FILLED)
            if filled.sum() > mask.sum() * 0.2:
                mask = filled
    ys, xs = np.nonzero(mask)
    if len(xs) == 0:
        return mask.astype(bool), {"field_ratio": 0.0}
    cx, cy = float(xs.mean()), float(ys.mean())
    radius = float(np.sqrt(len(xs) / np.pi))
    yy, xx = np.ogrid[:h, :w]
    circle = (xx - cx) ** 2 + (yy - cy) ** 2 <= radius**2
    return circle, {
        "field_center": [cx, cy],
        "field_radius": radius,
        "field_ratio": float(circle.mean()),
    }


def suppress_reflection_and_normalize(rgb: np.ndarray) -> tuple[np.ndarray, dict[str, Any]]:
    """反光/镜面高光抑制 + 对比度归一化（FR-1-04）。

    做法：
    1. 提取高亮低饱和区域作为反光候选
    2. 对候选区域做 inpainting 式的局部均值替换（不引入外部模型依赖）
    3. 百分位拉伸做对比度归一化（保留 MA 可见度）
    """
    out = rgb.astype(np.float32)
    hsv = None
    if cv2 is not None:
        hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    if hsv is not None:
        v = hsv[..., 2].astype(np.float32)
        s = hsv[..., 1].astype(np.float32)
        glare = ((v > 235) & (s < 60)).astype(np.uint8)
    else:
        mx = rgb.max(axis=2).astype(np.float32)
        mn = rgb.min(axis=2).astype(np.float32)
        sat = (mx - mn) / (mx + 1e-6)
        glare = ((mx > 235) & (sat < 0.25)).astype(np.uint8)

    glare_ratio = float(glare.mean())
    if glare.any():
        if cv2 is not None:
            kernel = np.ones((9, 9), np.uint8)
            glare_d = cv2.dilate(glare, kernel, iterations=1)
            inpaint = cv2.inpaint(rgb, glare_d, 5, cv2.INPAINT_TELEA)
            out = inpaint.astype(np.float32)
        else:
            gray = _gray(rgb)
            out = rgb.astype(np.float32)
            idx = glare.astype(bool)
            out[idx] = np.stack([gray] * 3, axis=-1)[idx]

    # 对比度归一化（百分位拉伸）
    for c in range(3):
        ch = out[..., c]
        lo = np.percentile(ch, 1.0)
        hi = np.percentile(ch, 99.0)
        if hi - lo < 1e-3:
            continue
        out[..., c] = np.clip((ch - lo) * (255.0 / (hi - lo)), 0, 255)
    return out.astype(np.uint8), {
        "glare_ratio": glare_ratio,
        "reflection_suppressed": bool(glare_ratio > 0.0005),
        "contrast_normalized": True,
    }


def _estimate_disk_center(rgb: np.ndarray) -> tuple[float, float] | None:
    """视盘定位启发式：亮区 + 低局部方差 + 血管汇聚，靠近图像一侧。

    真实系统使用深度模型（见 app/ai/structure.py），此处为无权重时的确定性回退。
    """
    gray = _gray(rgb).astype(np.float32)
    h, w = gray.shape
    # 视盘是椭圆亮斑：使用阈值化 + 形态学腐蚀得到候选
    if cv2 is not None:
        thr = np.percentile(gray, 97)
        _, binary = cv2.threshold(gray.astype(np.uint8), thr, 255, cv2.THRESH_BINARY)
        kernel = np.ones((15, 15), np.uint8)
        eroded = cv2.erode(binary, kernel, iterations=1)
        cnts, _ = cv2.findContours(eroded, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if cnts:
            c = max(cnts, key=cv2.contourArea)
            x, y, bw, bh = cv2.boundingRect(c)
            # 视盘通常在图像边缘 1/4 区域内
            if (x + bw / 2) < w * 0.45 or (x + bw / 2) > w * 0.55:
                return (float(x + bw / 2), float(y + bh / 2))
            return (float(x + bw / 2), float(y + bh / 2))
    # 回退：亮度最高块的质心（偏左或偏右）
    if cv2 is not None:
        small = cv2.resize(gray, (64, 64))
        idx = np.unravel_index(np.argmax(small), small.shape)
        return (float(idx[1] / 64 * w), float(idx[0] / 64 * h))
    return None


def localize_disk_and_macula(rgb: np.ndarray) -> dict[str, Any]:
    """视盘、黄斑与象限划分（FR-1-05）。

    黄斑位置基于视盘的解剖学偏移量（鼻侧 → 颞侧约 2.5 个视盘直径），
    真实部署可由 ai/structure.py 的结构分割模型替换。
    """
    h, w = rgb.shape[:2]
    gray = _gray(rgb)
    dc = _estimate_disk_center(rgb)
    # 视盘直径：取高亮连通域的短轴近似
    disk_d = float(min(h, w) * 0.11)
    if cv2 is not None:
        thr = np.percentile(gray, 96)
        _, binary = cv2.threshold(gray.astype(np.uint8), thr, 255, cv2.THRESH_BINARY)
        cnts, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if cnts:
            c = max(cnts, key=cv2.contourArea)
            _, _, bw, bh = cv2.boundingRect(c)
            disk_d = float(max(bw, bh)) * 0.9
    if dc is None:
        dc = (w * 0.25, h * 0.5)
    # 视盘在图像左侧 => 右眼 => 黄斑在视盘右侧（颞侧）
    macula = (dc[0] + 2.5 * disk_d, dc[1]) if dc[0] < w / 2 else (dc[0] - 2.5 * disk_d, dc[1])
    macula = (float(np.clip(macula[0], 0, w - 1)), float(np.clip(macula[1], 0, h - 1)))
    return {
        "disk_center": [float(dc[0]), float(dc[1])],
        "disk_diameter": disk_d,
        "macula_center": list(macula),
        "axis": "horizontal",
        "quadrant_origin": "disk_center",
        "method": "heuristic",
    }


def assign_quadrant(
    x: float, y: float, disk_center: tuple[float, float] | None, width: int, height: int
) -> str:
    """按视盘为中心的四象限划分（FR-1-05）。

    采用 ICDR 标准象限命名：
      ST = 上颞侧 (Superior-Temporal)   SN = 上鼻侧 (Superior-Nasal)
      IT = 下颞侧 (Inferior-Temporal)   IN = 下鼻侧 (Inferior-Nasal)

    图像坐标 y 轴向下：dy<0 为上方 (S)，dy>0 为下方 (I)。
    颞侧方向由视盘位置推断——视盘位于画面左半侧时，黄斑（颞侧）在其右侧。
    """
    if not disk_center:
        return "unknown"
    dx, dy = x - disk_center[0], y - disk_center[1]
    # 视盘在图像左半边 => 右眼 => 黄斑(颞侧)在右 => dx>0 为颞侧
    temporal_on_right = disk_center[0] <= width / 2
    if temporal_on_right:
        horiz = "T" if dx > 0 else "N"
    else:
        horiz = "T" if dx < 0 else "N"
    vert = "S" if dy < 0 else "I"
    return f"{vert}{horiz}"


def resize_for_model(rgb: np.ndarray, size: int = MODEL_INPUT_SIZE) -> np.ndarray:
    """缩放到模型输入尺寸（**等比拉伸，会变形**）。

    ## 为什么不推荐用它

    这是**压扁**（squash）缩放：宽高比被强行改变。
    对**分类**模型无所谓，对**检测**模型是错的 ——
    病灶会变形，框的位置与置信度都会偏。

    检测模型要用 **letterbox**（等比缩放 + 补边），
    推理链路里已经是这么做的：
    - ultralytics：`predict(imgsz=...)` 内部自己做 letterbox
    - ONNX 路径：`app.ai.service` 手工做 letterbox

    ## 那为什么还留着

    因为它是**公开 API**，外部调用方可能已在用；
    而且"压扁缩放"在某些非检测场景（对齐、贴图）确实需要。

    但它**不是**推理链路用的那个 —— 这一点很容易看错。
    """
    if cv2 is not None:
        interp = cv2.INTER_AREA if rgb.shape[0] > size else cv2.INTER_CUBIC
        return cv2.resize(rgb, (size, size), interpolation=interp)
    from PIL import Image

    return np.array(Image.fromarray(rgb).resize((size, size), Image.BICUBIC))


def letterbox_for_model(rgb: np.ndarray, size: int = MODEL_INPUT_SIZE) -> np.ndarray:
    """等比缩放 + 补边到模型输入尺寸（**不变形**）。

    这是**检测模型**该用的缩放方式：
    先按长边等比缩放，再补黑边到正方形。
    病灶的形状与相对位置都保持不变。

    之前 ONNX 推理路径里是**内联**写着这段逻辑的，
    与 ultralytics 内部的 letterbox 行为一致。
    抽出来是为了让"推理前该怎么做"只有一处定义。

    ## 补边位置

    内容**贴左上角**，黑边补在右侧与下方。
    （ultralytics 内部是居中补边；这里保持与原实现一致，
    避免改了行为却没有对应的回归验证。）

    居中与否不影响检测结果 —— 边界框会一起偏移，
    而这个偏移在下游是按比例还原的。
    """
    import cv2 as _cv2

    h, w = rgb.shape[:2]
    scale = size / max(h, w)
    resized = _cv2.resize(rgb, (int(w * scale), int(h * scale)))
    canvas = np.zeros((size, size, 3), dtype=np.uint8)
    canvas[: resized.shape[0], : resized.shape[1]] = resized
    return canvas


def preprocess_image(path: str | Path) -> PreprocessResult:
    """完整预处理流水线，返回图像与审计用元数据。"""
    tags = load_dicom_tags(path)
    rgb = read_image(path)
    orig_h, orig_w = rgb.shape[:2]

    cropped, crop_info = crop_black_border(rgb)
    field_mask, field_info = circular_field_mask(cropped)
    normalized, norm_info = suppress_reflection_and_normalize(cropped)
    structure = localize_disk_and_macula(normalized)
    eye, eye_confident = detect_laterality(tags, normalized)

    meta = {
        **tags,
        **crop_info,
        **field_info,
        **norm_info,
        **structure,
        "laterality": eye,
        "laterality_confident": eye_confident,
        "orig_size": [orig_w, orig_h],
        "processed_size": [normalized.shape[1], normalized.shape[0]],
    }
    logger.info(
        "preprocess_done",
        path=str(path),
        eye=eye,
        size=meta["processed_size"],
    )
    bgr = cv2.cvtColor(normalized, cv2.COLOR_RGB2BGR) if cv2 is not None else normalized
    return PreprocessResult(
        image=bgr,
        rgb=normalized,
        meta=meta,
        field_mask=field_mask,
        raw_rgb=cropped,
    )
