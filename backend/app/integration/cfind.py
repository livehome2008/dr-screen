"""DICOM C-FIND 工作列表（Patient Root Query/Retrieve - FIND）。

## 角色

与 C-STORE 相反：这里**我们**是查询的服务提供方（SCP），
PACS / RIS 是查询发起方（SCU）。

典型场景：放射科技师在 PACS 的工作列表里想看
「哪些 DR 筛查申请还没拍片子」，PACS 就来问我们：
「有没有 PatientID=X 的、StudyDate 在某区间内的检查单？」

## 为什么需要这个

只有 C-STORE 的话，整条链路是**单向**的：
HIS 推申请 -> PACS 推影像 -> 我们处理。

缺了 C-FIND，PACS 侧的技师**看不到我们的检查单** ——
他们仍然只能在自己系统里按 HIS 的申请单排班。
这不是「少了个功能」，而是「对方的工作台里没有我们的数据」。

## 查询层级（QueryRetrieveLevel）

DICOM 的 C-FIND 支持三种层级，语义完全不同：

| 层级 | 返回什么 | 用途 |
|---|---|---|
| `PATIENT` | 患者级 | 查「这个患者在我们这儿有没有记录」 |
| `STUDY` | 检查级 | **工作列表场景的标准层级** |
| `SERIES` | 序列级 | 查某个检查下的序列 |

**我们只实现 `PATIENT` 与 `STUDY`。**
`SERIES` 层级需要把 `ImageAsset` 映射成 DICOM Series，
而我们存的 `study_instance_uid` 多数来自 PACS 推送（可能为空），
硬做会返回一个字段大量为空的响应 ——
**不如明确不支持**，让对端知道要换层级查询。

## 状态语义

C-FIND 的响应状态不是「成功/失败」二元，而是**流式**的：

    (0xFF00, dataset)   Pending —— 这是第 N 条匹配，还有更多
    ...
    (0xFF00, dataset)   Pending
    (0x0000, None)      Success —— 全部发完
    (0xA700, None)      Failure —— 资源耗尽
    (0xFE00, None)      Cancel —— 对端发了 C-CANCEL

所以 handler 必须是一个**生成器**，逐条 yield。
生成器里抛异常会导致 association 异常终止 ——
必须全部兜住并 yield 一个 Failure 状态。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.entities import ExamOrder, ExamStatus, Patient

logger = get_logger(__name__)

#: Patient Root Query/Retrieve Information Model - FIND
CFIND_SOP_CLASS_UID = "1.2.840.10008.5.1.4.1.2.1.1"

#: 查询层级
LEVEL_PATIENT = "PATIENT"
LEVEL_STUDY = "STUDY"
LEVEL_SERIES = "SERIES"

#: C-FIND 响应状态
STATUS_PENDING = 0xFF00
STATUS_PENDING_OPTIONAL_KEYS_UNSUPPORTED = 0xFF01
STATUS_SUCCESS = 0x0000
STATUS_CANCEL = 0xFE00
STATUS_OUT_OF_RESOURCES = 0xA700
STATUS_IDENTIFIER_DOES_NOT_MATCH_SOP_CLASS = 0xA900
STATUS_UNABLE_TO_PROCESS = 0xC000

#: 单次 C-FIND 最多返回多少条。
#:
#: **必须有上限** —— 否则一个对端发一个「匹配一切」的查询
#: 就能让我们的数据库把整张表拉出来序列化。
#: 这是最基本的输入边界（与 `MAX_HL7_MESSAGE_BYTES` 同理）。
MAX_CFIND_RESULTS = 500


@dataclass
class WorklistQuery:
    """从 C-FIND Identifier 解析出来的查询条件。

    ## 为什么自己解析而不是直接用 pydicom Dataset

    因为**未知 key 必须被忽略而不是报错**。
    真实 PACS 发来的 Identifier 里常带一堆我们不认识的字段
    （AccessionNumber、ReferringPhysicianName、RequestedProcedureDescription...）。
    如果遇到未知 key 就抛异常，整个查询直接失败 ——
    而那些字段对我们根本无所谓。
    """

    level: str = LEVEL_STUDY
    patient_id: str = ""
    patient_name: str = ""
    accession_number: str = ""
    study_id: str = ""
    study_date_from: str = ""
    study_date_to: str = ""
    #: 限定返回的检查单状态（为空表示不过滤）
    statuses: tuple[ExamStatus, ...] = ()
    limit: int = MAX_CFIND_RESULTS

    @property
    def is_empty(self) -> bool:
        """没有任何筛选条件 —— 这种查询会返回全表。

        由调用方决定是否拒绝（见 `build_cfind_handler`）。
        """
        return not any(
            [
                self.patient_id,
                self.patient_name,
                self.accession_number,
                self.study_id,
                self.study_date_from,
                self.study_date_to,
            ]
        )


def _ds_str(ds: Any, key: str, default: str = "") -> str:
    """从数据集取字符串（空值 -> 默认值）。"""
    try:
        if key not in ds:
            return default
        value = ds[key].value
        if value is None:
            return default
        # 多值字段（pydicom 的 `MultiValue`）用 DICOM 的 `\` 分隔符连接。
        #
        # 注意不能只判 `list`/`tuple` —— pydicom 的 `MultiValue`
        # 是 `MutableSequence` 的子类，**不是** list 的子类。
        # 只判 list 的话多值会走到 `str(value)` 分支，
        # 变成 `"['A', 'B']"` 这种 Python repr —— 对端完全解析不出来。
        if isinstance(value, (list, tuple)) or (
            isinstance(value, Sequence) and not isinstance(value, (str, bytes))
        ):
            return "\\".join(str(v) for v in value)
        return str(value).strip()
    except Exception:
        return default


def _parse_date_range(value: str) -> tuple[str, str]:
    """解析 DICOM 的日期区间表达式。

    DICOM 的 `StudyDate` 查询值有两种形态：

    - 单个日期：`20260101` -> 从该日到该日
    - 区间：`-20260101`（直到该日）/ `20260101-`（从该日起）

    ## 为什么区间用 `-` 分隔而不是 `..`

    因为 DICOM 标准就是这么定的（PS3.3 C.2.2.2.4）。
    但这带来一个歧义：**负号既是区间前缀又是日期的一部分**
    （`2026-01-01` 在 DICOM 里根本不是合法日期 ——
    DICOM 日期格式是 `YYYYMMDD`，没有分隔符）。

    所以只要去掉区间标记，剩下的就是纯 `YYYYMMDD`，
    不存在歧义。
    """
    v = (value or "").strip()
    if not v:
        return "", ""
    if "-" in v:
        start, _, end = v.partition("-")
        return start.strip(), end.strip()
    return v, v


def parse_cfind_identifier(ds: Any) -> WorklistQuery:
    """把 C-FIND Identifier 解析成 `WorklistQuery`。

    **只读我们认识的 key，其余一律忽略。**
    """
    level = _ds_str(ds, "QueryRetrieveLevel", LEVEL_STUDY).upper()
    if level not in (LEVEL_PATIENT, LEVEL_STUDY, LEVEL_SERIES):
        level = LEVEL_STUDY

    date_from, date_to = _parse_date_range(_ds_str(ds, "StudyDate"))

    return WorklistQuery(
        level=level,
        patient_id=_ds_str(ds, "PatientID"),
        patient_name=_ds_str(ds, "PatientName"),
        accession_number=_ds_str(ds, "AccessionNumber"),
        study_id=_ds_str(ds, "StudyID"),
        study_date_from=date_from,
        study_date_to=date_to,
    )


def query_orders(db: Session, query: WorklistQuery) -> list[ExamOrder]:
    """按查询条件取检查单。

    ## 排序：先按日期后按 id

    DICOM 的 C-FIND 响应顺序对端一般不关心，
    但**顺序稳定**很重要 —— 否则同一查询两次返回顺序不同，
    对端的增量同步逻辑会出错。

    ## PatientID 怎么匹配

    我们的患者标识是 **EMPI 哈希**，不是明文 HIS 标识 ——
    所以不能直接 `ExamOrder.patient_id == "P123"`。

    匹配路径是 `PatientID -> EMPI 哈希 -> patients.id -> exam_orders.patient_id`，
    用的是 `wiring._pacs_empi` —— **与 HL7 建单时完全同一个函数**。

    这保证了「HL7 建的单」与「C-FIND 查出来的单」指向同一条记录。
    如果这里另写一套哈希算法，两边就会对不上 ——
    查出来永远是空，而**没有任何报错**。
    """
    stmt = select(ExamOrder)

    if query.statuses:
        stmt = stmt.where(ExamOrder.status.in_(query.statuses))

    if query.study_id:
        stmt = stmt.where(ExamOrder.order_no == query.study_id)

    if query.accession_number:
        stmt = stmt.where(ExamOrder.order_no == query.accession_number)

    if query.patient_id:
        from app.integration.wiring import _pacs_empi

        empi = _pacs_empi(query.patient_id)
        patient = db.execute(select(Patient).where(Patient.empi_hash == empi)).scalar_one_or_none()
        if patient is None:
            # 患者不存在 -> 空的匹配集（**不是**失败）。
            #
            # C-FIND 的语义是「返回匹配的记录」，
            # 没有匹配是**正常的空结果**，不是错误。
            # 返回 Failure 会让对端以为我们出故障了。
            return []
        stmt = stmt.where(ExamOrder.patient_id == patient.id)

    # 日期区间：基于创建时间。
    #
    # 严格来说 DICOM 的 `StudyDate` 指**检查日期**，
    # 而我们的 `created_at` 是**建单时间**。两者通常很接近
    # （申请当天拍片），但不是同一个东西。
    # 真实联调时如果 PACS 按检查日期查，可能会漏掉一些单 ——
    # 这是已知的语义偏差，记在这里而不是假装没有。
    if query.study_date_from:
        stmt = stmt.where(
            ExamOrder.created_at >= _parse_dicom_datetime(query.study_date_from, False)
        )
    if query.study_date_to:
        stmt = stmt.where(ExamOrder.created_at <= _parse_dicom_datetime(query.study_date_to, True))

    stmt = stmt.order_by(ExamOrder.created_at.asc(), ExamOrder.id.asc())
    stmt = stmt.limit(query.limit)
    return list(db.execute(stmt).scalars().all())


def _parse_dicom_datetime(value: str, end_of_day: bool) -> datetime:
    """把 DICOM 的 `YYYYMMDD[HHMMSS]` 解析成 datetime。

    `end_of_day=True` 时补到当天 23:59:59 ——
    用于「截至某日」的区间上界。
    """
    v = (value or "").strip()
    if not v:
        return datetime(1970, 1, 1, tzinfo=UTC)
    try:
        if len(v) >= 14:
            return datetime.strptime(v[:14], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        if len(v) >= 8:
            day = datetime.strptime(v[:8], "%Y%m%d").replace(tzinfo=UTC)
            if end_of_day:
                return day.replace(hour=23, minute=59, second=59)
            return day
    except ValueError:
        pass
    return datetime(1970, 1, 1, tzinfo=UTC)


def _patient_display_id(db: Session, order: ExamOrder) -> str:
    """取患者在 PACS 侧的**原始** HIS 标识。

    ## 为什么不能用 EMPI 哈希

    C-FIND 响应的 `PatientID` 是**给 PACS 用的**——
    PACS 拿到它去比对本地记录。

    我们的 EMPI 是 SHA-256 哈希，**不可逆**也不匹配 PACS 侧的标识。
    回哈希过去等于回了一个对方永远认不出的字符串。

    所以要回**原始标识**：它存在 `metadata_json["patient_id"]` 里
    （HL7 建单时记录的）。

    回退到哈希：老数据（手工建的检查单）没有原始标识 ——
    这时回哈希至少能让对端知道「这个患者在我们这儿有记录」，
    而不是空字符串。
    """
    raw = str(order.metadata_json.get("patient_id", "") or "")
    if raw:
        return raw
    try:
        patient = db.get(Patient, order.patient_id)
        if patient is not None:
            return patient.empi_hash[:16]
    except Exception:
        pass
    return ""


def _patient_name_for(db: Session, order: ExamOrder) -> str:
    """取患者姓名（解密后脱敏）。

    DICOM 的 `PatientName` 是 PHI —— 工作列表是**广域可见**的，
    任何有权限连上这个端口的 SCU 都能拉走。

    所以返回**脱敏**姓名（`张*明`），而不是完整姓名。
    需要完整姓名的一方（医师端）走 REST 接口，
    那条路径有 RBAC 保护。

    ## 这是刻意的取舍

    PACS 的工作列表通常要显示患者全名（技师要核对是本人）。
    我们给脱敏名 -> 技师看到「张*明」，可能核不了。

    但反过来：工作列表是**所有接入方都能拉**的，
    给全名意味着任何一台连上我们端口的设备都能拖走全院患者姓名。
    脱敏 + 提供 REST 精确查询，是更可控的选择。
    """
    from app.core.security import decrypt_field, mask_name

    try:
        patient = db.get(Patient, order.patient_id)
        if patient is None:
            return ""
        name = decrypt_field(patient.name_enc) or ""
        return mask_name(name)
    except Exception:
        return ""


def _with_charset(ds: Any) -> Any:
    """给数据集补上 `Specific Character Set`。

    ## 为什么必须补

    DICOM 默认的字符集是 **ASCII (ISO-IR 6)**。
    不声明 `SpecificCharacterSet` 的话，中文姓名会被按 latin-1 编码 ——
    对端收到的是一串 `?` 或乱码。

    症状：工作列表里每行的患者名都是 `???`，
    而我们的单测（直接读 pydicom Dataset 对象）**全绿** ——
    因为编码是**传输时**才发生的，对象层面看不出来。

    这类 bug 只有**真发一次网络包**才会暴露。

    ## 声明什么

    `ISO_IR 192` = **UTF-8**（DICOM PS3.5 的标准 UTF-8 编码名）。

    不用 `GB18030`（虽然它覆盖更全）——
    绝大多数 PACS 的 DICOM 栈只认 UTF-8 与 ISO-IR 144/192，
    声明 GB18030 的对端很可能直接回「Abstract Syntax Not Supported」
    或者用错误的编码解码。
    """
    ds.SpecificCharacterSet = "ISO_IR 192"
    return ds


def build_study_identifier(db: Session, order: ExamOrder) -> Any:
    """构造 STUDY 层级的响应数据集。"""
    from pydicom.dataset import Dataset

    ds = Dataset()
    ds.QueryRetrieveLevel = LEVEL_STUDY
    ds.PatientID = _patient_display_id(db, order)
    ds.PatientName = _patient_name_for(db, order)
    ds.StudyInstanceUID = str(order.metadata_json.get("study_instance_uid", "") or "")
    ds.StudyID = order.order_no
    ds.AccessionNumber = order.order_no
    ds.StudyDate = order.created_at.strftime("%Y%m%d")
    ds.StudyTime = order.created_at.strftime("%H%M%S")
    # `StudyDescription` 是**检查内容**，不是科室。
    # 科室属于 `RequestingService`（申请科室）。
    #
    # 两者混填的话，PACS 工作列表上每行的「检查描述」都会显示
    # 科室名 —— 技师看不出这是眼底照相还是别的检查。
    item_name = str(order.metadata_json.get("item_name", "") or "")
    ds.StudyDescription = item_name or "糖尿病视网膜病变眼底照相筛查"
    ds.ReferringPhysicianName = order.metadata_json.get("apply_doctor", "") or ""
    ds.RequestingService = order.apply_department or ""
    return _with_charset(ds)


def build_patient_identifier(db: Session, order: ExamOrder) -> Any:
    """构造 PATIENT 层级的响应数据集。

    PATIENT 层级**一条检查单对应一条患者**，
    所以同一患者的多个检查单只能返回一次。
    """
    from pydicom.dataset import Dataset

    ds = Dataset()
    ds.QueryRetrieveLevel = LEVEL_PATIENT
    ds.PatientID = _patient_display_id(db, order)
    ds.PatientName = _patient_name_for(db, order)
    ds.PatientSex = ""
    ds.PatientBirthDate = ""
    return _with_charset(ds)


def build_cfind_handler(*, org_id: str | None = None, session_factory: Any = None):
    """构造 C-FIND 处理器。

    返回的是一个**生成器函数** —— pynetdicom 期望
    `EVT_C_FIND` 处理器 yield `(status, identifier)` 对。

    ## 异常隔离

    生成器里抛异常会让 **association 异常终止**，
    对端看到的是协议级错误而不是「查询失败」。

    所以所有异常都兜住，yield 一个 Failure 状态。

    ## 计数器

    `counters` 属性挂在返回的函数上，供健康检查读取。

    ## session_factory 可注入

    默认用 `SessionLocal`，测试可传指向临时库的工厂。
    """
    if session_factory is None:
        from app.core.db import SessionLocal

        session_factory = SessionLocal

    counters = {"queries": 0, "matches": 0, "errors": 0}

    def handle_find(event):  # noqa: ANN001 - pynetdicom 签名
        """C-FIND 处理器（生成器）。"""
        counters["queries"] += 1
        try:
            identifier = event.identifier
        except Exception:
            counters["errors"] += 1
            logger.exception("cfind_identifier_decode_failed")
            yield (STATUS_UNABLE_TO_PROCESS, None)
            return

        try:
            query = parse_cfind_identifier(identifier)
        except Exception:
            counters["errors"] += 1
            logger.exception("cfind_identifier_parse_failed")
            yield (STATUS_UNABLE_TO_PROCESS, None)
            return

        # SERIES 层级不支持 —— 明确告诉对端换层级，
        # 而不是返回一堆字段为空的响应。
        if query.level == LEVEL_SERIES:
            counters["errors"] += 1
            logger.warning("cfind_unsupported_level", level=query.level)
            yield (STATUS_IDENTIFIER_DOES_NOT_MATCH_SOP_CLASS, None)
            return

        # 空查询会拉全表 —— 拒绝。
        #
        # 对端如果真的想要全表，应该用 PATIENT 层级 + 分页参数；
        # 而 DICOM 的 C-FIND 没有分页，所以「全表」就是「拖垮数据库」。
        if query.is_empty:
            counters["errors"] += 1
            logger.warning("cfind_empty_query_rejected")
            yield (STATUS_UNABLE_TO_PROCESS, None)
            return

        try:
            with session_factory() as db:
                orders = query_orders(db, query)

                # **会话必须在整个 yield 期间保持打开** ——
                # `build_study_identifier` 要读患者姓名（解密 + 脱敏）。
                # 如果先 `with` 出去再 yield，会话已关闭 ->
                # `db.get(Patient, ...)` 抛
                # `ResourceClosedError`，整个查询直接失败。
                #
                # 这类 bug 很隐蔽：生成器在**第一次迭代时**才执行，
                # 写单测时如果只调 `handler(event)` 不真正迭代，
                # 就发现不了。
                if query.level == LEVEL_PATIENT:
                    seen: set[str] = set()
                    for order in orders:
                        key = order.patient_id
                        if key in seen:
                            continue
                        seen.add(key)
                        counters["matches"] += 1
                        yield (STATUS_PENDING, build_patient_identifier(db, order))
                    yield (STATUS_SUCCESS, None)
                    return

                for order in orders:
                    counters["matches"] += 1
                    yield (STATUS_PENDING, build_study_identifier(db, order))
                yield (STATUS_SUCCESS, None)
        except GeneratorExit:
            # 对端发了 C-CANCEL —— 正常退出，不要记成错误
            raise
        except Exception:
            counters["errors"] += 1
            logger.exception("cfind_handler_failed")
            yield (STATUS_OUT_OF_RESOURCES, None)
            return

    handle_find.counters = counters  # type: ignore[attr-defined]
    return handle_find
