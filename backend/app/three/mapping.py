"""2D 眼底照 → 3D 球面映射（PRD §18.5）。

技术要点：
1. 投影模型：简化球面投影，贴片顶点按 z = -√(R²-x²-y²) 弯曲
2. 锚点配准：以视盘中心与黄斑中心两锚点做相似变换（平移+旋转+缩放）
3. 畸变必须声明：周边区存在 10%-15% 面积拉伸；**禁止输出测量数值**
4. 病灶映射：2D 包围盒中心 → 球面坐标 (u, v) → 3D 位置
5. 超广角（V2）不适用

合规：本模块**不产生任何诊断结论**，输出仅用于可视化呈现（FR-12-08）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

#: 眼球半径（归一化单位，仅用于渲染，不对应真实毫米）
DEFAULT_RADIUS = 1.0

#: 锚点配准的最大缩放/旋转偏差容忍
MAX_SCALE_DEV = 0.25
MAX_ROTATION_DEV_DEG = 15.0


@dataclass
class SpherePoint:
    """球面上的一个点（归一化坐标，非测量值）。"""

    x: float
    y: float
    z: float
    u: float
    v: float
    radius: float = DEFAULT_RADIUS

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": [round(self.x, 5), round(self.y, 5), round(self.z, 5)],
            "uv": [round(self.u, 5), round(self.v, 5)],
        }


@dataclass
class MapResult:
    points: list[dict[str, Any]] = field(default_factory=list)
    alignment: dict[str, Any] = field(default_factory=dict)
    distortion_note: str = ""
    compliance_note: str = "示意可视化，不用于诊断与测量"

    def to_dict(self) -> dict[str, Any]:
        return {
            "points": self.points,
            "alignment": self.alignment,
            "distortion_note": self.distortion_note,
            "compliance_note": self.compliance_note,
        }


def project_to_sphere(u: float, v: float, *, radius: float = DEFAULT_RADIUS) -> SpherePoint:
    """简化球面投影：z = -√(R²-x²-y²)。

    u, v 为贴片 UV 坐标（0~1），映射到 x ∈ [-R, R]。
    """
    x = (u - 0.5) * 2.0 * radius
    y = (0.5 - v) * 2.0 * radius
    inner = radius**2 - x**2 - y**2
    z = -math.sqrt(inner) if inner > 0 else -1e-6
    return SpherePoint(x=x, y=y, z=z, u=u, v=v, radius=radius)


def compute_similarity_transform(
    disk_center: tuple[float, float],
    macula_center: tuple[float, float],
    image_size: tuple[int, int],
) -> dict[str, Any]:
    """以视盘与黄斑为两锚点，求相似变换（平移 + 旋转 + 缩放）。

    用于消除个体解剖差异带来的位置偏差。返回值仅用于渲染对齐。
    """
    width, height = image_size
    dx = macula_center[0] - disk_center[0]
    dy = macula_center[1] - disk_center[1]
    distance = math.hypot(dx, dy)
    nominal = 0.25 * min(width, height)  # 期望黄斑-视盘距离（视盘直径的 2.5 倍近似）
    scale = nominal / distance if distance > 1e-6 else 1.0
    rotation_deg = math.degrees(math.atan2(dy, dx))
    deviation = {
        "scale_deviation": abs(scale - 1.0),
        "rotation_deviation_deg": abs(rotation_deg),
    }
    reliable = (
        deviation["scale_deviation"] <= MAX_SCALE_DEV
        and deviation["rotation_deviation_deg"] <= MAX_ROTATION_DEV_DEG
    )
    return {
        "disk_center": list(disk_center),
        "macula_center": list(macula_center),
        "anchor_distance_px": round(distance, 2),
        "scale": round(scale, 5),
        "rotation_deg": round(rotation_deg, 3),
        "deviation": {k: round(v, 4) for k, v in deviation.items()},
        "reliable": reliable,
    }


def map_lesions_to_sphere(
    lesions: list[dict[str, Any]],
    *,
    image_size: tuple[int, int],
    disk_center: tuple[float, float] | None = None,
    macula_center: tuple[float, float] | None = None,
    radius: float = DEFAULT_RADIUS,
) -> MapResult:
    """把 2D 病灶坐标映射到 3D 球面（FR-12-02）。

    同一病灶在 2D/3D 双向点击互认由前端按 lesion id 匹配实现。
    """
    width, height = image_size
    alignment: dict[str, Any] = {}
    if disk_center and macula_center:
        alignment = compute_similarity_transform(disk_center, macula_center, image_size)

    points: list[dict[str, Any]] = []
    for les in lesions:
        cx = float(les.get("x", 0)) + float(les.get("w", 0)) / 2
        cy = float(les.get("y", 0)) + float(les.get("h", 0)) / 2
        u = max(0.0, min(1.0, cx / width if width else 0.5))
        v = max(0.0, min(1.0, cy / height if height else 0.5))
        sp = project_to_sphere(u, v, radius=radius)
        points.append(
            {
                "lesion_id": les.get("id") or f"{les.get('type')}-{len(points)}",
                "type": les.get("type"),
                "quadrant": les.get("quadrant"),
                "near_macula": bool(les.get("near_macula")),
                **sp.to_dict(),
            }
        )

    return MapResult(
        points=points,
        alignment=alignment,
        distortion_note=(
            "从 2D 到球面的映射在周边区存在约 10%-15% 的面积拉伸，"
            "眼轴长度取人群均值而非个体值，因此 3D 视图仅作位置示意，不显示任何测量数值。"
        ),
    )


def generate_demo_lesions(grade: int) -> list[dict[str, Any]]:
    """按 ICDR 分级程序化生成典型病灶分布（FR-12-03 示意模式）。

    为**程序化示意数据**，非患者真实影像，带"示意"水印。
    """
    import random

    rng = random.Random(20260000 + grade)
    base = {0: 0, 1: 8, 2: 26, 3: 60, 4: 95}[max(0, min(4, grade))]
    lesions: list[dict[str, Any]] = []
    for i in range(base):
        r = rng.random()
        if grade >= 2 and r < 0.18:
            ltype = "EX"
        elif grade >= 3 and r < 0.42:
            ltype = "HE"
        elif grade >= 1 and r < 0.62:
            ltype = "MA"
        elif grade >= 3 and r < 0.74:
            ltype = "SE"
        elif grade >= 3 and r < 0.82:
            ltype = "IRMA"
        elif grade >= 4 and r < 0.9:
            ltype = "NV"
        else:
            ltype = "HE" if grade >= 2 else "MA"
        size = rng.uniform(6, 26) if ltype in ("HE", "EX") else rng.uniform(3, 8)
        x = rng.uniform(60, 940)
        y = rng.uniform(60, 940)
        lesions.append(
            {
                "id": f"demo-{grade}-{i}",
                "type": ltype,
                "x": x,
                "y": y,
                "w": size,
                "h": size,
                "area_px": size * size,
                "confidence": rng.uniform(0.55, 0.95),
                "quadrant": "unknown",
                "near_macula": rng.random() < 0.2,
                "demo": True,
            }
        )
    return lesions


def demo_scene(grade: int) -> dict[str, Any]:
    """生成 5 级示意演示场景（FR-12-03）。"""
    lesions = generate_demo_lesions(grade)
    mapping = map_lesions_to_sphere(
        lesions,
        image_size=(1000, 1000),
        disk_center=(250, 500),
        macula_center=(500, 500),
    )
    return {
        "grade": grade,
        "is_demo": True,
        "watermark": "示意演示数据 · 非真实病例",
        "lesions": lesions,
        "sphere": mapping.to_dict(),
    }
