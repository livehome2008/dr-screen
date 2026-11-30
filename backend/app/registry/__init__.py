"""模型注册与数据集治理（PRD FR-10-04 / §8 下一步建议第 1 项）。

模块划分：
- `weights.py`  权重清单解析、完整性校验、可用性解析
- `dataset.py` 注册数据集清单解析与校验（含划分泄漏检测）
- `evaluate.py` 分级/检测/校准指标与上线闸门判定
- `service.py`  注册到 `model_registry` + 状态迁移 + 审计
- `cli.py`      命令行入口（`python -m app.registry`）
"""

from app.registry.dataset import (
    Dataset,
    DatasetError,
    Sample,
    ValidationResult,
    load_dataset,
    validate_dataset,
)
from app.registry.dataset import (
    load_all as load_datasets,
)
from app.registry.evaluate import (
    GateResult,
    GradeMetrics,
    check_gate,
    evaluate_calibration,
    evaluate_detection,
    evaluate_grading,
    weighted_kappa,
)
from app.registry.service import (
    RegistrationOutcome,
    RegistrationRequest,
    active_model,
    register_model,
    set_status,
)
from app.registry.weights import (
    ManifestError,
    WeightEntry,
    WeightManifest,
    load_manifest,
    resolve,
    resolve_all,
)
from app.registry.weights import (
    manifest_health as weights_health,
)

__all__ = [
    "Dataset",
    "DatasetError",
    "GateResult",
    "GradeMetrics",
    "ManifestError",
    "RegistrationOutcome",
    "RegistrationRequest",
    "Sample",
    "ValidationResult",
    "WeightEntry",
    "WeightManifest",
    "active_model",
    "check_gate",
    "evaluate_calibration",
    "evaluate_detection",
    "evaluate_grading",
    "load_dataset",
    "load_datasets",
    "load_manifest",
    "register_model",
    "resolve",
    "resolve_all",
    "set_status",
    "validate_dataset",
    "weighted_kappa",
    "weights_health",
]
