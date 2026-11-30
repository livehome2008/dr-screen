"""初始化脚本：确保 schema、写入种子数据、加载知识库。

用法：
    cd backend && python -m app.seed

schema 由 Alembic 管理 —— 本脚本先执行 `upgrade head`（幂等），
再写入种子数据。
"""

from __future__ import annotations

from sqlalchemy import select

from app.core.db import SessionLocal
from app.core.logging import configure_logging, get_logger
from app.core.migrations import ensure_schema
from app.core.security import hash_password
from app.models.entities import ModelRegistry, Org, User, UserRole

configure_logging()
logger = get_logger(__name__)

ORGS = [
    ("三甲示范医院", "HOSP-001", "hospital"),
    ("城东社区卫生院", "COMM-001", "community"),
    ("区域阅片中心", "READ-001", "reading_center"),
]

USERS = [
    ("admin", "系统管理员", "admin123", UserRole.ADMIN, "HOSP-001"),
    ("ophth", "张眼科", "ophth123", UserRole.OPHTHALMOLOGIST, "HOSP-001"),
    ("ophth2", "李眼科", "ophth123", UserRole.OPHTHALMOLOGIST, "HOSP-001"),
    ("doc", "王全科", "doc123", UserRole.PRIMARY_DOCTOR, "COMM-001"),
    ("tech", "赵技师", "tech123", UserRole.TECHNICIAN, "COMM-001"),
    ("qc", "陈质控", "qc123", UserRole.QC_MANAGER, "HOSP-001"),
    ("reader", "吴阅片", "reader123", UserRole.READING_CENTER_DOCTOR, "READ-001"),
    ("keeper", "知识管理员", "keeper123", UserRole.MEDICAL_KEEPER, "HOSP-001"),
]

MODELS = [
    ("bge-m3", "v1", "embed", "sentence-transformers", {}),
    ("bge-reranker-v2-m3", "v1", "rerank", "sentence-transformers", {}),
    ("qwen2.5-32b-instruct", "v1", "llm", "vllm", {}),
]

#: 无权重时登记的回退实现。
#:
#: **状态必须是 shadow，不能是 active** —— 这些条目没有任何注册数据集上的评测指标，
#: 一旦标为 active，`current_model_version()` 就会把它当成真实模型上报，
#: 审计追溯（FR-10-04）随之失真。这里显式记录"回退实现、无评测指标"，
#: 让"跑起来了"和"跑通了但精度不够"这两件事在数据上可区分。
#:
#: 真实权重用 `python -m app.registry register <dataset> --task grade` 注册，
#: 通过闸门后再 `promote` 为 active。
FALLBACK_MODELS = [
    ("dr_grade", "heuristic-fallback", "grade", "deterministic"),
    ("dr_detector", "heuristic-fallback", "detect", "deterministic"),
    ("dr_segmenter", "heuristic-fallback", "segment", "deterministic"),
]


def main() -> None:
    # schema 由 Alembic 管理 —— 幂等地升到 head（已是 head 时不做任何事）
    result = ensure_schema(auto="always")
    logger.info("schema_ready", **result)

    with SessionLocal() as db:
        org_map: dict[str, Org] = {}
        for name, code, otype in ORGS:
            org = db.execute(select(Org).where(Org.code == code)).scalar_one_or_none()
            if not org:
                org = Org(name=name, code=code, org_type=otype)
                db.add(org)
                db.flush()
            org_map[code] = org

        for username, full_name, pwd, role, org_code in USERS:
            user = db.execute(select(User).where(User.username == username)).scalar_one_or_none()
            if not user:
                user = User(
                    username=username,
                    full_name=full_name,
                    hashed_password=hash_password(pwd),
                    role=role,
                    org_id=org_map[org_code].id,
                    must_2fa=role in (UserRole.ADMIN,),
                )
                db.add(user)
                logger.info("user_created", username=username, role=role.value)

        for name, version, task, framework, metrics in MODELS:
            exists = db.execute(
                select(ModelRegistry).where(
                    ModelRegistry.model_name == name,
                    ModelRegistry.version == version,
                    ModelRegistry.task == task,
                )
            ).scalar_one_or_none()
            if not exists:
                db.add(
                    ModelRegistry(
                        model_name=name,
                        version=version,
                        task=task,
                        framework=framework,
                        metrics=metrics,
                        status="active",
                    )
                )

        # 回退实现：登记为 shadow，并明确标注"无评测指标"
        for name, version, task, framework in FALLBACK_MODELS:
            exists = db.execute(
                select(ModelRegistry).where(
                    ModelRegistry.model_name == name,
                    ModelRegistry.version == version,
                    ModelRegistry.task == task,
                )
            ).scalar_one_or_none()
            if not exists:
                db.add(
                    ModelRegistry(
                        model_name=name,
                        version=version,
                        task=task,
                        framework=framework,
                        weight_uri=None,
                        metrics={
                            "engine": "heuristic",
                            "evaluated": False,
                            "note": (
                                "确定性回退实现，未在注册数据集上评测。"
                                "不具备临床精度，不可用于真实筛查。"
                                "真实权重请用 `python -m app.registry register <dataset>` 注册。"
                            ),
                        },
                        status="shadow",
                    )
                )

        db.commit()

    logger.info(
        "seed_done",
        users=len(USERS),
        orgs=len(ORGS),
        models=len(MODELS) + len(FALLBACK_MODELS),
    )
    print("Seed 完成。默认账号：")
    for username, full_name, pwd, role, _ in USERS:
        print(f"  {username:10s} / {pwd:10s} / {role.value:22s} / {full_name}")
    print()
    print("模型登记状态：")
    print("  回退实现（heuristic-fallback）已登记为 shadow —— 未评测，禁止上线。")
    print("  注册真实权重：python -m app.registry register <dataset> --task grade")
    print("  通过闸门后上线：python -m app.registry promote <name> <version> grade")


if __name__ == "__main__":
    main()
