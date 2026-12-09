"""API 请求/响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.entities import (
    DMELevel,
    DRGrade,
    Laterality,
    QualityGrade,
    ReviewAction,
    UserRole,
)


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------------- 认证 ----------------
class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user_id: str
    role: str
    full_name: str


class TwoFactorRequiredResponse(BaseModel):
    """密码已通过，但**还需要**二次验证。

    不返回访问令牌 —— 这是整个流程的关键：
    拿到这个响应的人仍然进不去系统。
    """

    #: 固定值 `"2fa_required"`，客户端据此切换到验证码输入界面。
    status: Literal["2fa_required"] = "2fa_required"
    #: 挑战令牌，客户端用它调 `/auth/2fa/verify`。
    challenge_token: str
    #: 挑战有效期（秒）。
    expires_in: int
    #: 账号还没绑定密钥时为 True —— 客户端应引导去绑定而不是要码。
    needs_setup: bool = False


class TwoFactorSetupResponse(BaseModel):
    """绑定流程：返回密钥与扫码载荷。"""

    secret: str
    qr_payload: str
    #: 已确认绑定时为 True（重复调用接口时用）。
    confirmed: bool = False


class TwoFactorSetupRequest(BaseModel):
    """绑定流程的请求体 —— 只需要挑战令牌。"""

    challenge_token: str = Field(min_length=1, max_length=128)


class TwoFactorVerifyRequest(BaseModel):
    challenge_token: str = Field(min_length=1, max_length=128)
    code: str = Field(min_length=1, max_length=16)


class TwoFactorCodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=16)


class UserOut(ORMModel):
    id: str
    username: str
    full_name: str
    role: UserRole
    org_id: str | None
    is_active: bool


# ---------------- 患者 / 检查单 ----------------
class PatientIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    # `id_card` 必须限长 —— 它的密文要放进 `patients.id_card_enc`
    # （VARCHAR(256)）。AES-GCM 密文是 hex，长度约为明文的 2 倍，
    # 再加 12 字节 nonce。如果不限长，一个超长 id_card 会让
    # hex 密文超过 256 字符 —— PostgreSQL 会报错，SQLite 静默截断。
    # 静默截断更糟：截掉的是密文尾部，解密直接失败。
    # 18 位身份证 + hex 膨胀 + nonce ≈ 72 字符，留足余量取 128。
    id_card: str | None = Field(default=None, max_length=64)
    #: 患者手机号 —— 随访联系（FR-8-06）需要它。
    #:
    #: 同样是**加密存储**（`patients.phone_enc`），限长理由同 `id_card`。
    phone: str | None = Field(default=None, max_length=32)
    gender: str | None = Field(default=None, max_length=8)
    age: int | None = None
    comorbidities: list[str] = Field(default_factory=list)
    hba1c: float | None = None


class PatientOut(ORMModel):
    id: str
    name_masked: str
    gender: str | None
    age: int | None
    comorbidities: list[str]
    hba1c: float | None


class OrderCreate(BaseModel):
    patient: PatientIn
    apply_department: str | None = None
    device_model: str | None = None
    order_no: str | None = None


class OrderOut(ORMModel):
    id: str
    order_no: str
    patient_id: str
    status: str
    risk_score: float
    low_confidence: bool
    reject_reason: str | None
    created_at: datetime
    updated_at: datetime


class ImageOut(ORMModel):
    id: str
    eye: Laterality
    storage_uri: str
    #: 浏览器可请求的鉴权取图路径（相对 `/api/v1`）。
    #: 前端绝不能把 `storage_uri`（local:// / s3:// / 绝对路径）直接塞进 `<img>`。
    content_url: str | None = None
    width: int | None
    height: int | None
    quality: dict[str, Any]
    preprocessing: dict[str, Any]


class UploadResponse(BaseModel):
    order_id: str
    image_id: str
    eye: Laterality
    eye_detected: bool
    quality_grade: QualityGrade
    quality_scores: dict[str, float]
    defects: list[str]
    retake_guidance: str | None
    accepted: bool


# ---------------- 推理结果 ----------------
class LesionOut(BaseModel):
    type: str
    label: str
    x: float
    y: float
    w: float
    h: float
    area_px: float
    confidence: float
    quadrant: str | None = None
    near_macula: bool = False


class InferenceOut(BaseModel):
    order_id: str
    image_id: str
    eye: Laterality
    model_version: str
    kb_version: str
    engine: str
    dr_grade: int
    grade_label: str
    grade_probabilities: list[float]
    confidence: float
    dme_level: DMELevel
    dme_evidence: dict[str, Any]
    rule_evidence: dict[str, Any]
    rule_conflict: bool
    evidence: list[str]
    lesions: list[LesionOut]
    quadrant_counts: dict[str, Any]
    other_findings: list[str]
    referral_required: bool
    latency_ms: int


class TaskAcceptedOut(BaseModel):
    """异步任务受理响应（202）。"""

    job_id: str
    order_id: str
    status: str
    poll_url: str
    stream_url: str
    backend: str  # 实际队列后端（redis / memory），如实上报


class TaskOut(BaseModel):
    """任务状态响应。"""

    job_id: str
    kind: str
    status: str  # pending | running | done | failed
    progress: int
    result: Any = None
    error: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    backend: str


class TaskEventOut(BaseModel):
    """任务进度事件（SSE 推送用）。"""

    job_id: str
    status: str
    progress: int
    message: str = ""
    result: Any = None
    error: str | None = None
    at: str


# ---------------- 报告 ----------------
class CitationOut(BaseModel):
    entry_id: str
    title: str
    clause_no: str | None
    source_doc: str
    version: str
    effective_date: str | None
    publisher: str | None
    domain: str
    score: float = 0.0


class ReportOut(ORMModel):
    id: str
    order_id: str
    report_no: str
    summary_line: str
    findings_text: str
    patient_text: str
    advice_text: str
    evidence_text: str
    sections: dict[str, Any]
    citations: list[dict[str, Any]]
    doctor_opinion: str | None
    kb_version: str
    model_version: str
    generator: str
    degraded: bool
    signed_by: str | None
    signed_at: datetime | None
    created_at: datetime


class ReviewIn(BaseModel):
    action: ReviewAction
    reason_code: str | None = None
    reason_text: str | None = None
    final_grade: int | None = Field(default=None, ge=0, le=4)
    doctor_opinion: str | None = None
    signature: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ReviewOut(ORMModel):
    id: str
    order_id: str
    reviewer_id: str
    action: ReviewAction
    reason_code: str | None
    reason_text: str | None
    ai_grade: int | None
    final_grade: int | None
    created_at: datetime


# ---------------- RAG ----------------
class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    audience: Literal["doctor", "patient"] = "doctor"
    order_id: str | None = None
    image_id: str | None = None
    stream: bool = False


class AskOut(BaseModel):
    answer: str
    citations: list[CitationOut]
    confidence: float
    refused: bool = False
    refusal_reason: str | None = None
    generator: str = "template"
    kb_version: str
    degraded: bool = False
    trace_id: str | None = None


# ---------------- 知识库 ----------------
class KnowledgeEntryIn(BaseModel):
    id: str | None = None
    domain: str
    title: str
    content: str
    clause_no: str | None = None
    section_path: str | None = None
    source_doc: str
    publisher: str | None = None
    version: str
    effective_date: str | None = None
    expiry_date: str | None = None
    evidence_level: str | None = None
    population: list[str] = Field(default_factory=list)
    access_level: Literal["staff", "doctor", "patient"] = "staff"
    status: Literal["draft", "review", "active", "deprecated"] = "draft"
    tags: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)


class KnowledgeEntryOut(ORMModel):
    id: str
    domain: str
    title: str
    content: str
    clause_no: str | None
    section_path: str | None
    source_doc: str
    publisher: str | None
    version: str
    effective_date: str | None
    expiry_date: str | None
    evidence_level: str | None
    population: list[str]
    access_level: str
    status: str
    tags: list[str]
    author_id: str | None = None
    author_name: str | None = None
    content_hash: str = ""
    last_reviewed_at: datetime | None = None
    next_review_date: str | None = None
    published_at: datetime | None = None


class KnowledgeReviewIn(BaseModel):
    """复核意见（通过 / 驳回）。"""

    decision: Literal["approve", "reject"]
    comment: str | None = None
    #: 复审续期时可指定下次复审日；缺省按域默认周期计算
    next_review_date: str | None = None


# ---------------- 质控 ----------------
class ConsistencyOut(BaseModel):
    org_id: str | None
    model_version: str | None
    total_reviews: int
    modify_rate: float
    escalation_rate: float
    adoption_rate: float
    grade_delta_histogram: dict[str, int]
    up_grade_count: int
    down_grade_count: int
    kappa: float | None = None


class DriftAlertOut(BaseModel):
    metric: str
    scope: str
    value: float
    threshold: float
    triggered: bool
    detail: dict[str, Any]
    measured_at: datetime


class FollowUpPlanOut(ORMModel):
    id: str
    order_id: str
    patient_id: str
    grade: int
    action: str
    interval_months_min: int
    interval_months_max: int
    due_date: datetime | None
    status: str
    knowledge_entry_id: str | None


class HealthOut(BaseModel):
    status: str
    version: str
    db: str
    redis: str
    engines: dict[str, Any]
    kb_version: str
    time: datetime
    #: 对象存储后端：`local` 或 `s3`（MinIO / AWS S3）
    storage: str = "local"


DRGradeInfo = DRGrade
