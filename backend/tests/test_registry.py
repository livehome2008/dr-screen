"""模型注册 / 权重清单 / 数据集校验 / 上线闸门测试（FR-10-04）。

这些测试覆盖的是"从工程骨架到可注册产品"的那道硬门槛：
权重必须显式登记且校验通过，数据集必须无泄漏，模型必须过闸门才能上线。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.registry.dataset import (
    Dataset,
    DatasetError,
    Sample,
    load_all,
    validate_dataset,
)
from app.registry.evaluate import (
    check_gate,
    evaluate_calibration,
    evaluate_detection,
    evaluate_grading,
    expected_calibration_error,
    weighted_kappa,
)
from app.registry.service import RegistrationRequest, register_model, set_status
from app.registry.weights import (
    ManifestError,
    load_manifest,
    manifest_health,
    resolve,
    resolve_all,
)

# ---------------------------------------------------------------- 权重清单


def _write_manifest(tmp_path: Path, payload: dict) -> Path:
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def test_manifest_absent_returns_empty(tmp_path: Path):
    mf = load_manifest(tmp_path / "nope.json")
    assert mf.entries == []
    assert mf.loaded is False
    assert resolve("grade", mf) is None


def test_manifest_invalid_json_raises(tmp_path: Path):
    p = tmp_path / "manifest.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(ManifestError):
        load_manifest(p)


def test_manifest_missing_weights_field_raises(tmp_path: Path):
    p = _write_manifest(tmp_path, {"foo": 1})
    with pytest.raises(ManifestError):
        load_manifest(p)


def test_manifest_invalid_task_raises(tmp_path: Path):
    p = _write_manifest(tmp_path, {"weights": [{"task": "nope", "path": "a.pt"}]})
    with pytest.raises(ManifestError):
        load_manifest(p)


def test_manifest_resolves_relative_path(tmp_path: Path):
    (tmp_path / "w.onnx").write_bytes(b"weights")
    p = _write_manifest(
        tmp_path,
        {"weights": [{"task": "grade", "path": "w.onnx", "version": "v1", "framework": "onnx"}]},
    )
    mf = load_manifest(p)
    entry = mf.for_task("grade")
    assert entry is not None
    assert entry.path == tmp_path / "w.onnx"
    assert entry.exists is True


def test_missing_file_is_not_resolved(tmp_path: Path):
    p = _write_manifest(
        tmp_path,
        {"weights": [{"task": "grade", "path": "missing.onnx", "version": "v1"}]},
    )
    mf = load_manifest(p)
    assert resolve("grade", mf) is None


def test_checksum_mismatch_blocks_resolution(tmp_path: Path):
    """sha256 不匹配 -> 拒绝加载（权重被替换/截断但仍按旧版本上报是审计事故）。"""
    f = tmp_path / "w.onnx"
    f.write_bytes(b"real-weights")
    p = _write_manifest(
        tmp_path,
        {
            "weights": [
                {
                    "task": "grade",
                    "path": "w.onnx",
                    "version": "v1",
                    "sha256": "0" * 64,
                }
            ]
        },
    )
    mf = load_manifest(p)
    assert resolve("grade", mf) is None
    health = manifest_health(mf)
    assert health["entries"][0]["problem"] == "sha256_mismatch"
    assert health["usable_tasks"] == []


def test_checksum_match_resolves(tmp_path: Path):
    import hashlib

    f = tmp_path / "w.onnx"
    f.write_bytes(b"real-weights")
    digest = hashlib.sha256(b"real-weights").hexdigest()
    p = _write_manifest(
        tmp_path,
        {"weights": [{"task": "grade", "path": "w.onnx", "version": "v1", "sha256": digest}]},
    )
    mf = load_manifest(p)
    assert resolve("grade", mf) is not None
    assert manifest_health(mf)["usable_tasks"] == ["grade"]


def test_class_map_parses_both_directions(tmp_path: Path):
    p = _write_manifest(
        tmp_path,
        {
            "weights": [
                {"task": "detect", "path": "d.pt", "class_map": {"0": "MA", "1": "HE"}},
                {"task": "segment", "path": "s.onnx", "class_map": {"NV": 5}},
            ]
        },
    )
    mf = load_manifest(p)
    assert mf.for_task("detect").class_map == {0: "MA", 1: "HE"}
    assert mf.for_task("segment").class_map == {5: "NV"}


def test_last_registered_entry_wins(tmp_path: Path):
    """同任务多版本：清单顺序即优先级，越靠后越新。"""
    p = _write_manifest(
        tmp_path,
        {
            "weights": [
                {"task": "grade", "path": "old.onnx", "version": "v1"},
                {"task": "grade", "path": "new.onnx", "version": "v2"},
            ]
        },
    )
    mf = load_manifest(p)
    assert mf.for_task("grade").version == "v2"


def test_resolve_all_only_returns_usable(tmp_path: Path):
    (tmp_path / "ok.onnx").write_bytes(b"x")
    p = _write_manifest(
        tmp_path,
        {
            "weights": [
                {"task": "grade", "path": "ok.onnx", "version": "v1"},
                {"task": "detect", "path": "gone.pt", "version": "v1"},
            ]
        },
    )
    resolved = resolve_all(load_manifest(p))
    assert set(resolved) == {"grade"}


def test_manifest_health_handles_missing_file(tmp_path: Path):
    """权重文件缺失时，健康度快照不能崩溃（要报 file_missing）。"""
    p = _write_manifest(
        tmp_path,
        {
            "weights": [
                {
                    "task": "grade",
                    "path": "missing.onnx",
                    "version": "v1",
                    "sha256": "a" * 64,
                }
            ]
        },
    )
    mf = load_manifest(p)
    health = manifest_health(mf)
    assert health["usable_tasks"] == []
    assert health["entries"][0]["problem"] == "file_missing"
    assert health["entries"][0]["verified"] is False


# ---------------------------------------------------------------- 引擎就绪度


def test_engine_reports_heuristic_when_runtime_missing(monkeypatch, tmp_path: Path):
    """权重登记了但推理栈没装 -> 引擎必须是 heuristic，不能报真实模型。

    这是"跑起来了"与"跑通了但精度不够"必须可区分的地方。
    """
    from app.ai import service as ai_service_mod

    (tmp_path / "w.onnx").write_bytes(b"w")
    p = _write_manifest(
        tmp_path,
        {"weights": [{"task": "grade", "path": "w.onnx", "version": "v1", "framework": "onnx"}]},
    )
    monkeypatch.setattr(
        ai_service_mod, "resolve", lambda task, mf=None: load_manifest(p).for_task(task)
    )
    monkeypatch.setattr(ai_service_mod, "load_manifest", lambda: load_manifest(p))

    svc = ai_service_mod.AIService()
    svc.grader.load()  # onnxruntime 未安装 -> 加载失败
    engines = svc.engines()

    assert engines["weight_registered"]["grader"] is True
    assert engines["runtime_ready"]["grader"] is False
    assert engines["grader"] == "heuristic"


def test_current_model_version_falls_back_when_runtime_not_ready(monkeypatch, tmp_path: Path):
    """清单有权重但跑不起来 -> model_version 必须是 heuristic-fallback。"""
    from app.ai import service as ai_service_mod
    from app.registry import service as registry_service

    (tmp_path / "w.onnx").write_bytes(b"w")
    p = _write_manifest(
        tmp_path,
        {"weights": [{"task": "grade", "path": "w.onnx", "version": "v1", "framework": "onnx"}]},
    )
    monkeypatch.setattr(
        ai_service_mod, "resolve", lambda task, mf=None: load_manifest(p).for_task(task)
    )
    monkeypatch.setattr(ai_service_mod, "load_manifest", lambda: load_manifest(p))
    monkeypatch.setattr(ai_service_mod.AIService, "load", lambda self: None, raising=True)

    svc = ai_service_mod.AIService()
    svc.grader.ready = False
    monkeypatch.setattr(ai_service_mod, "ai_service", svc)

    assert registry_service.current_model_version(None) == "heuristic-fallback"


# ------------------------------------------------- 输入尺寸来自清单，不硬编码


def test_input_size_read_from_manifest_meta(monkeypatch, tmp_path: Path):
    """输入尺寸必须**从权重清单读**，不能写死在代码里。

    清单里 `meta.imgsz` / `meta.input_size` 登记了什么，
    推理时用的就是什么。之前代码写死 1024、清单登记的值被忽略 ——
    两边不一致时没有任何检查会报错，只会推理出垃圾结果。
    """
    from app.ai import service as ai_service_mod

    (tmp_path / "w.onnx").write_bytes(b"w")
    p = _write_manifest(
        tmp_path,
        {
            "weights": [
                {
                    "task": "grade",
                    "path": "w.onnx",
                    "version": "v1",
                    "framework": "onnx",
                    "meta": {"input_size": 640},
                }
            ]
        },
    )
    monkeypatch.setattr(
        ai_service_mod, "resolve", lambda task, mf=None: load_manifest(p).for_task(task)
    )

    svc = ai_service_mod.AIService()
    assert svc.grader._input_size() == 640


def test_input_size_falls_back_to_default_when_manifest_omits_it(monkeypatch, tmp_path: Path):
    """清单没登记尺寸 -> 回落到默认值，而不是崩。"""
    from app.ai import service as ai_service_mod

    (tmp_path / "w.onnx").write_bytes(b"w")
    p = _write_manifest(
        tmp_path,
        {"weights": [{"task": "grade", "path": "w.onnx", "version": "v1", "framework": "onnx"}]},
    )
    monkeypatch.setattr(
        ai_service_mod, "resolve", lambda task, mf=None: load_manifest(p).for_task(task)
    )

    svc = ai_service_mod.AIService()
    assert svc.grader._input_size() == ai_service_mod.MODEL_INPUT_SIZE


def test_input_size_ignores_invalid_manifest_value(monkeypatch, tmp_path: Path):
    """清单里写了垃圾值（如 0 或非数字）-> 回落默认值，不崩。"""
    from app.ai import service as ai_service_mod

    (tmp_path / "w.onnx").write_bytes(b"w")
    p = _write_manifest(
        tmp_path,
        {
            "weights": [
                {
                    "task": "grade",
                    "path": "w.onnx",
                    "version": "v1",
                    "framework": "onnx",
                    "meta": {"input_size": 0},
                }
            ]
        },
    )
    monkeypatch.setattr(
        ai_service_mod, "resolve", lambda task, mf=None: load_manifest(p).for_task(task)
    )

    svc = ai_service_mod.AIService()
    assert svc.grader._input_size() == ai_service_mod.MODEL_INPUT_SIZE


def test_detector_imgsz_read_from_manifest_meta(monkeypatch, tmp_path: Path):
    """检测模型的 imgsz 也从清单读（`meta.imgsz`，与分级任务的键名不同）。"""
    from app.ai import service as ai_service_mod

    (tmp_path / "w.pt").write_bytes(b"w")
    p = _write_manifest(
        tmp_path,
        {
            "weights": [
                {
                    "task": "detect",
                    "path": "w.pt",
                    "version": "v1",
                    "framework": "ultralytics",
                    "meta": {"imgsz": 1280},
                }
            ]
        },
    )
    monkeypatch.setattr(
        ai_service_mod, "resolve", lambda task, mf=None: load_manifest(p).for_task(task)
    )

    svc = ai_service_mod.AIService()
    assert svc.detector._input_size() == 1280


def test_letterbox_preserves_aspect_ratio():
    """letterbox（等比缩放 + 补边）**不能**变形。

    这是检测模型该用的缩放方式。之前 ONNX 路径里内联写着这段，
    现在抽成公共函数 —— 顺便钉住"不变形"这个性质。
    """
    import numpy as np

    from app.imaging.preprocess import letterbox_for_model

    # 宽 2 倍于高的图（200 宽 x 100 高）
    src = np.full((100, 200, 3), 255, dtype=np.uint8)
    out = letterbox_for_model(src, size=256)

    assert out.shape == (256, 256, 3)
    # 按长边等比缩放 -> 256x128，贴在上方，剩下 128 行是黑边
    assert out[0, 0].sum() == 765  # 内容区
    assert out[200, 0].sum() == 0  # 补边区
    # 若被压扁成 256x256，内容就会铺满整个画布（补边区不会存在）
    assert out[255, 255].sum() == 0


def test_letterbox_handles_tall_images():
    """高于宽的图 -> 补边在右（内容仍贴左上，与原实现一致）。"""
    import numpy as np

    from app.imaging.preprocess import letterbox_for_model

    src = np.full((200, 100, 3), 255, dtype=np.uint8)
    out = letterbox_for_model(src, size=256)

    assert out.shape == (256, 256, 3)
    # 长边是高 -> 缩放后 128x256，右侧补 128 列黑边
    assert out[128, 0].sum() == 765
    assert out[128, 200].sum() == 0


# ---------------------------------------------------------------- 数据集


def _make_dataset(
    tmp_path: Path, samples: list[Sample], splits: dict[str, list[Sample]]
) -> Dataset:
    return Dataset(
        name="ds",
        version="v1",
        root=tmp_path,
        splits=splits,
    )


def _write_labels(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return path


def test_dataset_manifest_absent_returns_empty(tmp_path: Path):
    assert load_all(tmp_path / "missing.json") == {}


def test_dataset_manifest_invalid_raises(tmp_path: Path):
    p = tmp_path / "manifest.json"
    p.write_text("[]", encoding="utf-8")
    with pytest.raises(DatasetError):
        load_all(p)


def test_dataset_load_and_summary(tmp_path: Path):
    p = _write_manifest(
        tmp_path,
        {
            "datasets": [
                {
                    "name": "ds",
                    "version": "v1",
                    "splits": {
                        "train": "labels/train.jsonl",
                        "test": "labels/test.jsonl",
                    },
                }
            ]
        },
    )
    _write_labels(
        tmp_path / "labels" / "train.jsonl",
        [{"image": "a.jpg", "eye": "R", "dr_grade": 0, "patient_id": "p1"}],
    )
    _write_labels(
        tmp_path / "labels" / "test.jsonl",
        [
            {"image": "b.jpg", "eye": "L", "dr_grade": 2, "patient_id": "p2"},
            {"image": "c.jpg", "eye": "L", "dr_grade": 3, "patient_id": "p3"},
        ],
    )
    ds = load_all(p)["ds"]
    summary = ds.summary()
    assert summary["size"] == 3
    assert summary["graded_samples"] == 3
    # train 里 grade=0 不 referable；test 里 2/3 两例 referable
    assert summary["referable_count"] == 2
    assert summary["referable_rate"] == pytest.approx(round(2 / 3, 4))
    assert summary["eye_histogram"] == {"R": 1, "L": 2}


def test_patient_leakage_across_splits_is_error(tmp_path: Path):
    """同一患者跨划分 -> error（训练/验证/测试必须按患者隔离）。"""
    p = _write_manifest(
        tmp_path,
        {"datasets": [{"name": "ds", "splits": {"train": "t.jsonl", "test": "e.jsonl"}}]},
    )
    _write_labels(tmp_path / "t.jsonl", [{"image": "a.jpg", "dr_grade": 0, "patient_id": "pX"}])
    _write_labels(tmp_path / "e.jsonl", [{"image": "b.jpg", "dr_grade": 1, "patient_id": "pX"}])
    ds = load_all(p)["ds"]
    result = validate_dataset(ds, check_files=False)
    assert result.ok is False
    codes = {i.code for i in result.errors}
    assert "split_leakage_patient" in codes


def test_invalid_grade_is_error(tmp_path: Path):
    p = _write_manifest(
        tmp_path,
        {"datasets": [{"name": "ds", "splits": {"train": "t.jsonl", "test": "e.jsonl"}}]},
    )
    _write_labels(tmp_path / "t.jsonl", [{"image": "a.jpg", "dr_grade": 9}])
    _write_labels(tmp_path / "e.jsonl", [{"image": "b.jpg", "dr_grade": 1}])
    ds = load_all(p)["ds"]
    result = validate_dataset(ds, check_files=False)
    codes = {i.code for i in result.errors}
    assert "invalid_grade" in codes


def test_missing_test_split_is_error(tmp_path: Path):
    p = _write_manifest(
        tmp_path,
        {"datasets": [{"name": "ds", "splits": {"train": "t.jsonl"}}]},
    )
    _write_labels(tmp_path / "t.jsonl", [{"image": "a.jpg", "dr_grade": 0}])
    ds = load_all(p)["ds"]
    result = validate_dataset(ds, check_files=False)
    codes = {i.code for i in result.errors}
    assert "missing_test_split" in codes


def test_duplicate_image_content_is_error(tmp_path: Path):
    p = _write_manifest(
        tmp_path,
        {"datasets": [{"name": "ds", "splits": {"train": "t.jsonl", "test": "e.jsonl"}}]},
    )
    _write_labels(tmp_path / "t.jsonl", [{"image": "a.jpg", "dr_grade": 0, "sha256": "ab" * 32}])
    _write_labels(tmp_path / "e.jsonl", [{"image": "b.jpg", "dr_grade": 1, "sha256": "ab" * 32}])
    ds = load_all(p)["ds"]
    result = validate_dataset(ds, check_files=False)
    codes = {i.code for i in result.errors}
    assert "duplicate_image" in codes


# ---------------------------------------------------------------- 指标


def test_weighted_kappa_perfect_agreement():
    assert weighted_kappa([0, 1, 2, 3, 4], [0, 1, 2, 3, 4]) == 1.0


def test_weighted_kappa_none_when_single_class():
    assert weighted_kappa([2, 2, 2], [2, 2, 2]) is None


def test_evaluate_grading_metrics():
    y_true = [0, 1, 2, 3, 4, 2, 1, 0]
    y_pred = [0, 1, 2, 2, 4, 2, 1, 0]
    m = evaluate_grading(y_true, y_pred)
    assert m.n == 8
    assert m.accuracy == pytest.approx(0.875)
    assert m.mae == pytest.approx(0.125)
    assert m.qwk is not None


def test_evaluate_grading_referable_sensitivity():
    # 真实 referable 3 例，模型只认出 2 例 -> 灵敏度 2/3
    y_true = [2, 3, 4, 0, 1]
    y_pred = [2, 3, 0, 0, 1]
    m = evaluate_grading(y_true, y_pred)
    assert m.referable_sensitivity == pytest.approx(round(2 / 3, 4))
    assert m.referable_specificity == pytest.approx(1.0)


def test_evaluate_grading_skips_missing_labels():
    m = evaluate_grading([None, 1, None], [0, 1, 2])
    assert m.n == 1
    assert any("跳过" in n for n in m.notes)


def test_evaluate_grading_empty_is_safe():
    m = evaluate_grading([], [])
    assert m.n == 0
    assert m.qwk is None


def test_expected_calibration_error_perfect():
    assert expected_calibration_error([1.0, 1.0], [True, True]) == pytest.approx(0.0)
    assert expected_calibration_error([1.0, 1.0], [True, False]) > 0


def test_evaluate_calibration_detects_overconfidence():
    calib = evaluate_calibration([0.99, 0.99, 0.99], [2, 2, 2], [2, 2, 0])
    assert calib["gap"] > 0.1
    assert any("过度自信" in n for n in calib["notes"])


def test_evaluate_detection_iou_matching():
    samples = [
        Sample(
            image="a.jpg",
            lesions=[{"type": "HE", "x": 10, "y": 10, "w": 10, "h": 10}],
        )
    ]
    preds = {
        "a.jpg": [
            {"type": "HE", "x": 10, "y": 10, "w": 10, "h": 10},  # 完全重合 -> TP
            {"type": "EX", "x": 100, "y": 100, "w": 10, "h": 10},  # 类型不符 -> FP
        ]
    }
    d = evaluate_detection(samples, preds)
    assert d["tp"] == 1
    assert d["fp"] == 1
    assert d["gt_total"] == 1
    assert d["recall"] == pytest.approx(1.0)


def test_evaluate_detection_counts_miss_as_recall_loss():
    samples = [Sample(image="a.jpg", lesions=[{"type": "HE", "x": 10, "y": 10, "w": 10, "h": 10}])]
    d = evaluate_detection(samples, {"a.jpg": []})
    assert d["tp"] == 0
    assert d["recall"] == 0.0


# ---------------------------------------------------------------- 闸门


def _good_grade_metrics():
    return evaluate_grading([0, 1, 2, 3, 4], [0, 1, 2, 3, 4])


def test_gate_blocks_on_low_qwk():
    grade = evaluate_grading([0, 1, 2, 3, 4], [4, 3, 2, 1, 0])
    gate = check_gate(
        grade=grade,
        calibration={"n": 5, "ece": 0.0},
        dataset_size=1000,
        dataset_valid=True,
    )
    assert gate.passed is False
    assert any("qwk" in b for b in gate.blocking)


def test_gate_blocks_on_missing_dataset():
    gate = check_gate(
        grade=_good_grade_metrics(),
        calibration={"n": 5, "ece": 0.0},
        dataset_size=10,
        dataset_valid=True,
    )
    assert gate.passed is False
    assert any("dataset_size" in b for b in gate.blocking)


def test_gate_blocks_on_high_ece():
    gate = check_gate(
        grade=_good_grade_metrics(),
        calibration={"n": 5, "ece": 0.9},
        dataset_size=5000,
        dataset_valid=True,
    )
    assert gate.passed is False
    assert any("ece" in b for b in gate.blocking)


def test_gate_passes_with_good_metrics():
    gate = check_gate(
        grade=_good_grade_metrics(),
        calibration={"n": 5, "ece": 0.01},
        dataset_size=5000,
        dataset_valid=True,
    )
    assert gate.passed is True
    assert gate.blocking == []


def test_gate_blocks_when_dataset_invalid():
    gate = check_gate(
        grade=_good_grade_metrics(),
        calibration={"n": 5, "ece": 0.01},
        dataset_size=5000,
        dataset_valid=False,
    )
    assert gate.passed is False


# ---------------------------------------------------------------- 注册与状态机


def _make_weight_entry(tmp_path: Path):
    from app.registry.weights import WeightEntry

    f = tmp_path / "w.onnx"
    f.write_bytes(b"w")
    return WeightEntry(
        task="grade",
        name="dr_grade",
        version="v1",
        path=f,
        framework="onnx",
    )


def test_register_then_promote_flow(db_session, tmp_path: Path):
    """注册 -> shadow；promote -> active；闸门未过则拒绝。"""
    from app.models.entities import ModelRegistry

    ds = Dataset(
        name="ds",
        version="v1",
        root=tmp_path,
        splits={
            "train": [Sample(image="a.jpg", dr_grade=0)],
            "test": [Sample(image="b.jpg", dr_grade=1)],
        },
    )
    entry = _make_weight_entry(tmp_path)

    outcome = register_model(
        db_session,
        RegistrationRequest(
            model_name="dr_grade",
            task="grade",
            weight=entry,
            dataset=ds,
            y_true=[0, 1],
            y_pred=[0, 1],
            confidences=[0.9, 0.9],
        ),
    )
    db_session.commit()

    assert outcome.model.status == "shadow"
    assert outcome.gate["passed"] is False  # 数据集太小，过不了闸门

    db_session.refresh(outcome.model)
    row = db_session.query(ModelRegistry).filter_by(model_name="dr_grade").one()
    assert row.status == "shadow"

    # 闸门未过 -> 拒绝上线
    with pytest.raises(ValueError, match="闸门未通过"):
        set_status(
            db_session,
            model_name="dr_grade",
            version="v1",
            task="grade",
            target_status="active",
        )


def test_register_is_idempotent(db_session, tmp_path: Path):
    ds = Dataset(
        name="ds",
        version="v1",
        root=tmp_path,
        splits={
            "train": [Sample(image="a.jpg", dr_grade=0)],
            "test": [Sample(image="b.jpg", dr_grade=1)],
        },
    )
    entry = _make_weight_entry(tmp_path)
    req = RegistrationRequest(
        model_name="dr_grade",
        task="grade",
        weight=entry,
        dataset=ds,
        y_true=[0, 1],
        y_pred=[0, 1],
        confidences=[0.9, 0.9],
    )
    first = register_model(db_session, req)
    db_session.commit()
    second = register_model(db_session, req)
    db_session.commit()
    assert first.model.id == second.model.id
    from app.models.entities import ModelRegistry

    assert db_session.query(ModelRegistry).filter_by(model_name="dr_grade").count() == 1


def test_set_status_rejects_illegal_transition(db_session, tmp_path: Path):
    from app.models.entities import ModelRegistry

    db_session.add(
        ModelRegistry(
            model_name="m",
            version="v1",
            task="grade",
            framework="onnx",
            metrics={"gate": {"passed": True}},
            status="active",
        )
    )
    db_session.commit()
    # active -> active 是幂等的（返回原对象）
    m = set_status(db_session, model_name="m", version="v1", task="grade", target_status="active")
    assert m.status == "active"
    # active -> shadow 是非法迁移
    with pytest.raises(ValueError, match="非法状态迁移"):
        set_status(db_session, model_name="m", version="v1", task="grade", target_status="shadow")


def test_set_status_unknown_model_raises(db_session):
    with pytest.raises(LookupError):
        set_status(
            db_session,
            model_name="nope",
            version="v1",
            task="grade",
            target_status="active",
        )


def test_promote_rechecks_gate_even_if_metrics_edited(db_session, tmp_path: Path):
    """闸门结果缺失 -> 即使 status 字段写着 passed，也不能上线。"""
    from app.models.entities import ModelRegistry

    db_session.add(
        ModelRegistry(
            model_name="m",
            version="v1",
            task="grade",
            framework="onnx",
            metrics={"gate": {"passed": False, "blocking": ["QWK 0.1 低于门槛"]}},
            status="shadow",
        )
    )
    db_session.commit()
    with pytest.raises(ValueError, match="闸门未通过"):
        set_status(
            db_session,
            model_name="m",
            version="v1",
            task="grade",
            target_status="active",
        )
