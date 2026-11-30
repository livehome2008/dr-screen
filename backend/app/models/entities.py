"""领域模型（SQLAlchemy 2.0 声明式）。

设计对应 PRD：
- 检查单状态机（§6.3）
- 病灶/分级/DME 结构化 finding（§7.4/7.5）
- 报告 + 依据引用 + 知识库版本快照（§7.6 / FR-6-07）
- 复核工作流、签名、驳回、修改理由（§7.8）
- 随访计划（§7.9）
- 审计日志哈希链（FR-10-02）
- 模型版本登记（FR-10-04）
"""

from __future__ import annotations

import enum
import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.base import Base


def uuid4() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.now(UTC)


class ExamStatus(str, enum.Enum):
    """检查单状态机（PRD §6.3）。"""

    CREATED = "Created"
    UPLOADED = "Uploaded"
    REJECTED = "Rejected"
    INFERRING = "Inferring"
    DRAFT = "Draft"
    FAILED = "Failed"
    IN_REVIEW = "InReview"
    SIGNED = "Signed"
    ESCALATED = "Escalated"
    EXPIRED = "Expired"
    FOLLOW_UP = "FollowUp"


#: 允许的状态迁移，非法迁移会被 service 层拒绝并记审计
ALLOWED_TRANSITIONS: dict[ExamStatus, set[ExamStatus]] = {
    ExamStatus.CREATED: {ExamStatus.UPLOADED},
    ExamStatus.UPLOADED: {ExamStatus.REJECTED, ExamStatus.INFERRING},
    ExamStatus.REJECTED: {ExamStatus.UPLOADED},
    ExamStatus.INFERRING: {ExamStatus.DRAFT, ExamStatus.FAILED},
    ExamStatus.FAILED: {ExamStatus.INFERRING},
    # DRAFT -> INFERRING：**重推理**。模型更新后允许对已有草稿重新推理，
    # 这条路径以前是靠端点里直接 `order.status = INFERRING` 绕过状态机
    # 实现的 —— 绕过状态机的写法会让状态约束形同虚设，
    # 所以这里把它显式补进状态机，而不是保留那种写法。
    ExamStatus.DRAFT: {ExamStatus.IN_REVIEW, ExamStatus.EXPIRED, ExamStatus.INFERRING},
    ExamStatus.EXPIRED: {ExamStatus.IN_REVIEW},
    ExamStatus.IN_REVIEW: {ExamStatus.SIGNED, ExamStatus.ESCALATED, ExamStatus.DRAFT},
    ExamStatus.ESCALATED: {ExamStatus.SIGNED},
    ExamStatus.SIGNED: {ExamStatus.FOLLOW_UP},
    ExamStatus.FOLLOW_UP: set(),
}


class DRGrade(int, enum.Enum):
    """ICDR 5 级。数值越大越严重，便于序数运算。"""

    NO_DR = 0
    MILD_NPDR = 1
    MODERATE_NPDR = 2
    SEVERE_NPDR = 3
    PDR = 4


GRADE_LABELS: dict[int, str] = {
    0: "无 DR",
    1: "轻度非增殖期 DR",
    2: "中度非增殖期 DR",
    3: "重度非增殖期 DR",
    4: "增殖期 DR",
}

#: 转诊级 = 中度 NPDR 及以上（PRD §1 / FR-4-02）
REFERRAL_THRESHOLD = DRGrade.MODERATE_NPDR


class Laterality(str, enum.Enum):
    RIGHT = "R"
    LEFT = "L"
    UNKNOWN = "U"


class QualityGrade(str, enum.Enum):
    GOOD = "good"
    USABLE_WITH_WARNING = "usable_with_warning"
    UNUSABLE = "unusable"


class LesionType(str, enum.Enum):
    """6 类病灶（PRD §7.4）。"""

    MA = "MA"  # 微动脉瘤
    HE = "HE"  # 出血
    EX = "EX"  # 硬性渗出
    SE = "SE"  # 软性渗出/棉絮斑
    IRMA = "IRMA"  # 视网膜内微血管异常
    NV = "NV"  # 新生血管


LESION_LABELS: dict[str, str] = {
    "MA": "微动脉瘤",
    "HE": "视网膜内出血",
    "EX": "硬性渗出",
    "SE": "软性渗出（棉絮斑）",
    "IRMA": "视网膜内微血管异常",
    "NV": "新生血管",
}


class DMELevel(str, enum.Enum):
    NONE = "no_suspicion"
    NON_CENTER = "suspected_non_center"
    CENTER = "suspected_center_involved"


class ReviewAction(str, enum.Enum):
    ADOPT = "adopt"
    MODIFY = "modify"
    REJECT = "reject"
    ESCALATE = "escalate"


class UserRole(str, enum.Enum):
    TECHNICIAN = "technician"
    PRIMARY_DOCTOR = "primary_doctor"
    OPHTHALMOLOGIST = "ophthalmologist"
    READING_CENTER_DOCTOR = "reading_center_doctor"
    QC_MANAGER = "qc_manager"
    ALGO_ENGINEER = "algo_engineer"
    ADMIN = "admin"
    MEDICAL_KEEPER = "medical_keeper"
    AUDITOR = "auditor"
    PATIENT = "patient"


class Org(Base):
    __tablename__ = "orgs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(128))
    org_type: Mapped[str] = mapped_column(String(32), default="hospital")
    code: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(64))
    hashed_password: Mapped[str] = mapped_column(String(256))
    role: Mapped[UserRole] = mapped_column(Enum(UserRole), default=UserRole.TECHNICIAN)
    org_id: Mapped[str | None] = mapped_column(ForeignKey("orgs.id"), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    #: 该账号**必须**完成二次验证才能拿到访问令牌。
    #:
    #: 这个字段从建表起就存在，但登录流程一度从未读过它 ——
    #: 系统"声明"了管理员必须 2FA，实际上一行代码都没实现。
    #: 现在由 `app.core.twofactor` + `app.api.v1.endpoints.auth` 真正落地。
    must_2fa: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TwoFactorSecret(Base):
    """用户已绑定的 TOTP 密钥（FR-10-05 二次验证）。

    ## 为什么单独建表而不是挂在 User 上

    1. **职责分离**：`must_2fa` 是"策略"（谁必须开），
       这里存的是"凭据"（密钥本身）。策略变更不应触碰凭据。
    2. **一个用户可以有多条**（重新绑定、换设备），
       但同时只有一条 `active`。
    3. **密钥不能明文落盘**。TOTP 密钥的明文等价于第二把密码 ——
       拿到数据库的人可以直接算出所有 6 位码。

    ## 密钥为什么是加密的而不是哈希的

    TOTP **必须**能重算：服务端要验证用户输入的码，
    所以不能像密码那样只存哈希（密码可以只存哈希是因为**只需比对**，
    而 TOTP 需要**重算**）。

    所以这里用 `encrypt_field`（AES-256-GCM）存密文，
    与患者敏感字段同一套加密设施。
    """

    __tablename__ = "two_factor_secrets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    #: AES-256-GCM 密文（hex）。空串表示尚未绑定（等待扫码确认）。
    secret_enc: Mapped[str] = mapped_column(String(512))
    #: 是否已启用。只有绑定完成（用户扫码验证过一次）才为 True。
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    #: 已消费的最大 TOTP 时间步计数器 —— 防重放。
    #:
    #: 同一个 30 秒窗口内的 TOTP 码是**同一个值**，
    #: 攻击者截获后重放就能绕过二次验证。
    #: 记录计数器并要求新码的计数器**严格大于**已消费的最大值。
    last_used_counter: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LoginChallenge(Base):
    """2FA 登录挑战（密码已验、码未验的中间态）。

    ## 为什么需要这张表

    二次验证的两步不能塞进一个 JWT：
    第一步（密码）通过后**不能**直接签发访问令牌，
    否则跳过第二步就等于没开 2FA。

    所以第一步只签发一个**短期挑战令牌**（默认 5 分钟），
    它只能用来调 `/auth/2fa/verify`，不能调任何业务端点。

    ## 挑战令牌存哪

    存库而不是纯 JWT，原因是**一次性**：验完即删，
    且能被审计、被强制失效（管理员禁用账号时立刻作废所有挑战）。
    """

    __tablename__ = "login_challenges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    #: 挑战令牌（随机 hex），客户端用它换取访问令牌。
    challenge_token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    #: 过期时间。过期后挑战自动失效。
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    #: 是否已使用。用过即置 True —— 挑战令牌**一次性**。
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    #: 记录发起挑战时的来源 IP，便于审计追溯。
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Patient(Base):
    """患者主索引（FR-11-03 EMPI）。"""

    __tablename__ = "patients"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    empi_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # 加密存储（AES-256-GCM，hex 编码）。
    #
    # 列宽 512 而不是 256：hex 编码让密文长度约为明文的 2 倍，
    # 再加 12 字节 nonce + 16 字节 GCM tag。
    # 64 字中文名 = 192 字节明文 → 440 字符 hex 密文，**放不进 VARCHAR(256)**。
    #
    # SQLite 会静默截断（不报错），截掉的正是密文尾部 →
    # 解密时 InvalidTag → decrypt_field 返回原始十六进制串 →
    # 医师端列表显示出一串乱码。PostgreSQL 则直接报错。
    #
    # 所以这里给足宽度，并把入参长度限制交给 `PatientIn` 校验。
    name_enc: Mapped[str] = mapped_column(String(512))  # 加密存储
    id_card_enc: Mapped[str | None] = mapped_column(String(512), nullable=True)
    #: 患者手机号（加密存储）。
    #:
    #: 随访联系（FR-8-06）需要它 —— 没有手机号就**无法联系患者**，
    #: 失访预警只能变成一条躺在待办清单里的死记录。
    #: 同样用 `encrypt_field`（AES-256-GCM）存密文，列宽理由同 `name_enc`。
    phone_enc: Mapped[str | None] = mapped_column(String(512), nullable=True)
    gender: Mapped[str | None] = mapped_column(String(8), nullable=True)
    age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    org_id: Mapped[str | None] = mapped_column(ForeignKey("orgs.id"), nullable=True)
    comorbidities: Mapped[list] = mapped_column(JSON, default=list)  # 如 ["pregnancy"]
    hba1c: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    orders: Mapped[list[ExamOrder]] = relationship(back_populates="patient")


class ExamOrder(Base):
    """检查单（影像接入 → 推理 → 报告 → 复核 → 签发 → 随访）。"""

    __tablename__ = "exam_orders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    order_no: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    patient_id: Mapped[str] = mapped_column(ForeignKey("patients.id"), index=True)
    org_id: Mapped[str | None] = mapped_column(ForeignKey("orgs.id"), nullable=True, index=True)
    status: Mapped[ExamStatus] = mapped_column(Enum(ExamStatus), default=ExamStatus.CREATED)
    apply_department: Mapped[str | None] = mapped_column(String(64), nullable=True)
    device_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)  # 风险分排序用
    risk_score: Mapped[float] = mapped_column(Float, default=0.0)
    low_confidence: Mapped[bool] = mapped_column(Boolean, default=False)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)

    patient: Mapped[Patient] = relationship(back_populates="orders")
    images: Mapped[list[ImageAsset]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )
    findings: Mapped[list[InferenceResult]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )
    report: Mapped[Report | None] = relationship(
        back_populates="order", cascade="all, delete-orphan", uselist=False
    )
    reviews: Mapped[list[ReviewRecord]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )


class ImageAsset(Base):
    """单眼影像资产（DICOM / JPG / PNG / TIFF）。"""

    __tablename__ = "image_assets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    order_id: Mapped[str] = mapped_column(ForeignKey("exam_orders.id"), index=True)
    eye: Mapped[Laterality] = mapped_column(Enum(Laterality), default=Laterality.UNKNOWN)
    modality: Mapped[str] = mapped_column(String(16), default="JPEG")
    source_format: Mapped[str] = mapped_column(String(16), default="jpg")
    storage_uri: Mapped[str] = mapped_column(String(512))
    thumbnail_uri: Mapped[str | None] = mapped_column(String(512), nullable=True)
    dicom_tags: Mapped[dict] = mapped_column(JSON, default=dict)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    preprocessing: Mapped[dict] = mapped_column(JSON, default=dict)  # 裁剪/配准/视盘黄斑坐标
    quality: Mapped[dict] = mapped_column(JSON, default=dict)  # IQA 结果
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    order: Mapped[ExamOrder] = relationship(back_populates="images")


class InferenceResult(Base):
    """单眼推理的结构化 finding（模型 + 规则双通道融合结果）。"""

    __tablename__ = "inference_results"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    order_id: Mapped[str] = mapped_column(ForeignKey("exam_orders.id"), index=True)
    image_id: Mapped[str] = mapped_column(String(36), index=True)
    eye: Mapped[Laterality] = mapped_column(Enum(Laterality), default=Laterality.UNKNOWN)

    model_version: Mapped[str] = mapped_column(String(64))
    kb_version: Mapped[str] = mapped_column(String(64))
    engine: Mapped[str] = mapped_column(String(32), default="heuristic")  # deep | heuristic

    dr_grade: Mapped[int] = mapped_column(Integer)
    grade_probabilities: Mapped[list] = mapped_column(JSON, default=list)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    calibration: Mapped[dict] = mapped_column(JSON, default=dict)  # ECE 等
    dme_level: Mapped[DMELevel] = mapped_column(Enum(DMELevel), default=DMELevel.NONE)
    dme_evidence: Mapped[dict] = mapped_column(JSON, default=dict)

    rule_evidence: Mapped[dict] = mapped_column(JSON, default=dict)  # 4:2:1 判定证据
    rule_conflict: Mapped[bool] = mapped_column(Boolean, default=False)
    evidence: Mapped[list] = mapped_column(JSON, default=list)  # 可解释依据列表
    lesions: Mapped[list] = mapped_column(JSON, default=list)  # 病灶清单
    quadrant_counts: Mapped[dict] = mapped_column(JSON, default=dict)
    other_findings: Mapped[list] = mapped_column(JSON, default=list)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    order: Mapped[ExamOrder] = relationship(back_populates="findings")


class Report(Base):
    """结构化报告（M5）。报告正文由模板槽位派生，绑定知识库版本快照。"""

    __tablename__ = "reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    order_id: Mapped[str] = mapped_column(ForeignKey("exam_orders.id"), index=True, unique=True)
    report_no: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    summary_line: Mapped[str] = mapped_column(Text, default="")  # 一句话结论
    findings_text: Mapped[str] = mapped_column(Text, default="")  # 详细所见
    patient_text: Mapped[str] = mapped_column(Text, default="")  # 患者版
    advice_text: Mapped[str] = mapped_column(Text, default="")  # 随访建议
    evidence_text: Mapped[str] = mapped_column(Text, default="")  # 依据段
    sections: Mapped[dict] = mapped_column(JSON, default=dict)  # 12 槽位模板渲染结果
    citations: Mapped[list] = mapped_column(JSON, default=list)  # 引用三元组
    doctor_opinion: Mapped[str | None] = mapped_column(Text, nullable=True)
    template_version: Mapped[str] = mapped_column(String(32), default="TPL-v1")
    kb_version: Mapped[str] = mapped_column(String(64))
    model_version: Mapped[str] = mapped_column(String(64))
    generator: Mapped[str] = mapped_column(String(32), default="template")  # llm | template
    degraded: Mapped[bool] = mapped_column(Boolean, default=False)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    signed_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    signature_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)

    order: Mapped[ExamOrder] = relationship(back_populates="report")


class ReviewRecord(Base):
    """复核动作留痕（FR-7-03 / FR-10-02）。"""

    __tablename__ = "review_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    order_id: Mapped[str] = mapped_column(ForeignKey("exam_orders.id"), index=True)
    reviewer_id: Mapped[str] = mapped_column(String(36), index=True)
    action: Mapped[ReviewAction] = mapped_column(Enum(ReviewAction))
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_grade: Mapped[int | None] = mapped_column(Integer, nullable=True)
    final_grade: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    order: Mapped[ExamOrder] = relationship(back_populates="reviews")


class FollowUpPlan(Base):
    """随访计划（FR-8-01，间隔来自知识库条目，不硬编码）。"""

    __tablename__ = "follow_up_plans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    order_id: Mapped[str] = mapped_column(ForeignKey("exam_orders.id"), index=True)
    patient_id: Mapped[str] = mapped_column(String(36), index=True)
    grade: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(32))  # recheck | referral
    interval_months_min: Mapped[int] = mapped_column(Integer, default=12)
    interval_months_max: Mapped[int] = mapped_column(Integer, default=12)
    due_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="planned")
    knowledge_entry_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reminders_sent: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class KnowledgeEntry(Base):
    """知识条目（K1–K9，FR-6-02）。

    发布状态机由 `app.kb.service` 管控：draft → review → active → deprecated，
    且 `active` 必须经**双人复核**（录入人与审批人分离）。
    """

    __tablename__ = "knowledge_entries"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    domain: Mapped[str] = mapped_column(String(8), index=True)  # K1..K9
    title: Mapped[str] = mapped_column(String(512))
    content: Mapped[str] = mapped_column(Text)
    section_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    clause_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_doc: Mapped[str] = mapped_column(String(256), index=True)
    publisher: Mapped[str | None] = mapped_column(String(128), nullable=True)
    version: Mapped[str] = mapped_column(String(64))
    effective_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    expiry_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    evidence_level: Mapped[str | None] = mapped_column(String(32), nullable=True)
    population: Mapped[list] = mapped_column(JSON, default=list)
    access_level: Mapped[str] = mapped_column(
        String(32), default="staff"
    )  # staff | doctor | patient
    status: Mapped[str] = mapped_column(
        String(16), default="draft"
    )  # draft|review|active|deprecated
    tags: Mapped[list] = mapped_column(JSON, default=list)
    extra: Mapped[dict] = mapped_column(JSON, default=dict)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    #: 录入人 —— 职责分离判据：录入人不得审批自己录入的条目
    author_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    author_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: 最近一次复核通过的时间（用于计算复审账龄）
    last_reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: 下次复审到期日；到期未复核则条目从检索中排除
    next_review_date: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class KnowledgeReview(Base):
    """知识条目复核记录（双人复核的凭据）。

    一次复核 = 一条**只追加**的记录。条目发布需要两条来自不同人员、
    且均非录入人的通过记录 —— 审批人集合由服务层实时聚合判定。
    复核时记录 `content_hash`：内容若事后被改动，历史通过记录即失效。
    """

    __tablename__ = "knowledge_reviews"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    entry_id: Mapped[str] = mapped_column(String(64), index=True)
    reviewer_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    reviewer_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewer_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: approve | reject
    decision: Mapped[str] = mapped_column(String(16))
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)

    __table_args__ = (Index("ix_kb_review_entry", "entry_id", "created_at"),)


class KnowledgeSnapshot(Base):
    """知识库版本快照（FR-6-07，可复现任意历史报告依据段）。

    `payload` 保存当时全部生效条目的**内容副本**（不只是哈希），
    否则条目后来被废弃或改写后，历史报告的依据段就无法复现。
    """

    __tablename__ = "knowledge_snapshots"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kb_version: Mapped[str] = mapped_column(String(64), index=True)
    index_hash: Mapped[str] = mapped_column(String(64))
    entry_count: Mapped[int] = mapped_column(Integer, default=0)
    domains: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 条目内容副本，用于复现历史报告依据
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AuditLog(Base):
    """全链路审计日志，哈希链防篡改（FR-10-02）。"""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    resource_type: Mapped[str] = mapped_column(String(48))
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    org_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64), default="")
    entry_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)

    __table_args__ = (Index("ix_audit_resource", "resource_type", "resource_id"),)


class ModelRegistry(Base):
    """模型版本登记（FR-10-04）。"""

    __tablename__ = "model_registry"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    model_name: Mapped[str] = mapped_column(String(64), index=True)
    version: Mapped[str] = mapped_column(String(64))
    task: Mapped[str] = mapped_column(String(32))  # grade | detect | segment | iqa | rerank | llm
    framework: Mapped[str] = mapped_column(String(32), default="onnx")
    weight_uri: Mapped[str | None] = mapped_column(String(512), nullable=True)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|shadow|disabled
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    __table_args__ = (UniqueConstraint("model_name", "version", "task", name="uq_model_ver"),)


class DeviationSample(Base):
    """AI/医师偏差样本池（FR-7-03、FR-9-03），用于再训练。"""

    __tablename__ = "deviation_samples"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid4)
    order_id: Mapped[str] = mapped_column(String(36), index=True)
    ai_grade: Mapped[int | None] = mapped_column(Integer, nullable=True)
    final_grade: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delta: Mapped[int] = mapped_column(Integer, default=0)
    direction: Mapped[str] = mapped_column(String(16), default="same")  # up | down | same
    reason_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    high_value: Mapped[bool] = mapped_column(Boolean, default=False)  # AI 判轻、医师判重
    exported: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class QualityMetric(Base):
    """人机一致性/漂移指标时序（FR-9-01/02）。"""

    __tablename__ = "quality_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    metric: Mapped[str] = mapped_column(String(64), index=True)
    scope: Mapped[str] = mapped_column(String(64), default="global")  # org|model|device|global
    scope_value: Mapped[str] = mapped_column(String(64), default="")
    value: Mapped[float] = mapped_column(Float)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


def compute_hash(payload: Any) -> str:
    import json

    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()
