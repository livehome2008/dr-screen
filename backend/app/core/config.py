"""全局配置。

设计原则：所有路径/连接串/模型权重均可通过环境变量覆盖，保证同一份代码能在
本地 macOS 开发机、AutoDL GPU 机器、医院私有化服务器上直接运行。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # backend/
PROJECT_ROOT = BACKEND_ROOT.parent  # 仓库根目录


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env"),
        env_prefix="DR_",
        extra="ignore",
    )

    # ---------- 基础 ----------
    app_name: str = "DR-Screen"
    env: Literal["local", "docker", "autodl", "hospital"] = "local"
    debug: bool = True
    api_prefix: str = "/api/v1"
    timezone: str = "Asia/Shanghai"

    # ---------- 存储 ----------
    # 默认使用 SQLite，本地零依赖；AutoDL/医院环境通过 DR_DATABASE_URL 切 PostgreSQL
    database_url: str = Field(default_factory=lambda: f"sqlite:///{BACKEND_ROOT / 'drscreen.db'}")
    redis_url: str = "redis://127.0.0.1:6379/0"
    # Redis 队列的 key 命名空间。开发/测试/生产各用各的前缀，
    # 共用一个 Redis 实例时互不干扰；集成测试也用它隔离。
    queue_namespace: str = "dr"

    # ---------- 数据库迁移 ----------
    # schema 由 Alembic 独占管理（backend/alembic/versions/）。
    #   off    —— 启动时只校验 schema 是否为 head，落后则**启动失败**（生产推荐）
    #   auto   —— 启动时自动 `alembic upgrade head`（本地/单机友好）
    #   always —— 无条件升级（容器 entrypoint 的迁移步骤用）
    # 生产多副本部署应设为 off，由运维/CI 显式执行 `alembic upgrade head`，
    # 避免多个副本同时启动争抢 DDL 锁。
    auto_migrate: Literal["off", "auto", "always"] = "auto"

    # 影像/报告对象存储根目录（生产环境换成 MinIO/S3）
    storage_root: Path = Field(default_factory=lambda: PROJECT_ROOT / "data")
    image_dir: str = "images"
    export_dir: str = "exports"
    upload_max_mb: int = 64

    # ---------- 安全 ----------
    secret_key: str = "CHANGE-ME-IN-PRODUCTION-32-bytes-minimum-secret"
    access_token_expire_minutes: int = 60 * 8
    audit_retention_years: int = 3
    #
    # bcrypt 工作因子（cost）。
    #
    # 12 是 passlib 的默认值，也是**生产该用的值**：
    # 一次哈希约 0.25 秒，能把暴力破解的成本抬高两个数量级。
    #
    # 但 CI 上每次哈希都要 0.25 秒以上（2 核 runner 更慢），
    # 而**测试套件要跑 57 次**（31 次 hash + 26 次 verify）——
    # 光这一项就要在 CI 上烧掉好几分钟。
    #
    # 所以把它做成配置：测试环境通过环境变量调低，
    # 生产保持默认 12。**绝不能**把生产也调低 ——
    # 工作因子是密码哈希强度的唯一来源。
    bcrypt_rounds: int = 12
    #
    # 注：原先这里有个 `patient_namespace_isolated: bool = True`，
    # 注释写着「患者侧命名空间物理隔离（合规硬要求）」——
    # 但它**从来没有被任何代码读过**，是个死开关，
    # 而「物理隔离」的说法本身也不准确。
    #
    # 患者侧的实际隔离机制是（两道都强制，与配置无关）：
    #   1. `access_level` 过滤 —— `KnowledgeIndex._filter` 只放行
    #      `access_level in {"patient"}` 的条目（患者侧检索时传 "patient"）
    #   2. 域限定 —— 患者侧问答固定只检索患教域 K7（见 `rag/service.py::ask`）
    # 另外患者数据经 `patient/reports/{token}` 凭一次性令牌访问，
    # 令牌验签用 HMAC-SHA256，且错误/过期统一返回 404 防探测。
    #
    # 删掉这个死开关是为了不让运维误以为「关掉它会放宽隔离」——
    # 实际上它开关与否行为完全一样。

    # ---------- AI 能力层 ----------
    # 无 GPU / 无模型权重时自动降级为确定性启发式实现，功能不缺失
    device: Literal["auto", "cpu", "cuda"] = "auto"
    model_dir: Path = Field(default_factory=lambda: PROJECT_ROOT / "models")
    enable_deep_models: bool = True

    # 权重清单：登记每个权重文件的相对路径、sha256、框架与类别映射。
    # 缺失时全部走启发式回退（engines() 如实反映）。
    weights_manifest: Path = Field(
        default_factory=lambda: PROJECT_ROOT / "models" / "manifest.json"
    )
    # 权重文件完整性校验开关；生产环境应保持开启
    verify_weight_checksum: bool = True

    # ---------- 注册数据集 ----------
    # 注册数据集根目录（含 splits 与 labels）
    dataset_root: Path = Field(default_factory=lambda: PROJECT_ROOT / "datasets")
    # 数据集清单：登记数据集的名称、版本、划分与标签路径
    dataset_manifest: Path = Field(
        default_factory=lambda: PROJECT_ROOT / "datasets" / "manifest.json"
    )

    # ---------- 上线闸门（promotion gate）----------
    # 只有全部满足才允许把模型从 shadow 提升为 active（FR-10-04）
    gate_min_qwk: float = 0.75
    gate_min_referable_sensitivity: float = 0.85
    gate_min_specificity: float = 0.85
    gate_max_ece: float = 0.15
    gate_min_dataset_size: int = 1000

    iqa_threshold_reject: float = 0.35
    iqa_threshold_warn: float = 0.65
    confidence_threshold_low: float = 0.60

    # ---------- RAG ----------
    kb_root: Path = Field(default_factory=lambda: PROJECT_ROOT / "knowledge")
    kb_version: str = "KB-20261129-1"
    embedding_model: str = "BAAI/bge-m3"
    reranker_model: str = "BAAI/bge-reranker-v2-m3"
    vector_top_k: int = 50
    rerank_top_k: int = 8
    llm_model: str = "Qwen/Qwen2.5-32B-Instruct"
    llm_base_url: str = "http://127.0.0.1:8001/v1"
    llm_api_key: str = "not-needed-for-local"
    llm_temperature: float = 0.0
    llm_seed: int = 42
    rag_min_relevance: float = 0.35

    # ---------- Langfuse（RAG / LLM 追踪，仅自建）----------
    # 默认指向本机 Docker 自建实例（deploy/docker-compose.langfuse.yml）。
    # 未装 langfuse 包或上报失败都不会阻断问答/报告主链路。
    # 容器内 API 访问请改成 http://langfuse-web:3000（需加入同一 compose 网络）。
    langfuse_enabled: bool = True
    langfuse_public_key: str = "pk-lf-dr-screen-local"
    langfuse_secret_key: str = "sk-lf-dr-screen-local-secret"
    langfuse_host: str = "http://127.0.0.1:3100"

    # ---------- 向量存储（可插拔后端）----------
    # memory  = 进程内，零依赖回退（默认）
    # pgvector= PostgreSQL + pgvector 扩展（知识库与业务同库，过滤下推走 SQL）
    # milvus  = Milvus 2.x（十万级以上或需独立扩容时）
    # 选定的后端不可用时**自动降级到 memory**，并在健康检查里如实上报。
    vector_store: Literal["memory", "pgvector", "milvus"] = "memory"
    # 向量维度，必须与 embedding_model 的输出维度一致
    # （BAAI/bge-m3 = 1024）；不匹配会导致写入失败
    vector_dim: int = 1024
    # Milvus 连接串：standalone http://host:19530 / Lite 本地文件 / Cloud https://...
    milvus_url: str = "http://127.0.0.1:19530"
    milvus_token: str | None = None

    # ---------- 外部集成 ----------
    dicom_store_aet: str = "DRSCREEN"
    # C-FIND 工作列表服务的 AE Title。
    #
    # 历史上这个字段叫 `dicem_store_aet`（拼写错误：dicem）。
    # 旧名保留为**兼容别名**（见 `_resolve_legacy_aet`），
    # 新代码请用 `dicom_mwl_aet`。
    dicom_mwl_aet: str = "DRSCREEN_MWL"
    #: **已废弃**：旧字段名拼错了（`dicem`）。
    #:
    #: 保留是为了读取已部署环境的 `DR_DICEM_STORE_AET` 环境变量 ——
    #: 如果直接删掉字段，`extra="ignore"` 会静默忽略它，
    #: 部署时不报错但 MWL 的 AET 悄悄变回默认值。
    #:
    #: 新代码请用 `dicom_mwl_aet`。本字段会在
    #: `_resolve_legacy_aet` 里被读取一次，然后不再有任何作用。
    dicem_store_aet: str | None = None
    pacs_host: str = "127.0.0.1"
    pacs_port: int = 11112
    fhir_base_url: str = "http://127.0.0.1:8080/fhir"
    hl7_facility: str = "DR-SCREEN"
    # HL7 MLLP 监听端口（HIS/RIS 推送检查申请）
    hl7_mllp_port: int = 2575
    # 是否在应用启动时拉起 DICOM SCP 与 HL7 MLLP 监听器。
    #
    # 默认**关闭**：这两个是长驻网络监听器，在开发机/单元测试里
    # 默认拉起会占用端口（还可能与其他进程冲突）。
    # 生产部署用 DR_ENABLE_PACS_SERVERS=true 打开。
    enable_pacs_servers: bool = False
    # HL7 ORM 收到的检查申请是否自动建检查单
    hl7_auto_create_order: bool = True
    # 短信网关地址（随访提醒外发，FR-8-06）。
    #
    # **不配也能用**：提醒仍然会写审计日志与随访提醒记录，
    # 只是不外发到患者手机。医院里用哪家网关是部署配置，不是代码。
    sms_webhook: str | None = None
    # 失访预警的提前天数（FR-8-06：提前 N 天进入待办清单）。
    followup_days_before: int = 14
    # 是否在应用启动时拉起失访预警扫描的定时线程。
    #
    # 默认**关闭**：与 PACS 服务端同理 —— 长驻定时器在开发机/测试里
    # 默认拉起会干扰测试（后台线程会写库）。
    # 生产部署用 DR_ENABLE_FOLLOWUP_SCHEDULER=true 打开。
    enable_followup_scheduler: bool = False

    # ---------- 存储库 / 存储桶 ----------
    s3_endpoint: str | None = None
    s3_bucket: str = "dr-screen"
    s3_access_key: str | None = None
    s3_secret_key: str | None = None

    # ---------- CORS ----------
    #
    # 允许跨域访问的前端来源，逗号分隔。
    #
    # **不要写成 `*`**：配合 `allow_credentials=True` 时，
    # 任意网站的 JS 都能带着用户的 Cookie 调我们的 API（CSRF 变体）。
    # 实测过 `allow_origins=["*"] + allow_credentials=True` 的行为：
    # 任意 Origin 都会拿到 `access-control-allow-origin: <该 Origin>`
    # 与 `access-control-allow-credentials: true`，即凭据完全放开。
    #
    # 默认值只放行本机前端（本地开发 + Docker 里的 nginx）。
    # 院内部署时改成实际的前端域名，多个用逗号分隔。
    cors_allow_origins: str = "http://localhost:5173,http://127.0.0.1:5173,http://localhost"

    @property
    def image_path(self) -> Path:
        return self.storage_root / self.image_dir

    @property
    def export_path(self) -> Path:
        return self.storage_root / self.export_dir

    @model_validator(mode="after")
    def _resolve_legacy_aet(self) -> Settings:
        """兼容旧的拼错字段名 `dicem_store_aet`。

        ## 为什么需要这个

        原来的字段名是 `dicem_store_aet`（`dicem` 是拼写错误）。
        它已经写进了某些部署环境的 `.env`：
        `DR_DICEM_STORE_AET=XXX`。

        如果直接删掉那个字段，`extra="ignore"` 会**静默地**忽略这个环境变量 ——
        部署时不报错，但 MWL 的 AE Title 悄悄变回默认值。

        对接方按 `.env` 配的 AET 与我们实际用的对不上 ->
        association 协商直接失败，而且**排查起来毫无头绪**
        （配了 AET 但代码里读的是另一个名字）。

        所以这里显式读旧名：新名没被显式配置时用旧名的值。
        """
        legacy = getattr(self, "dicem_store_aet", None)
        if legacy and self.dicom_mwl_aet == "DRSCREEN_MWL":
            object.__setattr__(self, "dicom_mwl_aet", legacy)
        return self

    @model_validator(mode="after")
    def _resolve_relative_paths(self) -> Settings:
        """把**相对路径**解析成基于仓库根目录的绝对路径。

        这是容器环境下踩到的坑：`.env` 里写 `DR_KB_ROOT=./knowledge`，
        但容器的 WORKDIR 是 `/app/backend`（不是仓库根 `/app`），
        于是 `./knowledge` 解析成 `/app/backend/knowledge` —— 不存在。

        后果很隐蔽：应用**照样启动成功**，只是知识库索引是空的
        （日志里一行 `knowledge_empty`），检索返回空结果，
        而所有健康检查都是绿的。

        所以这里把所有路径型配置统一解析到 `PROJECT_ROOT` 下：
        相对路径 = 相对仓库根，不受 WORKDIR 影响。
        绝对路径原样保留（挂载卷等场景需要）。
        """
        for name in ("kb_root", "storage_root", "model_dir", "dataset_root"):
            raw = getattr(self, name)
            if raw and not raw.is_absolute():
                object.__setattr__(self, name, (PROJECT_ROOT / raw).resolve())
        return self

    def ensure_dirs(self) -> None:
        for p in (
            self.storage_root,
            self.image_path,
            self.export_path,
            self.model_dir,
            self.dataset_root,
        ):
            p.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s


settings = get_settings()
