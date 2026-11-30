"""模型注册 CLI 测试（`app/registry/cli.py`）。

## 为什么 CLI 也值得测

`app/registry/cli.py` 是**运维与医学部实际使用的入口** ——
模型上线、权重体检、数据集评测全靠它。

上一轮它被判定为「0% 覆盖，价值有限」，理由是「薄封装」。
但这个判断有个盲点：CLI 的价值**不在业务逻辑**，
而在**参数解析与失败路径**。

这些恰恰是最容易出错、且**出错时没有业务价值只有运维价值**的地方：

- `promote` 闸门未通过时返回 **1**（不是抛异常）——
  CI 脚本靠这个退出码判断成败
- `register` 在没有登记权重时要**明确报错退出**，
  而不是注册出一个空壳模型
- `evaluate` 在数据集不存在时要报错退出，而不是评测出空指标

这些行为**没有任何业务测试覆盖**，而它们出错时
运维会以为「模型上线成功了」而实际没有。

## 测试策略

**不 mock 推理链路本身** —— 那样测的就只是「我调用了某个函数」。
这里 mock 的是**边界**（数据集加载、pipeline、DB），
被测的是 CLI 自己的决策逻辑：退出码、错误信息、参数传递。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.logging import get_logger
from app.registry.cli import (
    build_parser,
    cmd_datasets,
    cmd_disable,
    cmd_evaluate,
    cmd_promote,
    cmd_register,
    cmd_weights,
    main,
)

# ------------------------------------------------------------------
# 夹具
# ------------------------------------------------------------------


@pytest.fixture()
def fake_dataset(tmp_path: Path):
    """一个**真**的 Dataset 对象（只含样本元数据，不需要真图）。"""
    from app.registry.dataset import Dataset, Sample

    root = tmp_path / "ds"
    root.mkdir(exist_ok=True)
    img = root / "a.jpg"
    img.write_bytes(b"fake")

    samples = [
        Sample(
            image="a.jpg",
            eye="R",
            dr_grade=0,
            lesions=[],
            patient_id="p1",
            split="test",
        ),
        Sample(
            image="a.jpg",
            eye="L",
            dr_grade=3,
            lesions=[{"type": "HE", "x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0}],
            patient_id="p2",
            split="test",
        ),
    ]
    return Dataset(name="ds1", version="v1", root=root, splits={"test": samples})


@pytest.fixture()
def stub_pipeline(monkeypatch, fake_dataset):
    """把 pipeline 换成返回固定结果的假实现。"""
    from app.registry import cli as cli_mod

    class _Result:
        blocked = False
        decision = {"dr_grade": 1, "confidence": 0.9, "lesions": []}

    monkeypatch.setattr(
        cli_mod,
        "_run_inference_on_dataset",
        lambda name: {
            "y_true": [0, 3],
            "y_pred": [1, 3],
            "confidences": [0.9, 0.8],
            "predictions": {},
            "dataset": fake_dataset,
        },
    )
    return fake_dataset


# ------------------------------------------------------------------
# 参数解析
# ------------------------------------------------------------------


class TestParser:
    def test_weights_command(self):
        args = build_parser().parse_args(["weights"])
        assert args.func is cmd_weights

    def test_datasets_command(self):
        args = build_parser().parse_args(["datasets"])
        assert args.func is cmd_datasets

    def test_evaluate_command(self):
        args = build_parser().parse_args(["evaluate", "ds1"])
        assert args.func is cmd_evaluate
        assert args.dataset == "ds1"

    def test_register_command(self):
        args = build_parser().parse_args(["register", "ds1"])
        assert args.func is cmd_register
        assert args.task == "grade"
        assert args.name is None

    def test_register_with_task_and_name(self):
        args = build_parser().parse_args(["register", "ds1", "--task", "detect", "--name", "m1"])
        assert args.task == "detect"
        assert args.name == "m1"

    def test_register_rejects_unknown_task(self):
        """非法 task 必须在**参数解析阶段**就被拒掉。

        不能等到跑推理才报错 —— 那已经浪费了数据集加载与推理时间。
        """
        with pytest.raises(SystemExit):
            build_parser().parse_args(["register", "ds1", "--task", "bogus"])

    def test_promote_command(self):
        args = build_parser().parse_args(["promote", "m1", "v1", "grade"])
        assert args.func is cmd_promote
        assert args.version == "v1"
        assert args.reason is None

    def test_promote_with_reason(self):
        args = build_parser().parse_args(["promote", "m1", "v1", "grade", "--reason", "复核通过"])
        assert args.reason == "复核通过"

    def test_disable_command(self):
        args = build_parser().parse_args(["disable", "m1", "v1", "grade"])
        assert args.func is cmd_disable

    def test_missing_command_exits(self):
        """没有子命令时必须报错退出，不能静默返回 0。"""
        with pytest.raises(SystemExit):
            build_parser().parse_args([])

    def test_missing_required_arg_exits(self):
        """`promote` 缺参数时必须报错退出。"""
        with pytest.raises(SystemExit):
            build_parser().parse_args(["promote", "m1"])


# ------------------------------------------------------------------
# weights / datasets
# ------------------------------------------------------------------


class TestWeightsAndDatasets:
    def test_weights_prints_health(self, monkeypatch, capsys):
        monkeypatch.setattr(
            "app.registry.weights.manifest_health", lambda: {"ok": True, "entries": 2}
        )
        assert cmd_weights(None) == 0
        out = capsys.readouterr().out
        assert json.loads(out)["ok"] is True

    def test_datasets_prints_health(self, monkeypatch, capsys):
        monkeypatch.setattr(
            "app.registry.dataset.manifest_health", lambda: {"ok": False, "count": 0}
        )
        assert cmd_datasets(None) == 0
        assert json.loads(capsys.readouterr().out)["ok"] is False


# ------------------------------------------------------------------
# evaluate
# ------------------------------------------------------------------


class TestEvaluate:
    def test_evaluate_prints_metrics(self, stub_pipeline, monkeypatch, capsys):
        assert cmd_evaluate(_Args(dataset="ds1")) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["dataset"] == "ds1"
        assert "grade_metrics" in out
        assert "calibration" in out

    def test_evaluate_includes_detection_when_lesions_exist(
        self, stub_pipeline, monkeypatch, capsys
    ):
        """数据集带病灶标注时应该**顺带算检测指标**。

        不算的话，检测模型的评测结果里只有分级指标 ——
        看着像「跑通了」，但关键的病灶检出能力根本没评。
        """
        called = {"n": 0}

        def fake_detect(samples, predictions):
            called["n"] += 1
            return {"f1": 0.5}

        monkeypatch.setattr("app.registry.evaluate.evaluate_detection", fake_detect)
        assert cmd_evaluate(_Args(dataset="ds1")) == 0
        out = json.loads(capsys.readouterr().out)
        assert called["n"] == 1
        assert out["detection"] == {"f1": 0.5}

    def test_evaluate_without_lesions_skips_detection(self, stub_pipeline, monkeypatch, capsys):
        """没有病灶标注时 `detection` 为 `None`，**不是**空 dict。

        `None` 与 `{}` 的区别很重要 ——
        `{}` 看着像「评了，结果是 0」，
        `None` 明确表示「这次没评检测」。
        """
        monkeypatch.setattr(
            "app.registry.dataset.Dataset.samples",
            lambda self, *splits: [],
        )
        assert cmd_evaluate(_Args(dataset="ds1")) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["detection"] is None


# ------------------------------------------------------------------
# register
# ------------------------------------------------------------------


class TestRegister:
    def test_register_without_weights_exits(self, monkeypatch):
        """**没有登记权重时必须明确报错退出**。

        不能注册出一个空壳模型 ——
        那样 `models` 列表里会出现一条看似正常、实则不可用的记录。
        """
        monkeypatch.setattr("app.registry.weights.resolve", lambda task: None)
        with pytest.raises(SystemExit) as exc:
            cmd_register(_Args(dataset="ds1", task="grade", name=None))
        assert "权重" in str(exc.value)

    def test_register_creates_shadow_model(self, monkeypatch, stub_pipeline, capsys):
        """注册后状态必须是 `shadow` —— 上线还要过闸门。"""
        from app.registry.weights import WeightEntry

        entry = WeightEntry(
            name="m1",
            version="v1",
            task="grade",
            path=Path("/tmp/m1.pt"),
            framework="torch",
            sha256="a" * 64,
        )
        monkeypatch.setattr("app.registry.weights.resolve", lambda task: entry)

        captured = {}

        def fake_register(db, request, actor_id=None, actor_role=None):
            captured["request"] = request
            captured["actor_role"] = actor_role

            class _Outcome:
                def to_dict(self):
                    return {"model_name": request.model_name, "status": "shadow"}

            return _Outcome()

        monkeypatch.setattr("app.registry.service.register_model", fake_register)
        assert cmd_register(_Args(dataset="ds1", task="grade", name=None)) == 0

        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "shadow"
        assert captured["actor_role"] == "cli"
        # 模型名默认取权重清单里的 name
        assert captured["request"].model_name == "m1"

    def test_register_uses_explicit_name(self, monkeypatch, stub_pipeline, capsys):
        from app.registry.weights import WeightEntry

        entry = WeightEntry(
            name="m1",
            version="v1",
            task="grade",
            path=Path("/tmp/m.pt"),
            framework="torch",
            sha256="b" * 64,
        )
        monkeypatch.setattr("app.registry.weights.resolve", lambda task: entry)

        captured = {}

        def fake_register(db, request, actor_id=None, actor_role=None):
            captured["name"] = request.model_name

            class _Outcome:
                def to_dict(self):
                    return {}

            return _Outcome()

        monkeypatch.setattr("app.registry.service.register_model", fake_register)
        cmd_register(_Args(dataset="ds1", task="grade", name="custom"))
        assert captured["name"] == "custom"


# ------------------------------------------------------------------
# promote / disable
# ------------------------------------------------------------------


class TestPromoteDisable:
    def test_promote_success(self, monkeypatch, capsys):
        """提升成功 -> 退出码 0。"""
        monkeypatch.setattr(
            "app.registry.service.set_status",
            lambda db, **kw: _FakeModel(kw["model_name"], kw["version"], "active"),
        )
        assert cmd_promote(_Args(name="m1", version="v1", task="grade")) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "active"

    def test_promote_gate_failure_returns_1(self, monkeypatch, capsys):
        """**闸门未通过 -> 退出码 1，不能是 0**。

        这是 CLI 与 CI 之间的契约：
        退出码 0 会被当成「上线成功」。
        闸门失败时必须非 0。
        """

        def boom(db, **kw):
            raise ValueError("闸门未通过：QWK 0.51 < 0.60")

        monkeypatch.setattr("app.registry.service.set_status", boom)
        assert cmd_promote(_Args(name="m1", version="v1", task="grade")) == 1
        assert "闸门未通过" in capsys.readouterr().err

    def test_promote_unknown_model_exits(self, monkeypatch):
        """模型不存在 -> SystemExit（带原因）。

        与闸门失败区分开：前者是「操作对象不存在」，
        后者是「操作被拒绝」。两者的退出码语义不同。
        """

        def boom(db, **kw):
            raise LookupError("模型未注册: m1@v1/grade")

        monkeypatch.setattr("app.registry.service.set_status", boom)
        with pytest.raises(SystemExit) as exc:
            cmd_promote(_Args(name="m1", version="v1", task="grade"))
        assert "未注册" in str(exc.value)

    def test_disable_success(self, monkeypatch, capsys):
        monkeypatch.setattr(
            "app.registry.service.set_status",
            lambda db, **kw: _FakeModel(kw["model_name"], kw["version"], "disabled"),
        )
        assert cmd_disable(_Args(name="m1", version="v1", task="grade")) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "disabled"

    def test_disable_gate_failure_exits(self, monkeypatch):
        def boom(db, **kw):
            raise ValueError("不能停用 active 模型")

        monkeypatch.setattr("app.registry.service.set_status", boom)
        with pytest.raises(SystemExit) as exc:
            cmd_disable(_Args(name="m1", version="v1", task="grade"))
        assert "不能停用" in str(exc.value)

    def test_disable_unknown_model_exits(self, monkeypatch):
        def boom(db, **kw):
            raise LookupError("模型未注册")

        monkeypatch.setattr("app.registry.service.set_status", boom)
        with pytest.raises(SystemExit):
            cmd_disable(_Args(name="m1", version="v1", task="grade"))


# ------------------------------------------------------------------
# main()
# ------------------------------------------------------------------


class TestMain:
    def test_main_dispatches(self, monkeypatch, capsys):
        """`main()` 走 `sys.argv` -> `SystemExit(0)`。"""
        monkeypatch.setattr("app.registry.weights.manifest_health", lambda: {"ok": True})
        monkeypatch.setattr("sys.argv", ["app.registry", "weights"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True

    def test_main_propagates_command_exit_code(self, monkeypatch):
        """**命令的退出码必须原样传出**。

        `main()` 里 `raise SystemExit(args.func(args))` ——
        如果这里吞掉了退出码，CI 脚本会认为「上线成功了」。
        """
        monkeypatch.setattr("sys.argv", ["app.registry", "weights"])
        monkeypatch.setattr("app.registry.cli.cmd_weights", lambda _args: 3)
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 3

    def test_stdout_is_pure_json(self, monkeypatch, capsys):
        """**stdout 必须是纯 JSON** —— 日志走 stderr。

        `python -m app.registry weights | jq` 依赖这一点。
        日志混进 stdout 会让 jq 解析失败，
        而报错还指向 jq —— 指不到真正的根因。
        """
        monkeypatch.setattr(
            "app.registry.weights.manifest_health",
            lambda: {"ok": True, "entries": 1},
        )
        logger = get_logger("app.registry.cli.test")
        monkeypatch.setattr("sys.argv", ["app.registry", "weights"])
        with pytest.raises(SystemExit):
            main()
        # 触发一条日志
        logger.info("some_cli_event", x=1)
        captured = capsys.readouterr()
        # stdout 必须是可解析的 JSON
        json.loads(captured.out)
        # 日志必须在 stderr
        assert "some_cli_event" in captured.err


# ------------------------------------------------------------------
# 辅助
# ------------------------------------------------------------------


class _Args:
    """模拟 argparse.Namespace。

    默认值对齐真实 `argparse` 的行为 ——
    `reason` / `name` 都是可选参数，真实 Namespace 里一定存在。
    """

    def __init__(self, **kwargs):
        self.reason = None
        self.name = None
        self.task = "grade"
        self.dataset = "ds1"
        self.version = "v1"
        for k, v in kwargs.items():
            setattr(self, k, v)


class _FakeModel:
    def __init__(self, model_name: str, version: str, status: str):
        self.model_name = model_name
        self.version = version
        self.status = status
