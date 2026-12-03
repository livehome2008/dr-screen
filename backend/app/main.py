"""FastAPI 应用入口。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.logging import configure_logging, get_logger
from app.core.migrations import ensure_schema
from app.workers.queue import queue

configure_logging()
logger = get_logger(__name__)

#: 后台 worker 实例（应用生命周期内有效）
_worker = None

#: PACS 集成服务实例（应用生命周期内有效）
_dicom_scp = None
_mllp_listener = None

#: 失访预警调度器实例（应用生命周期内有效）
_followup_scheduler = None


def _start_pacs_servers() -> None:
    """启动 DICOM C-STORE SCP 与 HL7 MLLP 监听器。

    ## 默认不启动

    这两个是**长驻网络监听器**，在开发机/单元测试里默认拉起会：
    - 占用固定端口（11112 / 2575），与其他进程冲突
    - 在测试进程里留下后台线程

    所以由 `DR_ENABLE_PACS_SERVERS` 开关控制，默认关。

    ## 启动失败不阻断应用

    端口被占用、pynetdicom 未安装 —— 这些都**不应该**让整个 API 起不来。
    影像接入不可用，但医生端/患者端仍然要能用（急诊场景下
    手工上传影像照样能走完全流程）。

    所以：记录警告，应用照常启动。
    """
    global _dicom_scp, _mllp_listener

    if not settings.enable_pacs_servers:
        logger.info("pacs_servers_disabled")
        return

    # --- DICOM C-STORE SCP ---
    try:
        from app.integration.cfind import build_cfind_handler
        from app.integration.scp import DicomStoreScp
        from app.integration.wiring import build_cstore_business_handler

        # 带业务逻辑的 handler（落盘 -> 挂检查单 -> 触发推理）
        scp = DicomStoreScp(
            handler=build_cstore_business_handler(),
            find_handler=build_cfind_handler(),
        )
        scp.start()
        _dicom_scp = scp
        # 注意：`DicomStoreScp.start()` 内部已经记了一条 `dicom_scp_started`。
        # 这里**不再重复记一遍** —— 重复的启动日志会让运维以为
        # 起了两个实例（多副本部署时排查会走弯路）。
        logger.info(
            "pacs_servers_dicom_ready",
            aet=scp.aet,
            host=scp.host,
            port=scp.port,
        )
    except Exception:
        logger.exception("dicom_scp_start_failed")

    # --- HL7 MLLP 监听器 ---
    try:
        from app.integration.pacs import MllpListener
        from app.integration.wiring import Hl7OrderHandler

        listener = MllpListener(
            Hl7OrderHandler().handle,
            host="0.0.0.0",
            port=settings.hl7_mllp_port,
        )
        listener.start()
        _mllp_listener = listener
        # 同上：`MllpListener.start()` 内部已记过 `mllp_listener_started`。
        logger.info("pacs_servers_mllp_ready", port=settings.hl7_mllp_port)
    except Exception:
        logger.exception("mllp_listener_start_failed")


def _stop_pacs_servers() -> None:
    """停止 PACS 集成服务。"""
    global _dicom_scp, _mllp_listener

    if _mllp_listener is not None:
        try:
            _mllp_listener.stop()
        except Exception:
            logger.exception("mllp_listener_stop_failed")
        _mllp_listener = None

    if _dicom_scp is not None:
        try:
            _dicom_scp.stop()
        except Exception:
            logger.exception("dicom_scp_stop_failed")
        _dicom_scp = None


def _init_db() -> None:
    """确保数据库 schema 就绪。

    schema 由 Alembic 独占管理（`backend/alembic/versions/`）。
    这里**不再**调用 `Base.metadata.create_all` —— 它会静默建出迁移里没有的表，
    让 `autogenerate` 检测不到漂移，迁移基线失真。

    行为由 `DR_AUTO_MIGRATE` 决定：

    - `off`（生产推荐）：只校验，schema 落后则**启动失败**
    - `auto`（默认）：自动升到 head
    - `always`：无条件升级
    """
    result = ensure_schema()
    logger.info("schema_ready", **result)


def _bootstrap_knowledge() -> None:
    """加载知识库到内存索引。

    语料文件是索引基线；数据库里的条目（已复核发布的）按 id 覆盖同 id 的语料条目。
    """
    from app.kb.manifest import corpus_path, load_manifest
    from app.rag.store import load_entries_jsonl

    try:
        manifest = load_manifest()
    except Exception as exc:  # 清单异常不应阻断启动，但要如实记录
        logger.warning("kb_manifest_invalid", error=str(exc))
        manifest = None

    path = corpus_path(manifest) if manifest else settings.kb_root / "entries.jsonl"
    count = load_entries_jsonl(path)
    if count == 0:
        logger.warning("knowledge_empty", path=str(path))
    else:
        logger.info("knowledge_loaded", entries=count, path=str(path))

    # 数据库中已复核发布的条目覆盖语料基线
    try:
        from app.api.v1.endpoints.rag import rebuild_index
        from app.core.db import SessionLocal

        with SessionLocal() as db:
            rebuild_index(db)
    except Exception as exc:
        logger.warning("knowledge_db_overlay_failed", error=str(exc))


@asynccontextmanager
async def lifespan(app: FastAPI):
    _init_db()
    _bootstrap_knowledge()
    from app.ai.service import ai_service

    ai_service.load()
    _start_worker()
    _start_pacs_servers()
    _start_followup_scheduler()
    logger.info(
        "app_started",
        env=settings.env,
        engines=ai_service.engines(),
        kb_version=settings.kb_version,
        queue_backend=queue.name,
    )
    yield
    _stop_followup_scheduler()
    _stop_pacs_servers()
    _stop_worker()
    logger.info("app_stopping")


def _start_worker() -> None:
    """启动后台推理 worker。

    worker 处理 `inference` 类型的任务。Redis 不可用时队列会退到内存
    实现 —— 此时 worker 依然能跑（同进程内），但**多副本部署下各副本
    不共享任务**，这一点在 `/api/v1/tasks/backend` 里如实上报。
    """
    global _worker
    from app.workers.queue import Worker, inference_handler

    _worker = Worker(queue)
    _worker.register("inference", inference_handler())
    _worker.start()
    logger.info("worker_started", backend=queue.name)


def _stop_worker() -> None:
    global _worker
    if _worker is not None:
        _worker.stop()
        _worker = None


def _start_followup_scheduler() -> None:
    """启动失访预警扫描的定时线程（FR-8-06）。

    ## 为什么默认不启动

    与 PACS 服务端同理：长驻定时线程在开发机/单元测试里默认拉起会
    干扰测试（后台线程会写库）。

    ## 启动失败不阻断应用

    随访预警不可用不该让整个 API 起不来 ——
    医生端/患者端仍然要能用。所以：记录警告，应用照常启动。
    """
    global _followup_scheduler

    from app.workers.scheduler import FollowUpScheduler

    sched = FollowUpScheduler()
    if not sched.enabled:
        logger.info("followup_scheduler_disabled")
        return
    try:
        sched.start()
        _followup_scheduler = sched
        logger.info(
            "followup_scheduler_ready",
            interval_seconds=sched.interval_seconds,
            days_before=sched.days_before,
        )
    except Exception:
        logger.exception("followup_scheduler_start_failed")


def _stop_followup_scheduler() -> None:
    global _followup_scheduler
    if _followup_scheduler is not None:
        try:
            _followup_scheduler.stop()
        except Exception:
            logger.exception("followup_scheduler_stop_failed")
        _followup_scheduler = None


app = FastAPI(
    title="糖网智筛 DR-Screen API",
    description=(
        "糖尿病视网膜病变 AI 筛查分级系统后端服务。"
        "本产品输出为辅助意见，诊断结论须由具备执业资质的医师复核签名。"
    ),
    version="0.1.0",
    lifespan=lifespan,
)

#: 允许跨域的前端来源。
#:
#: 从配置读，逗号分隔。**不能用 `*`** —— 配合 allow_credentials=True 时，
#: 任意网站的 JS 都能带着用户凭据调我们的 API。
#: 详见 app/core/config.py::cors_allow_origins 的说明。
CORS_ORIGINS = [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

if "*" in CORS_ORIGINS:
    # 显式警告：这是危险配置，别让它悄悄生效
    logger.warning(
        "cors_wildcard_enabled",
        detail="DR_CORS_ALLOW_ORIGINS 含 '*'，任何站点都能带凭据访问 API —— 生产环境务必改掉",
    )


@app.middleware("http")
async def audit_context(request: Request, call_next):
    t0 = datetime.now(UTC)
    response = await call_next(request)
    duration = (datetime.now(UTC) - t0).total_seconds() * 1000
    response.headers["X-Process-Time-Ms"] = f"{duration:.1f}"
    if request.url.path.startswith(settings.api_prefix):
        logger.info(
            "http_request",
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            duration_ms=round(duration, 1),
        )
    return response


app.include_router(api_router, prefix=settings.api_prefix)


@app.get("/", include_in_schema=False)
def root() -> dict[str, str]:
    return {
        "name": "DR-Screen API",
        "version": "0.1.0",
        "docs": "/docs",
        "disclaimer": "本系统输出为 AI 辅助意见，不构成诊断，最终报告须由医师复核签名。",
    }


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})
