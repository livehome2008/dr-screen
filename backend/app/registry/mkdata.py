"""生成一个**合成**的注册数据集，用于验证注册/闸门/上线链路。

这个数据集不是临床数据 —— 图像是程序生成的合成眼底图，标签是**按标签生成的**
（grade 与画面特征对应）。它存在的唯一目的是：把
"登记数据集 -> 评测 -> 闸门 -> 上线" 这条链路跑通并可复现。

真实使用时**不要**用本脚本生成数据冒充评测集。

用法：
    python -m app.registry.mkdata --out datasets/synthetic --n 200
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

import numpy as np

from app.core.config import settings

#: 分级 -> 病灶构成（数量区间）
GRADE_PROFILE: dict[int, list[tuple[str, int, int]]] = {
    0: [],
    1: [("MA", 3, 10)],
    2: [("MA", 10, 25), ("HE", 5, 18)],
    3: [("HE", 20, 40), ("EX", 8, 22)],
    4: [("HE", 35, 60), ("EX", 15, 30), ("NV", 1, 4)],
}


def _synth_image(rng: random.Random, grade: int, np_rng: np.random.Generator) -> np.ndarray:
    """合成一张"眼底图"。

    刻意贴近真实彩色眼底照的亮度分布（视网膜呈橙红色、瞳孔区偏暗），
    否则 IQA 会把"暗色病灶"判成遮挡、把"圆外黑边"判成欠曝，
    整批图会被质控拦截，评测链路就跑不通了。
    """
    size = 512
    img = np.zeros((size, size, 3), dtype=np.uint8)
    img[:] = (16, 8, 6)

    yy, xx = np.mgrid[0:size, 0:size]
    cx, cy = size // 2, size // 2
    radius = size * 0.44
    disk = (xx - cx) ** 2 + (yy - cy) ** 2 <= radius**2

    # 视网膜底色：橙红色（不是纯黑）—— 真实眼底照的血管背景
    img[disk] = (135, 76, 52)
    # 中心稍亮（后极部反光）
    central = (xx - cx) ** 2 + (yy - cy) ** 2 <= (radius * 0.55) ** 2
    img[central] = (168, 100, 66)

    # 视盘（偏亮黄白）
    disc = (xx - size * 0.35) ** 2 + (yy - size * 0.5) ** 2 <= (size * 0.07) ** 2
    img[disc] = (225, 198, 168)

    for ltype, lo, hi in GRADE_PROFILE.get(grade, []):
        count = rng.randint(lo, hi)
        for _ in range(count):
            angle = rng.uniform(0, 2 * np.pi)
            dist = rng.uniform(0, radius * 0.9)
            px = int(cx + np.cos(angle) * dist)
            py = int(cy + np.sin(angle) * dist)
            size_px = rng.randint(2, 5) if ltype == "MA" else rng.randint(4, 11)
            y0, y1 = max(0, py - size_px), min(size, py + size_px)
            x0, x1 = max(0, px - size_px), min(size, px + size_px)
            if ltype in ("EX", "SE"):
                color = (238, 226, 96)  # 黄色渗出
            elif ltype == "NV":
                color = (196, 44, 42)
            else:
                # 出血/MA：暗红。亮度须高于 IQA 的遮挡阈值(40)，
                # 否则病灶本身会被判成"睫毛/污渍遮挡"，整批图被质控拦截。
                color = (96, 40, 36)
            img[y0:y1, x0:x1] = color

    # 血管：几条从视盘发散的主干
    for _ in range(rng.randint(6, 10)):
        angle = rng.uniform(0, 2 * np.pi)
        length = rng.uniform(radius * 0.4, radius * 0.9)
        for t in np.linspace(0, length, 40):
            bend = 0.12 * np.sin(t / 18.0 + angle)
            px = int(size * 0.35 + np.cos(angle + bend) * t)
            py = int(size * 0.5 + np.sin(angle + bend) * t)
            wdt = rng.randint(1, 3)
            img[max(0, py - wdt) : py + wdt, max(0, px - wdt) : px + wdt] = (108, 48, 42)

    # 逐像素噪声：保证每张图内容唯一（否则校验器会报 duplicate_image）
    noise = np_rng.normal(0, 4, img.shape).astype(np.int16)
    img = np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    return img


def main() -> None:
    parser = argparse.ArgumentParser(description="生成合成注册数据集（仅用于链路验证）")
    parser.add_argument("--out", default=str(settings.dataset_root / "synthetic"))
    parser.add_argument("--n", type=int, default=200, help="总样本数")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--image-size", type=int, default=512)
    args = parser.parse_args()

    import cv2

    rng = random.Random(args.seed)
    np_rng = np.random.default_rng(args.seed)

    out = Path(args.out)
    (out / "images").mkdir(parents=True, exist_ok=True)

    # 分级分布：贴近真实糖网筛查人群（多数为阴性）
    weights = [0.40, 0.20, 0.20, 0.13, 0.07]
    grades = np_rng.choice([0, 1, 2, 3, 4], size=args.n, p=weights)

    # 划分：**按患者隔离** —— 先给每个患者分配划分，再分配样本。
    # 这样同一 patient_id 绝不会跨划分（校验器的 split_leakage_patient 检查会通过）。
    #
    # 患者数**至少为 3** —— 三个划分各需要至少一名患者。
    # 样本数少于 3 个时无法同时满足「患者隔离」和「三划分非空」，
    # 这种情况下退化为单患者（此时校验会如实报 missing_test_split）。
    n_patients = max(3, args.n // 2)
    patient_ids = [f"p{i:05d}" for i in range(n_patients)]

    # 按 60/20/20 划分患者，并**保证每个划分至少一名患者**。
    #
    # 早先这里用的是 `j % 10` 的分桶法，样本量一小
    # （比如 n=12 -> 6 名患者 -> 桶号 0..5 全部落进 train）
    # test 划分就会是空的 —— 而 `validate_dataset` 把
    # 「缺少 test 划分」判为 **error**。
    #
    # 后果很实际：生成的数据集过不了自己的校验器，
    # 那它对「验证注册 -> 评测 -> 闸门 -> 上线」这条链路就毫无用处。
    n_test = max(1, n_patients // 5)
    n_val = max(1, n_patients // 5)
    n_train = max(1, n_patients - n_test - n_val)
    patient_split: dict[str, str] = {}
    for j, pid in enumerate(patient_ids):
        if j < n_train:
            patient_split[pid] = "train"
        elif j < n_train + n_val:
            patient_split[pid] = "val"
        else:
            patient_split[pid] = "test"

    rows = {"train": [], "val": [], "test": []}
    for i in range(args.n):
        grade = int(grades[i])
        pid = patient_ids[i % n_patients]
        split = patient_split[pid]

        rel = f"images/{i:06d}.jpg"
        img = _synth_image(rng, grade, np_rng)
        cv2.imwrite(str(out / rel), img[:, :, ::-1])

        lesions = []
        for ltype, lo, hi in GRADE_PROFILE.get(grade, []):
            for _ in range(rng.randint(lo, hi)):
                lesions.append(
                    {
                        "type": ltype,
                        "x": float(rng.randint(0, args.image_size - 12)),
                        "y": float(rng.randint(0, args.image_size - 12)),
                        "w": float(rng.randint(3, 10)),
                        "h": float(rng.randint(3, 10)),
                    }
                )

        rows[split].append(
            {
                "image": rel,
                "eye": "R" if i % 2 == 0 else "L",
                "dr_grade": grade,
                "dme_level": "suspected_center_involved"
                if grade >= 3 and i % 3 == 0
                else "no_suspicion",
                "lesions": lesions,
                "patient_id": pid,
            }
        )

    for split, items in rows.items():
        path = out / f"{split}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for item in items:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        print(f"{split}: {len(items)} 条 -> {path}")

    print(f"\n数据集根目录: {out}")
    print("下一步：在 datasets/manifest.json 中登记，然后运行")
    print("  python -m app.registry datasets")


if __name__ == "__main__":
    main()
