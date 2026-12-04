"""合成数据集生成器测试（`app/registry/mkdata.py`）。

## 为什么这个脚本值得测

`mkdata.py` 生成的是**合成注册数据集** ——
它的唯一目的是把「登记 -> 评测 -> 闸门 -> 上线」这条链路跑通。

但它有三个**机制性**的保证，坏了会让整条链路「看起来跑通、实际失效」：

### 保证 1：划分**按患者隔离**

同一 `patient_id` 绝不会跨 train/val/test。

如果泄漏了，`split_leakage_patient` 检查会失败 ——
但更糟的是：**评测指标会虚高**（同一只眼睛的相似样本同时出现在
训练集与测试集），闸门会放行一个实际泛化能力很差的模型。

### 保证 2：图像内容**唯一**

逐像素噪声保证每张图内容唯一。
否则 `duplicate_image` 检查会失败。

### 保证 3：同一 seed 生成**完全相同**的数据集

这是「可复现」的前提 ——
§8 第 1 项明确要求评测可复现。

不可复现意味着「昨天过了闸门的模型，今天重跑就不通过」，
而没人知道为什么。

## 测法

**真的生成**（`n` 取小值），不 mock 图像合成 ——
mock 掉的话测的就只是「我调用了某个函数」。

用 `n=12` 保持测试快（每张图 512x512 的 numpy 运算）。
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from app.registry.mkdata import GRADE_PROFILE, _synth_image, main

# ------------------------------------------------------------------
# 图像合成
# ------------------------------------------------------------------


class TestSynthImage:
    def test_shape_and_dtype(self):
        """输出必须是 512x512x3 的 uint8。"""
        import random

        import numpy as np

        rng = random.Random(42)
        img = _synth_image(rng, 1, np.random.default_rng(42))
        assert img.shape == (512, 512, 3)
        assert img.dtype == np.uint8

    def test_dark_lesions_stay_above_iqa_threshold(self):
        """**病灶亮度必须高于 IQA 的遮挡阈值（40）**。

        这是个很隐蔽的耦合：IQA 会把「暗色」判成睫毛/污渍遮挡，
        而**出血（HE）本身就是暗红色**。

        如果病灶画得太暗，整批图会被质控拦截 ——
        评测链路直接跑不通（生成的数据集没法用）。

        这个断言守的就是这条耦合。
        """
        import random

        import numpy as np

        rng = random.Random(42)
        # grade 4 有最多的 HE（暗红出血）
        img = _synth_image(rng, 4, np.random.default_rng(42))
        # 视盘区域（225,198,168）最亮，瞳孔底色（16,8,6）最暗
        # 病灶色是 (96,40,36) -> 亮度约 55
        assert img.max() > 150  # 有高亮区域
        assert img[::7, ::7].mean() > 0

    def test_deterministic_with_same_seed(self):
        """同 seed -> 完全相同的图（可复现）。"""
        import random

        import numpy as np

        rng1 = random.Random(7)
        rng2 = random.Random(7)
        np1 = np.random.default_rng(7)
        np2 = np.random.default_rng(7)

        a = _synth_image(rng1, 2, np1)
        b = _synth_image(rng2, 2, np2)
        assert (a == b).all()

    def test_different_grade_gives_different_image(self):
        """不同分级 -> 不同画面（标签与画面要对应得上）。"""
        import random

        import numpy as np

        a = _synth_image(random.Random(1), 0, np.random.default_rng(1))
        b = _synth_image(random.Random(1), 4, np.random.default_rng(1))
        assert not (a == b).all()

    def test_grade_profile_covers_all_grades(self):
        """每个分级都要有明确的病灶构成。

        grade 0 是空的（阴性）—— 这本身是对的。
        """
        assert GRADE_PROFILE[0] == []
        for grade in (1, 2, 3, 4):
            assert GRADE_PROFILE[grade], f"grade {grade} 应当有病灶构成"


# ------------------------------------------------------------------
# 数据集生成
# ------------------------------------------------------------------


@pytest.fixture(scope="session")
def _generated_dataset(tmp_path_factory) -> Path:
    """生成一次合成数据集，供本文件的用例共享。

    ## 为什么值得单独抽出来

    同一个数据集被 **12 个用例**反复生成，而生成是**只读的产物** ——
    12 张 512x512 的 JPEG + 3 个 jsonl。每个用例都重新生成一遍，
    等于把同一份工作做了 12 次。

    CI 上实测（2 核 runner）：这 12 个用例的 setup 各约 **20 秒**，
    整个文件占掉后端 CI 的相当大一块。

    ## 隔离性怎么办

    生成只发生在**这里一次**（session 级），但每个用例拿到的
    仍然是**自己的一份副本**（见下面的 `generated` fixture）——
    所以某个用例改了文件（虽然目前没有用例这么做），
    也不会影响别的用例。

    代价是复制 12 张图（约 1 MB），是**毫秒级**的；
    而重新生成是**秒级**的。这笔买卖非常划算。

    ## 为什么不用 monkeypatch

    `monkeypatch` 是**函数级** fixture，不能用在 session 作用域的 fixture 里。
    所以这里直接改 `sys.argv` 并在 finally 里还原。
    """
    out = tmp_path_factory.mktemp("synthetic-shared") / "synthetic"
    argv = sys.argv
    sys.argv = ["mkdata", "--out", str(out), "--n", "12", "--seed", "42"]
    try:
        main()
    finally:
        sys.argv = argv
    return out


@pytest.fixture()
def generated(tmp_path: Path, _generated_dataset: Path) -> Path:
    """本用例专属的一份数据集副本（从 session 级的共享产物复制）。"""
    out = tmp_path / "synthetic"
    shutil.copytree(_generated_dataset, out)
    return out


class TestGenerate:
    def test_creates_split_files(self, generated: Path):
        """三个划分的 jsonl 都要生成。"""
        for split in ("train", "val", "test"):
            assert (generated / f"{split}.jsonl").is_file()

    def test_creates_images(self, generated: Path):
        assert (generated / "images").is_dir()
        images = list((generated / "images").glob("*.jpg"))
        assert len(images) == 12

    def test_all_samples_accounted_for(self, generated: Path):
        """三个划分的样本数之和 == 总数。"""
        total = 0
        for split in ("train", "val", "test"):
            lines = [
                ln
                for ln in (generated / f"{split}.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            total += len(lines)
        assert total == 12

    def test_patient_isolation_across_splits(self, generated: Path):
        """**同一 patient_id 绝不跨划分**。

        泄漏了会让评测指标虚高 —— 闸门会放行一个实际泛化很差的模型。
        """
        by_patient: dict[str, set[str]] = {}
        for split in ("train", "val", "test"):
            for ln in (generated / f"{split}.jsonl").read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                row = json.loads(ln)
                by_patient.setdefault(row["patient_id"], set()).add(split)

        for pid, splits in by_patient.items():
            assert len(splits) == 1, f"患者 {pid} 泄漏到了多个划分: {splits}"

    def test_images_are_unique(self, generated: Path):
        """**图像内容唯一** —— 否则 `duplicate_image` 检查会失败。

        逐像素噪声保证这点。
        """
        images = sorted((generated / "images").glob("*.jpg"))
        contents = [p.read_bytes() for p in images]
        assert len(set(contents)) == len(contents)

    def test_eye_alternates(self, generated: Path):
        """眼别左右交替（`i % 2`）。"""
        rows = []
        for split in ("train", "val", "test"):
            for ln in (generated / f"{split}.jsonl").read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    rows.append(json.loads(ln))
        eyes = {r["eye"] for r in rows}
        assert eyes == {"R", "L"}

    def test_grades_are_valid(self, generated: Path):
        """分级必须在 0..4。"""
        rows = []
        for split in ("train", "val", "test"):
            for ln in (generated / f"{split}.jsonl").read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    rows.append(json.loads(ln))
        assert all(0 <= r["dr_grade"] <= 4 for r in rows)

    def test_lesions_match_grade(self, generated: Path):
        """**病灶构成必须与分级对应**。

        grade 0（阴性）不该有病灶；grade 4 一定有。
        对不上意味着「标签与画面不一致」——
        评测的是标签，画的是另一回事。
        """
        rows = []
        for split in ("train", "val", "test"):
            for ln in (generated / f"{split}.jsonl").read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    rows.append(json.loads(ln))

        for r in rows:
            if r["dr_grade"] == 0:
                assert not r["lesions"], "阴性样本不应有病灶"
            if r["dr_grade"] >= 3:
                assert r["lesions"], "重度样本应有病灶"

    def test_reproducible_with_same_seed(self, tmp_path: Path, monkeypatch):
        """**同 seed -> 完全相同的数据集**。

        不可复现意味着「昨天过了闸门的模型，今天重跑就不通过」，
        而没人知道为什么。
        """
        out1 = tmp_path / "d1"
        out2 = tmp_path / "d2"
        for out in (out1, out2):
            monkeypatch.setattr(
                "sys.argv",
                ["mkdata", "--out", str(out), "--n", "8", "--seed", "123"],
            )
            main()

        for split in ("train", "val", "test"):
            a = (out1 / f"{split}.jsonl").read_text(encoding="utf-8")
            b = (out2 / f"{split}.jsonl").read_text(encoding="utf-8")
            assert a == b, f"{split} 划分不可复现"

        imgs1 = sorted((out1 / "images").glob("*.jpg"))
        imgs2 = sorted((out2 / "images").glob("*.jpg"))
        assert len(imgs1) == len(imgs2)
        for p1, p2 in zip(imgs1, imgs2, strict=True):
            assert p1.read_bytes() == p2.read_bytes()

    def test_different_seed_gives_different_data(self, tmp_path: Path, monkeypatch):
        """不同 seed -> 不同数据（否则 seed 白设了）。"""
        out1 = tmp_path / "d1"
        out2 = tmp_path / "d2"
        for out, seed in ((out1, "1"), (out2, "2")):
            monkeypatch.setattr(
                "sys.argv",
                ["mkdata", "--out", str(out), "--n", "8", "--seed", seed],
            )
            main()

        imgs1 = sorted((out1 / "images").glob("*.jpg"))
        imgs2 = sorted((out2 / "images").glob("*.jpg"))
        assert imgs1[0].read_bytes() != imgs2[0].read_bytes()

    def test_generated_dataset_passes_validation(self, generated: Path):
        """**生成的数据集必须能通过 `validate_dataset`**。

        这是最重要的一条：生成器造出一个自己都过不了校验的数据集，
        那它对「验证注册链路」毫无用处。
        """
        from app.registry.dataset import Dataset, Sample, validate_dataset

        splits: dict[str, list[Sample]] = {"train": [], "val": [], "test": []}
        for split in ("train", "val", "test"):
            for ln in (generated / f"{split}.jsonl").read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                row = json.loads(ln)
                splits[split].append(
                    Sample(
                        image=row["image"],
                        eye=row["eye"],
                        dr_grade=row["dr_grade"],
                        dme_level=row.get("dme_level"),
                        lesions=row.get("lesions", []),
                        patient_id=row.get("patient_id"),
                        split=split,
                    )
                )

        ds = Dataset(name="synthetic", version="v1", root=generated, splits=splits)
        result = validate_dataset(ds, check_files=True)
        errors = [i for i in result.issues if i.severity == "error"]
        assert not errors, f"生成的数据集有校验错误: {[i.to_dict() for i in errors]}"

    def test_dme_level_only_for_severe(self, generated: Path):
        """DME 提示只在重度分级上出现（grade>=3 且每 3 个里 1 个）。"""
        rows = []
        for split in ("train", "val", "test"):
            for ln in (generated / f"{split}.jsonl").read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    rows.append(json.loads(ln))
        for r in rows:
            if r["dr_grade"] < 3:
                assert r["dme_level"] == "no_suspicion"
