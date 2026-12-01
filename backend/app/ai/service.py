"""AI 能力层统一入口：深度模型优先，缺失权重时自动降级为确定性实现。

核心契约（PRD §11.2）：
  分级：ConvNeXt-B（主选）/ Swin-B（对照）→ 5 类 + 序数回归
  检测：YOLOv8-x（主选）+ SAHI 切片增强
  分割：SegFormer-B3（主选）/ U-Net（降级）
  结构：视盘/黄斑/血管

权重来源：**清单驱动**（`models/manifest.json`，见 `app.registry.weights`）。
没有在清单中登记的权重不会被加载 —— 加载什么、用哪个版本，全部可审计。

模型权重缺失（AutoDL 上未下载或未挂载）时，**功能不缺失**：
  - 检测回退：基于颜色/对比度的确定性候选病灶生成（用于链路联通与演示）
  - 分级回退：基于回退检测结果的统计特征 + 规则引擎给出概率
  - 引擎标识写入 finding.engine，注册可追溯

重要：`engines()` 如实反映**实际生效**的引擎。权重文件存在但 sha256 校验失败，
或清单未登记，都不会启用深度模型 —— "文件名对了就用"是不可接受的。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

import numpy as np

from app.core.config import settings
from app.core.logging import get_logger
from app.imaging.preprocess import (
    MODEL_INPUT_SIZE,
    PreprocessResult,
    assign_quadrant,
    letterbox_for_model,
)
from app.registry.weights import WeightEntry, load_manifest, resolve

logger = get_logger(__name__)

try:
    import torch  # type: ignore
except Exception:  # pragma: no cover
    torch = None  # type: ignore

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None  # type: ignore


@dataclass
class Lesion:
    type: str
    x: float
    y: float
    w: float
    h: float
    area_px: float
    confidence: float
    quadrant: str = "unknown"
    near_macula: bool = False
    source: str = "model"

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "w": round(self.w, 2),
            "h": round(self.h, 2),
            "area_px": round(self.area_px, 2),
            "confidence": round(self.confidence, 4),
            "quadrant": self.quadrant,
            "near_macula": self.near_macula,
            "source": self.source,
        }


def _resolve_device() -> str:
    if settings.device != "auto":
        return settings.device
    if torch is not None and torch.cuda.is_available():
        return "cuda"
    return "cpu"


def _entry_input_size(entry: WeightEntry | None, *, default: int = MODEL_INPUT_SIZE) -> int:
    """从**权重清单**读模型输入尺寸。

    ## 为什么要从清单读，而不是硬编码

    `models/manifest.json` 里每个权重都登记了 `meta.imgsz` /
    `meta.input_size`。但推理代码之前是**写死 1024** 的 ——
    清单登记的值被忽略。

    后果：换一个输入尺寸不是 1024 的模型（比如 640），
    要去改**代码**，而改代码不会触发任何检查 ——
    清单说 640、代码说 1024，两边不一致时**没有任何东西会报错**，
    只会推理出垃圾结果。

    现在统一从清单读，读不到才回落到默认值。
    """
    if entry is None:
        return default
    meta = entry.meta or {}
    raw = meta.get("imgsz") or meta.get("input_size")
    try:
        size = int(raw)
    except (TypeError, ValueError):
        return default
    return size if size > 0 else default


class Detector:
    """病灶检测适配器：清单登记的检测权重优先，回退到确定性颜色/形态学检测。"""

    def __init__(self) -> None:
        self.device = _resolve_device()
        self._model = None
        self._entry: WeightEntry | None = resolve("detect")
        self._model_path = self._entry.path if self._entry else None
        #: 权重已登记且文件可用
        self.available = self._entry is not None
        #: 推理运行时依赖就绪（torch + ultralytics）。**权重就绪 != 能跑**
        self.ready = False

    def _input_size(self) -> int:
        """模型输入尺寸（从权重清单读，不硬编码）。"""
        return _entry_input_size(self._entry)

    def load(self) -> None:
        if not self.available:
            return
        if torch is None:
            # 权重在，但推理栈没装 —— 明确降级，不假装能跑
            logger.warning(
                "detector_runtime_missing", reason="torch_not_installed", path=str(self._model_path)
            )
            self.ready = False
            return
        try:  # pragma: no cover - 需要权重
            from ultralytics import YOLO

            self._model = YOLO(str(self._model_path))
            self._model.to(self.device)
            self.ready = True
            logger.info(
                "detector_loaded",
                path=str(self._model_path),
                device=self.device,
                version=self._entry.version if self._entry else None,
            )
        except Exception as exc:
            logger.warning("detector_load_failed", error=str(exc))
            # 权重本身仍在（available 保持 True），只是运行时不可用
            self.ready = False

    def detect(self, prep: PreprocessResult) -> tuple[list[Lesion], dict[str, Any]]:
        start = time.perf_counter()
        if self.ready:
            try:
                lesions, info = self._detect_deep(prep)
                return lesions, info
            except Exception as exc:  # pragma: no cover
                logger.warning("detector_deep_failed_fallback", error=str(exc))
        lesions = self._detect_heuristic(prep)
        return lesions, {
            "engine": "heuristic",
            "latency_ms": int((time.perf_counter() - start) * 1000),
        }

    def _detect_deep(
        self, prep: PreprocessResult
    ) -> tuple[list[Lesion], dict[str, Any]]:  # pragma: no cover
        rgb = prep.rgb
        # imgsz / conf / iou 全部来自权重清单的 meta —— 之前是写死的，
        # 清单里登记的值被忽略。改模型时改清单即可，不必改代码。
        meta = (self._entry.meta if self._entry else {}) or {}
        results = self._model.predict(
            rgb,
            imgsz=self._input_size(),
            conf=float(meta.get("conf", 0.15)),
            iou=float(meta.get("iou", 0.5)),
            verbose=False,
            device=self.device,
        )
        res = results[0]
        names = res.names
        out: list[Lesion] = []
        boxes = res.boxes
        # 类别映射来自清单登记（模型原生类别 -> PRD 病灶类型）
        class_map = self._entry.class_map if self._entry else {}
        unmapped: set[int] = set()
        if boxes is not None and len(boxes):
            xyxy = boxes.xyxy.cpu().numpy()
            confs = boxes.conf.cpu().numpy()
            clss = boxes.cls.cpu().numpy().astype(int)
            h, w = rgb.shape[:2]
            for (x1, y1, x2, y2), cf, ci in zip(xyxy, confs, clss, strict=False):
                ci = int(ci)
                if ci in class_map:
                    ltype = class_map[ci]
                else:
                    unmapped.add(ci)
                    ltype = str(names.get(ci, "MA")).upper()
                bw, bh = float(x2 - x1), float(y2 - y1)
                cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
                out.append(
                    Lesion(
                        type=ltype,
                        x=float(x1),
                        y=float(y1),
                        w=bw,
                        h=bh,
                        area_px=bw * bh,
                        confidence=float(cf),
                        quadrant=assign_quadrant(cx, cy, prep.disk_center, w, h),
                        near_macula=self._near_macula(cx, cy, prep),
                        source="model",
                    )
                )
        if unmapped:
            logger.warning(
                "detector_unmapped_classes",
                classes=sorted(unmapped),
                hint="清单 class_map 未覆盖这些类别 id，请在 models/manifest.json 中补全",
            )
        return out, {
            "engine": "yolov8x",
            "count": len(out),
            "model_version": self._entry.version if self._entry else None,
        }

    def _near_macula(self, cx: float, cy: float, prep: PreprocessResult) -> bool:
        mc = prep.macula_center
        if not mc or prep.disk_diameter <= 0:
            return False
        return math.hypot(cx - mc[0], cy - mc[1]) / prep.disk_diameter <= 2.0

    def _detect_heuristic(self, prep: PreprocessResult) -> list[Lesion]:
        """确定性回退检测。

        基于眼科图像的典型色彩特征：
        - 硬性渗出/软性渗出：局部高亮低饱和的黄色斑块
        - 出血/微动脉瘤：局部偏暗（相对背景偏暗）的红黑斑点
        该实现不追求临床精度，仅保证链路联通与 UI 可演示。
        """
        rgb = prep.rgb
        h, w = rgb.shape[:2]
        out: list[Lesion] = []
        if cv2 is None:
            return out

        hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
        hue, sat, val = (
            hsv[..., 0].astype(np.int32),
            hsv[..., 1].astype(np.int32),
            hsv[..., 2].astype(np.int32),
        )

        # 黄色渗出：H 20-35，饱和度高
        yellow_mask = (((hue >= 18) & (hue <= 35)) & (sat > 90) & (val > 120)).astype(
            np.uint8
        ) * 255
        # 暗病灶（出血/MA）
        dark_mask = ((val < 95) & (sat > 60)).astype(np.uint8) * 255

        for mask, ltype, min_area, conf in (
            (yellow_mask, "EX", 6, 0.45),
            (dark_mask, "HE", 4, 0.40),
        ):
            kernel = np.ones((3, 3), np.uint8)
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
            n, _, stats, centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
            for i in range(1, n):
                area = stats[i, cv2.CC_STAT_AREA]
                if area < min_area:
                    continue
                bw = float(stats[i, cv2.CC_STAT_WIDTH])
                bh = float(stats[i, cv2.CC_STAT_HEIGHT])
                bx = float(stats[i, cv2.CC_STAT_LEFT])
                by = float(stats[i, cv2.CC_STAT_TOP])
                cx, cy = float(centroids[i][0]), float(centroids[i][1])
                # 面积越小越可能是 MA（微动脉瘤）
                if ltype == "HE" and area <= 12:
                    ltype_i = "MA"
                else:
                    ltype_i = ltype
                out.append(
                    Lesion(
                        type=ltype_i,
                        x=bx,
                        y=by,
                        w=bw,
                        h=bh,
                        area_px=float(area),
                        confidence=conf,
                        quadrant=assign_quadrant(cx, cy, prep.disk_center, w, h),
                        near_macula=self._near_macula(cx, cy, prep),
                        source="heuristic",
                    )
                )
        return out


class Grader:
    """分级模型适配器：清单登记的分级权重（ConvNeXt-B / Swin-B），缺失时按证据统计给出概率。"""

    def __init__(self) -> None:
        self.device = _resolve_device()
        self._model = None
        self._entry: WeightEntry | None = resolve("grade")
        self._model_path = self._entry.path if self._entry else None
        #: 权重已登记且文件可用
        self.available = self._entry is not None
        #: 推理运行时依赖就绪（onnxruntime）。**权重就绪 != 能跑**
        self.ready = False
        self._sess = None

    def _input_size(self) -> int:
        """模型输入尺寸（从权重清单读，不硬编码）。"""
        return _entry_input_size(self._entry)

    def load(self) -> None:
        if not self.available:
            logger.info("grader_fallback_heuristic", reason="no_registered_weights")
            return
        if self._entry is not None and self._entry.framework == "onnx":
            try:  # pragma: no cover - 需要权重
                import onnxruntime as ort  # type: ignore

                providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
                self._sess = ort.InferenceSession(str(self._model_path), providers=providers)
                self.ready = True
                logger.info(
                    "grader_loaded",
                    path=str(self._model_path),
                    version=self._entry.version,
                    device=self.device,
                )
            except Exception as exc:
                logger.warning("grader_load_failed", error=str(exc))
                # 权重本身仍在（available 保持 True），只是运行时不可用
                self.ready = False

    def predict(
        self, prep: PreprocessResult, lesions: list[Lesion]
    ) -> tuple[list[float], dict[str, Any]]:
        start = time.perf_counter()
        if self.ready:  # pragma: no cover
            try:
                probs, info = self._predict_deep(prep)
                return probs, info
            except Exception as exc:
                logger.warning("grader_deep_failed_fallback", error=str(exc))
        probs = self._predict_heuristic(lesions)
        return probs, {
            "engine": "heuristic",
            "latency_ms": int((time.perf_counter() - start) * 1000),
        }

    def _predict_deep(
        self, prep: PreprocessResult
    ) -> tuple[list[float], dict[str, Any]]:  # pragma: no cover
        if self._sess is None:
            import onnxruntime as ort  # type: ignore

            providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
            self._sess = ort.InferenceSession(str(self._model_path), providers=providers)

        sess = self._sess
        inp = sess.get_inputs()[0]
        rgb = prep.rgb
        # letterbox（等比缩放 + 补边），与 ultralytics 内部行为一致。
        # 尺寸来自模型清单，不是硬编码 —— 换模型时不会忘了改这里。
        canvas = letterbox_for_model(rgb, size=self._input_size())
        blob = (canvas.astype(np.float32) / 255.0).transpose(2, 0, 1)[None]
        logits = sess.run(None, {inp.name: blob})[0][0]
        if logits.size == 5:
            e = np.exp(logits - logits.max())
            probs = (e / e.sum()).tolist()
        else:  # 序数头：4 个累积 logit
            from app.grading.decision import _ordinal_softmax

            probs = _ordinal_softmax(list(logits))
        return probs, {
            "engine": "convnext_b",
            "model_version": self._entry.version if self._entry else None,
        }

    def _predict_heuristic(self, lesions: list[Lesion]) -> list[float]:
        """基于回退检测证据统计的概率分布（保证单调且可解释）。"""
        counts = {"MA": 0, "HE": 0, "EX": 0, "SE": 0, "IRMA": 0, "NV": 0}
        for les in lesions:
            counts[les.type] = counts.get(les.type, 0) + 1
        sum(counts.values())
        score = (
            0.9 * counts["MA"]
            + 1.0 * counts["HE"]
            + 1.4 * counts["EX"]
            + 1.8 * counts["SE"]
            + 2.4 * counts["IRMA"]
            + 3.5 * counts["NV"]
        )
        # 映射到等级分数
        grade_score = 0.0
        if score < 1.5:
            grade_score = 0.0
        elif score < 6:
            grade_score = 1.0
        elif score < 18:
            grade_score = 2.0
        elif score < 40:
            grade_score = 3.0
        else:
            grade_score = 4.0
        # 以 grade_score 为中心构造单调分布
        centers = [0.0, 1.0, 2.0, 3.0, 4.0]
        sigma = 0.85
        raw = [math.exp(-((c - grade_score) ** 2) / (2 * sigma**2)) for c in centers]
        s = sum(raw) or 1.0
        return [round(r / s, 6) for r in raw]


class Segmenter:
    """分割适配器：清单登记的分割权重（SegFormer-B3 / U-Net），缺失时由检测框生成粗 mask 面积估计。"""

    def __init__(self) -> None:
        self.device = _resolve_device()
        self._model = None
        self._entry: WeightEntry | None = resolve("segment")
        self._model_path = self._entry.path if self._entry else None
        #: 权重已登记且文件可用
        self.available = self._entry is not None
        #: 分割推理运行时依赖就绪
        self.ready = False

    def segment(self, prep: PreprocessResult, lesions: list[Lesion]) -> dict[str, Any]:
        if self.ready:  # pragma: no cover
            return {
                "engine": "segformer_b3",
                "masks": [],
                "model_version": self._entry.version if self._entry else None,
            }
        per_type: dict[str, float] = {}
        for les in lesions:
            per_type[les.type] = per_type.get(les.type, 0.0) + les.area_px
        total_px = float(prep.rgb.shape[0] * prep.rgb.shape[1]) or 1.0
        return {
            "engine": "heuristic",
            "area_by_type": {k: round(v, 2) for k, v in per_type.items()},
            "area_ratio_by_type": {k: round(v / total_px, 6) for k, v in per_type.items()},
            "note": "回退实现：以检测框面积近似分割面积，仅用于链路联通，非临床精度。",
        }


class AIService:
    """AI 能力门面。"""

    def __init__(self) -> None:
        self.detector = Detector()
        self.grader = Grader()
        self.segmenter = Segmenter()

    def load(self) -> None:
        self.detector.load()
        self.grader.load()

    def engines(self) -> dict[str, Any]:
        """如实反映**当前实际生效**的引擎与权重版本。

        关键区分：
        - `weight_registered`：权重在清单里且文件校验通过
        - `*_engine`：该任务**当前真正在跑**的引擎

        权重登记了但推理栈没装（缺 torch / ultralytics / onnxruntime），
        或权重文件校验失败 —— 这两种情况下引擎必须是 `heuristic`，
        因为此时跑的是回退实现，不是真实模型。
        调用方不应把回退结果当成真实模型产出（PRD §7 边界声明）。
        """
        return {
            "detector": "yolov8x" if self.detector.ready else "heuristic",
            "grader": "convnext_b" if self.grader.ready else "heuristic",
            "segmenter": "segformer_b3" if self.segmenter.ready else "heuristic",
            "device": self.detector.device,
            "weight_version": {
                "detector": self.detector._entry.version if self.detector._entry else None,
                "grader": self.grader._entry.version if self.grader._entry else None,
                "segmenter": self.segmenter._entry.version if self.segmenter._entry else None,
            },
            "weight_registered": {
                "detector": self.detector.available,
                "grader": self.grader.available,
                "segmenter": self.segmenter.available,
            },
            "runtime_ready": {
                "detector": self.detector.ready,
                "grader": self.grader.ready,
                "segmenter": self.segmenter.ready,
            },
        }

    def reload_weights(self) -> dict[str, Any]:
        """重新按清单解析权重（用于运维热加载）。

        清单变更后无需重启进程即可切换权重；加载失败的条目回退到启发式。
        """
        manifest = load_manifest()
        self.detector._entry = resolve("detect", manifest)
        self.detector._model_path = self.detector._entry.path if self.detector._entry else None
        self.detector.available = self.detector._entry is not None
        self.detector._model = None
        self.detector.ready = False

        self.grader._entry = resolve("grade", manifest)
        self.grader._model_path = self.grader._entry.path if self.grader._entry else None
        self.grader.available = self.grader._entry is not None
        self.grader._sess = None
        self.grader.ready = False

        self.segmenter._entry = resolve("segment", manifest)
        self.segmenter._model_path = self.segmenter._entry.path if self.segmenter._entry else None
        self.segmenter.available = self.segmenter._entry is not None
        self.segmenter.ready = False

        self.detector.load()
        self.grader.load()
        logger.info("ai_weights_reloaded", engines=self.engines())
        return self.engines()


ai_service = AIService()
