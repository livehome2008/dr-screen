"""PACS 集成（PRD §8 第 7 项）：DICOM C-STORE SCP + HL7 MLLP 监听器。

## 为什么不是「写个 adapter 就完事」

`app/integration/adapters.py` 里已有 `DicomGateway.parse_cstore()` 与
`HL7Adapter.parse_orm()` —— 但那两个只是**纯函数**：
把数据集/消息解析成字典。

真实 PACS 联调缺的是**会跑的监听器**：

- **DICOM C-STORE SCP**：PACS 主动 *push* 影像到我们（SCP = Service Class Provider）。
  我们要**监听一个端口**、完成 association 协商、接收数据集、
  落盘、建检查单、触发推理。
- **HL7 MLLP**：HIS/RIS 主动 *push* 检查申请（ORM^O01）。
  我们要监听 MLLP 端口、按帧边界切分消息、解析、建检查单。

这两者都是**长驻服务**，跟现有的「一个请求一个响应」模型不同。

## 三个设计约束

### 1. SCP 收到的每张影像都必须能追溯到「谁发的」

DICOM association 里有 Calling AE Title / Calling IP。
这两个字段要**落库** —— 否则事后无法回答
「这张眼底图是从哪台设备来的」。

### 2. 落盘路径必须防目录穿越

DICOM 的 SOP Instance UID / Study UID 来自**外部网络**。
直接拼进文件路径 = 路径穿越漏洞（`../../etc/passwd`）。
所以 UID 要先做**净化**：只保留安全字符，其余替换。

### 3. 单个坏消息不能拖垮整个监听器

PACS 侧发来的数据是**不可信的**。一条解析失败的 HL7 消息、
一个缺关键 tag 的 DICOM 数据集，都不能导致监听线程退出 ——
那等于**远程 DoS**：任何人发个垃圾包就能让整个影像接入停摆。

所以：每条消息独立 try/except，失败记审计日志然后继续。
"""

from __future__ import annotations

import contextlib
import re
import socket
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

#: DICOM UID 允许的字符集（UID 由数字与点组成）
UID_SAFE = re.compile(r"[^0-9A-Za-z._-]")

#: HL7 MLLP 帧起始符
MLLP_START = b"\x0b"
#: HL7 MLLP 帧结束符
MLLP_END = b"\x1c\x0d"

#: MLLP 默认端口
MLLP_PORT = 2575

#: 单条 HL7 消息的大小上限（字节）。
#:
#: **必须有上限** —— 否则一个恶意对端发一个不结束的帧，
#: 内存会无限增长直到 OOM。这是一条最基本的输入边界。
MAX_HL7_MESSAGE_BYTES = 8 * 1024 * 1024

#: 单个 association 允许接收的最大数据集长度（字节）
MAX_DATASET_BYTES = 512 * 1024 * 1024


def sanitize_uid(uid: str | None, *, fallback: str = "unknown") -> str:
    """净化外部来源的 UID，使其可安全用于文件路径。

    ## 为什么必须净化

    DICOM 的 SOP Instance UID 来自**外部网络**。直接拼进路径：

        storage_root / f"{sop_uid}.dcm"

    攻击者发一个 SOPInstanceUID = `../../../../etc/passwd`，
    就能写到 `storage_root` 外面去 —— **目录穿越**。

    净化规则：只保留 `[0-9A-Za-z._-]`，其余替换为 `_`。
    同时去掉开头的点（避免 `..`）。

    真实 DICOM UID 只会用数字和点，净化不会影响正常数据。
    """
    if not uid:
        return fallback
    cleaned = UID_SAFE.sub("_", str(uid)).strip("._")
    if not cleaned:
        return fallback
    # 限长，避免超长路径
    return cleaned[:128]


@dataclass
class StoredImage:
    """一次 C-STORE 接收的结果。"""

    sop_instance_uid: str
    study_instance_uid: str
    series_instance_uid: str
    patient_id: str
    patient_name: str
    laterality: str
    modality: str
    study_date: str
    study_time: str
    study_id: str
    storage_path: str
    sha256: str
    size_bytes: int
    calling_aet: str
    calling_ip: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sop_instance_uid": self.sop_instance_uid,
            "study_instance_uid": self.study_instance_uid,
            "series_instance_uid": self.series_instance_uid,
            "patient_id": self.patient_id,
            "patient_name": self.patient_name,
            "laterality": self.laterality,
            "modality": self.modality,
            "study_date": self.study_date,
            "study_time": self.study_time,
            "study_id": self.study_id,
            "storage_path": self.storage_path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "calling_aet": self.calling_aet,
            "calling_ip": self.calling_ip,
        }


@dataclass
class CStoreResult:
    """C-STORE 处理结果。"""

    status: str  # "ok" | "rejected" | "error"
    reason: str | None = None
    image: StoredImage | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _dataset_str(ds: Any, key: str, default: str = "") -> str:
    """从数据集取字符串值（pydicom 的值可能是 VR 对象）。"""
    try:
        if key not in ds:
            return default
        value = ds[key].value
        if value is None:
            return default
        if isinstance(value, (list, tuple)):
            return "\\".join(str(v) for v in value)
        return str(value)
    except Exception:
        return default


def parse_cstore_dataset(ds: Any) -> dict[str, Any]:
    """解析 C-STORE 数据集为内部元数据。

    这个函数**不碰文件系统**，只做纯解析 ——
    所以可以脱离 pynetdicom 的 association 单独测试。
    """
    return {
        "sop_instance_uid": _dataset_str(ds, "SOPInstanceUID"),
        "study_instance_uid": _dataset_str(ds, "StudyInstanceUID"),
        "series_instance_uid": _dataset_str(ds, "SeriesInstanceUID"),
        "patient_id": _dataset_str(ds, "PatientID"),
        "patient_name": _dataset_str(ds, "PatientName"),
        "laterality": _dataset_str(ds, "Laterality"),
        "modality": _dataset_str(ds, "Modality"),
        "study_date": _dataset_str(ds, "StudyDate"),
        "study_time": _dataset_str(ds, "StudyTime"),
        "study_id": _dataset_str(ds, "StudyID"),
        "sop_class_uid": _dataset_str(ds, "SOPClassUID"),
        "transfer_syntax": _dataset_str(ds, "TransferSyntaxUID"),
    }


def dataset_has_required_tags(meta: dict[str, Any]) -> tuple[bool, str]:
    """校验数据集是否含必需 tag。

    ## 为什么必须校验

    缺 SOPInstanceUID 的数据集**无法幂等** ——
    没有 UID 就无法判断「这条影像是不是已经收过」，
    重发一次就会产生一条重复记录。

    缺 PatientID 则无法建检查单（患者对不上号）。

    所以这两条是**硬性**要求，其余缺失只降级为警告。
    """
    if not meta.get("sop_instance_uid"):
        return False, "缺少 SOPInstanceUID（无法幂等去重）"
    if not meta.get("patient_id"):
        return False, "缺少 PatientID（无法关联患者）"
    return True, ""


def storage_path_for(root: Path, meta: dict[str, Any]) -> Path:
    """计算影像落盘路径（**已防目录穿越**）。

    布局：`root/<patient_id>/<study_uid>/<sop_uid>.dcm`
    """
    patient = sanitize_uid(meta.get("patient_id"), fallback="unknown-patient")
    study = sanitize_uid(meta.get("study_instance_uid"), fallback="unknown-study")
    sop = sanitize_uid(meta.get("sop_instance_uid"), fallback="unknown-sop")
    return Path(root) / patient / study / f"{sop}.dcm"


def write_dataset(root: Path, meta: dict[str, Any], payload: bytes) -> StoredImage:
    """把数据集写入对象存储，返回存储元信息。

    ## 幂等

    同一 SOP Instance UID 重复到达时**覆盖同一键** ——
    不产生重复对象，也不产生重复检查单。
    这就是 DICOM 侧的幂等键（对照 `adapters.idempotency_key`）。

    ## 本地 vs S3

    - 未配 S3：写到传入的 `root`（测试传 tmp_path；生产传 dicom/）
    - 已配 S3：走全局对象存储，`storage_path` 变成 `s3://bucket/key`
      —— api / worker 不再依赖共享卷才能读到影像
    """
    import hashlib

    from app.core.storage import S3ObjectStore, dicom_key, get_store

    patient = sanitize_uid(meta.get("patient_id"), fallback="unknown-patient")
    study = sanitize_uid(meta.get("study_instance_uid"), fallback="unknown-study")
    sop = sanitize_uid(meta.get("sop_instance_uid"), fallback="unknown-sop")

    store = get_store()
    if isinstance(store, S3ObjectStore):
        uri = store.put(
            dicom_key(patient, study, sop),
            payload,
            content_type="application/dicom",
        )
        storage_path = uri
    else:
        path = storage_path_for(root, meta)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        storage_path = str(path)

    return StoredImage(
        sop_instance_uid=meta.get("sop_instance_uid", ""),
        study_instance_uid=meta.get("study_instance_uid", ""),
        series_instance_uid=meta.get("series_instance_uid", ""),
        patient_id=meta.get("patient_id", ""),
        patient_name=meta.get("patient_name", ""),
        laterality=meta.get("laterality", ""),
        modality=meta.get("modality", ""),
        study_date=meta.get("study_date", ""),
        study_time=meta.get("study_time", ""),
        study_id=meta.get("study_id", ""),
        storage_path=storage_path,
        sha256=hashlib.sha256(payload).hexdigest(),
        size_bytes=len(payload),
        calling_aet=meta.get("calling_aet", ""),
        calling_ip=meta.get("calling_ip", ""),
    )


# ------------------------------------------------------------------
# HL7 MLLP
# ------------------------------------------------------------------


@dataclass
class MllpFrame:
    """一条 MLLP 帧。"""

    payload: bytes

    @property
    def text(self) -> str:
        return self.payload.decode("utf-8", errors="replace")


def encode_mllp(message: str) -> bytes:
    """把 HL7 消息编码成 MLLP 帧。"""
    body = message.replace("\r\n", "\r").replace("\n", "\r")
    return MLLP_START + body.encode("utf-8") + MLLP_END


class MllpFrameBuffer:
    """MLLP 帧切分器。

    ## 为什么需要它

    TCP 是**字节流**，不是消息流。一次 `recv` 可能拿到：
    - 半条消息
    - 一条半消息 + 下一条完整消息
    - 多条完整消息

    所以必须有缓冲区 + 帧边界状态机，不能假设「一次 recv = 一条消息」。

    ## 大小上限

    累积超过 `MAX_HL7_MESSAGE_BYTES` 就丢弃当前帧并进入
    「丢弃到下一个帧结束」的状态 —— 否则恶意对端发一个
    永不结束的帧就能把内存吃光。
    """

    def __init__(self, max_bytes: int = MAX_HL7_MESSAGE_BYTES) -> None:
        self._buffer = bytearray()
        self._max_bytes = max_bytes
        self._discarding = False

    def feed(self, chunk: bytes) -> list[MllpFrame]:
        """喂入一段字节，返回其中完整的帧。"""
        self._buffer.extend(chunk)
        frames: list[MllpFrame] = []

        while True:
            if self._discarding:
                # 丢弃模式：找**下一个帧起始符**，从那里恢复正常解析。
                #
                # 注意这里找的是 START 而不是 END ——
                # 找 END 会把「超长帧之后的那一帧」也一起丢掉
                # （超长帧自己的 END 在下一帧的后面）。
                # 找 START 才是「丢弃到下一帧开始」的正确语义。
                idx = self._buffer.find(MLLP_START)
                if idx == -1:
                    # 没有起始符 —— 全部丢弃，但要保留可能跨越 chunk 的起始符
                    keep = len(MLLP_START) - 1
                    if len(self._buffer) > keep:
                        del self._buffer[: len(self._buffer) - keep]
                    return frames
                del self._buffer[:idx]
                self._discarding = False
                continue

            start = self._buffer.find(MLLP_START)
            if start == -1:
                # 没有起始符 —— 丢掉噪声，但要保留可能跨越 chunk 的起始符
                if len(self._buffer) > len(MLLP_START):
                    del self._buffer[: len(self._buffer) - len(MLLP_START)]
                return frames

            if start > 0:
                # 起始符之前的字节是噪声，丢弃
                del self._buffer[:start]

            end = self._buffer.find(MLLP_END, len(MLLP_START))
            if end == -1:
                # 帧还没收全
                if len(self._buffer) > self._max_bytes:
                    logger.warning("hl7_frame_too_large", limit=self._max_bytes)
                    self._discarding = True
                    del self._buffer[:]
                return frames

            payload = bytes(self._buffer[len(MLLP_START) : end])
            del self._buffer[: end + len(MLLP_END)]
            frames.append(MllpFrame(payload=payload))

    @property
    def pending_bytes(self) -> int:
        return len(self._buffer)


#: HL7 v2.5.1 ORM（检查申请）的字段位置映射。
#:
#: **为什么要做成可覆盖的映射表** —— 不同 HIS 对同一消息的字段填充
#: 差异很大，尤其是「申请科室」这种非标准位置。
#: 硬编码位置在换一家 HIS 时就会**静默取到空值**：
#: 检查单建出来了，科室是空的，没人发现。
#:
#: 位置用「字段序号」表示（不含段名，MSH 特殊，见下）。
#: 覆盖方式：`HL7_FIELD_POSITIONS["apply_department"] = 18`。
HL7_FIELD_POSITIONS: dict[str, int] = {
    # OBR 段
    "order_no": 2,  # OBR-2 放置号（申请号）
    "item": 4,  # OBR-4 通用服务标识
    "priority": 5,  # OBR-5 优先级
    "order_datetime": 6,  # OBR-6 申请时间
    "apply_doctor": 16,  # OBR-16 申请医生
    "apply_department": 19,  # OBR-19 申请提供者科别（v2.5.1）
    # ORC 段
    "orc_order_no": 4,  # ORC-5 订单号（fields[4]，ORC-1 是控制码）
    "orc_department": 16,  # ORC-17 订购提供者（科室）
}


def parse_hl7_message(message: str) -> dict[str, Any]:
    """解析 HL7 v2.x 消息为字段字典。

    ## 为什么要比 `adapters.HL7Adapter.parse_orm` 更细

    `parse_orm` 只取 PID 与 OBR 的几个字段，而且**位置写死**。
    真实 HIS 发来的消息里，眼别、申请科室、检查项目、
    紧急标志都在别的位置。

    眼别尤其重要 —— DR 筛查是**双眼**的检查，
    眼别错配会导致两只眼的影像被算成同一只。

    ## MSH 的位置偏移

    HL7 的 MSH-1 就是字段分隔符本身，所以 `split("|")` 之后
    `fields[0]` = "MSH"，`fields[1]` = MSH-2（编码字符），
    `fields[8]` = MSH-9（消息类型）。
    **其他段没有这个偏移** —— PID-3 就是 `fields[3]`。
    这个不对称是 HL7 的历史包袱，很容易写错。
    """
    segments: list[dict[str, list[str]]] = []
    # 段分隔符归一化：HL7 标准是 CR，但有些 HIS 发 LF 或 CRLF。
    # 必须**先**把 CRLF 归一成 CR，再把裸 LF 归一成 CR ——
    # 顺序反了会得到 "CR CR"（双段分隔符），切出空段。
    normalized = message.replace("\r\n", "\r").replace("\n", "\r")
    raw_segments = [s for s in normalized.split("\r") if s.strip()]

    for raw in raw_segments:
        fields = raw.split("|")
        tag = fields[0].strip()
        # 段名必须是 3 个大写字母 —— 过滤掉"整段都是垃圾"的情况。
        # 否则 "not a hl7 message" 会被当成一个叫
        # "not a hl7 message" 的段，后续按未知段处理。
        if len(tag) != 3 or not tag.isalpha() or not tag.isupper():
            continue
        segments.append({tag: fields})

    result: dict[str, Any] = {
        "segments": segments,
        "message_type": "",
        "patient_id": "",
        "patient_name": "",
        "patient_id_list": [],
        "order_no": "",
        "item_code": "",
        "item_name": "",
        "laterality": "",
        "apply_department": "",
        "apply_doctor": "",
        "priority": "",
        "order_datetime": "",
    }

    def _field(fields: list[str], index: int) -> str:
        """取指定序号的字段（越界返回空串）。"""
        if index < 0 or index >= len(fields):
            return ""
        return fields[index].strip()

    def _component(value: str, index: int) -> str:
        """取组件（`^` 分隔）的第 index 个。"""
        if not value:
            return ""
        comps = value.split("^")
        return comps[index].strip() if index < len(comps) else ""

    for seg in segments:
        tag, fields = next(iter(seg.items()))

        if tag == "MSH":
            # MSH-9 消息类型：ORM^O01
            # 注意 MSH 的偏移 —— fields[8] 才是 MSH-9。
            if len(fields) > 8:
                result["message_type"] = _component(fields[8], 0)

        elif tag == "PID":
            # PID-3 患者标识列表（可能有多个，用 ~ 分隔）
            pid3 = _field(fields, 3)
            if pid3:
                ids = [c for c in pid3.split("~") if c]
                result["patient_id_list"] = [_component(i, 0) for i in ids]
                result["patient_id"] = (
                    result["patient_id_list"][0] if result["patient_id_list"] else ""
                )
            # PID-5 姓名：姓^名^中间名^前缀^后缀
            pid5 = _field(fields, 5)
            if pid5:
                result["patient_name"] = pid5.replace("^", " ").strip()

        elif tag == "OBR":
            # OBR-2 放置号（申请号）；有些 HIS 只填 OBR-3 填充号
            obr2 = _component(_field(fields, HL7_FIELD_POSITIONS["order_no"]), 0)
            obr3 = _component(_field(fields, 3), 0)
            # **只在有值时覆盖** —— OBR 段常常把申请号留空，
            # 无条件覆盖会把 ORC 段已经解析出的订单号**抹成空串**。
            # 症状极隐蔽：检查单建出来了，订单号是空的。
            obr_order_no = obr2 or obr3
            if obr_order_no:
                result["order_no"] = obr_order_no

            # OBR-4 通用服务标识：Code^Text^CodingSystem^Laterality
            item = _field(fields, HL7_FIELD_POSITIONS["item"])
            result["item_code"] = _component(item, 0)
            result["item_name"] = _component(item, 1)
            # 眼别：OBR-4 的第 4 个组件
            result["laterality"] = _component(item, 3)

            result["priority"] = _field(fields, HL7_FIELD_POSITIONS["priority"])
            result["order_datetime"] = _field(fields, HL7_FIELD_POSITIONS["order_datetime"])
            result["apply_doctor"] = _component(
                _field(fields, HL7_FIELD_POSITIONS["apply_doctor"]), 0
            )
            dept = _field(fields, HL7_FIELD_POSITIONS["apply_department"])
            result["apply_department"] = _component(dept, 0) or dept

        elif tag == "ORC":
            result["order_control_code"] = _field(fields, 1)
            if not result["order_no"]:
                result["order_no"] = _component(
                    _field(fields, HL7_FIELD_POSITIONS["orc_order_no"]), 0
                )
            dept = _field(fields, HL7_FIELD_POSITIONS["orc_department"])
            if dept and not result["apply_department"]:
                result["apply_department"] = _component(dept, 0) or dept

    # OBR 没有科室时，用 ORC 的兜底（ORC 在 OBR 之前，
    # 所以上面的循环里 ORC 先执行，这里补上）
    if not result["apply_department"]:
        for seg in segments:
            tag, fields = next(iter(seg.items()))
            if tag == "ORC":
                dept = _field(fields, HL7_FIELD_POSITIONS["orc_department"])
                result["apply_department"] = _component(dept, 0) or dept
                break

    return result


def map_laterality(value: str) -> str:
    """把 HL7 眼别映射到**解剖学层面**的眼别（OD/OS/OU）。

    HL7 用 `L` / `R` / `B` / `O`；这里输出 `OD`/`OS`/`OU`/`UNKNOWN`。

    ## 注意：这**不是**数据库枚举的值

    `app.models.entities.Laterality` 用的是 **DICOM 风格**的
    `R` / `L` / `U`（因为 DICOM 的 `Laterality` tag 就是这三个值）。

    两套表示同时存在，所以需要 `to_internal_eye()` 做转换 ——
    直接把 `map_laterality` 的输出塞进 `Laterality(...)` 会抛
    `ValueError: 'OD' is not a valid Laterality`。

    这是一个**很容易踩**的坑：映射函数写对了、单测也过了，
    但一接数据库就炸 —— 因为两层用了不同的词汇表。
    """
    v = (value or "").strip().upper()
    if v in ("L", "OD"):
        return "OD"
    if v in ("R", "OS"):
        return "OS"
    if v in ("B", "OU"):
        return "OU"
    return "UNKNOWN"


def to_internal_eye(value: str) -> str:
    """把眼别映射到 `Laterality` 枚举的**值**（`L` / `R` / `U`）。

    这是 HL7/DICOM 表示与数据库枚举之间**唯一**的转换点。

    ## 为什么 `OU`（双眼）映射成 `U`（未知）

    `Laterality` 枚举只有 `R`/`L`/`U` 三个值，没有「双眼」。

    而 DR 筛查是**按单眼**出结论的 —— 双眼检查会产生**两条** finding。
    一张 `OU` 的影像本身无法区分是左眼还是右眼拍的
    （有些设备直接标 `B`），所以只能标 `U`（未知）。

    标错的代价：把右眼的图当成左眼，结论直接串掉。
    标 `U` 的代价：后续人工确认眼别 —— **可接受**。
    """
    mapped = map_laterality(value)
    if mapped == "OD":
        return "L"
    if mapped == "OS":
        return "R"
    return "U"


def map_priority(value: str) -> int:
    """把 HL7 优先级映射到内部 priority（0 最低）。

    HL7 常用 `S`/`STAT`（急）、`A`/`URGENT`、`R`/`ROUTINE`。
    """
    v = (value or "").strip().upper()
    if v in ("S", "STAT", "A", "URGENT"):
        return 2
    if v in ("R", "ROUTINE", "N", "NORMAL"):
        return 0
    return 1


# ------------------------------------------------------------------
# 监听器
# ------------------------------------------------------------------


class MllpListener:
    """HL7 MLLP 监听器。

    每次连接处理一条消息（或多条），然后关闭 ——
    与真实 HIS 的行为一致（HL7 通常是短连接）。

    ## 必须回 ACK

    **HL7 协议要求每条请求消息都有一条 ACK 回应。**
    HIS 发出 ORM^O01 后会等 ACK 才继续；收不到 ACK 的 HIS
    会把消息重发（通常重试 3~5 次），或者干脆把这条申请标成
    「传输失败」从自己的工作列表里移走。

    这意味着：**不回 ACK 不是「少了个功能」，而是「对方看不到我们的申请」**。
    检查单在 HIS 里显示已发送、在我们系统里根本不存在 ——
    而且没有任何报错，只有业务人员发现「怎么一直没人接单」。

    所以 `on_message` 的返回值有明确语义：
    - 返回 `str` -> 作为 ACK 正文回发（自动加 MLLP 帧）
    - 返回 `None` -> 不回 ACK

    **回调抛异常不会导致监听器退出** ——
    这是「不可信输入不能拖垮服务」的具体落实。
    """

    def __init__(
        self,
        on_message,
        *,
        host: str = "0.0.0.0",
        port: int = MLLP_PORT,
        max_bytes: int = MAX_HL7_MESSAGE_BYTES,
    ) -> None:
        self.on_message = on_message
        self.host = host
        self.port = port
        self.max_bytes = max_bytes
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self.received_count = 0
        self.error_count = 0
        #: 已成功回发的 ACK 计数
        self.ack_count = 0

    def start(self) -> None:
        """启动监听（后台线程）。"""
        if self._running:
            return
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind((self.host, self.port))
        self._server.listen(16)
        self._server.settimeout(0.5)
        self._running = True
        self._thread = threading.Thread(target=self._serve, name="mllp-listener", daemon=True)
        self._thread.start()
        logger.info("mllp_listener_started", host=self.host, port=self.port)

    def stop(self) -> None:
        """停止监听。"""
        self._running = False
        if self._server is not None:
            with contextlib.suppress(Exception):
                self._server.close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        logger.info("mllp_listener_stopped")

    def _serve(self) -> None:
        while self._running:
            try:
                conn, addr = self._server.accept()
            except TimeoutError:
                continue
            except OSError:
                if self._running:
                    logger.warning("mllp_accept_failed")
                break
            threading.Thread(target=self._handle_conn, args=(conn, addr), daemon=True).start()

    def _handle_conn(self, conn: socket.socket, addr) -> None:
        buffer = MllpFrameBuffer(self.max_bytes)
        try:
            conn.settimeout(30)
            while self._running:
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    break
                except OSError:
                    break
                if not chunk:
                    break
                for frame in buffer.feed(chunk):
                    ack = self._deliver(frame)
                    if ack is not None:
                        self._send_ack(conn, ack)
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    def _deliver(self, frame: MllpFrame) -> str | None:
        """把一帧交给回调 —— **异常被隔离**。

        返回要回发的 ACK 正文；`None` 表示不回 ACK。
        回调异常时回一条 `AE`（应用错误）——
        HIS 拿到明确的错误 ACK 会停止重试；
        收不到任何回应才会一直重试。
        """
        self.received_count += 1
        try:
            result = self.on_message(frame.text)
        except Exception:
            self.error_count += 1
            logger.exception("hl7_message_handler_failed")
            return build_ack(frame.text, code="AE", text="内部错误")
        if isinstance(result, str):
            return result
        return None

    def _send_ack(self, conn: socket.socket, ack: str) -> None:
        """回发 ACK（失败不致命）。"""
        try:
            conn.sendall(encode_mllp(ack))
            self.ack_count += 1
        except OSError:
            # 对端已经关闭 —— 不是致命错误（HL7 允许对端不等 ACK）
            logger.warning("hl7_ack_send_failed")


def build_ack(message: str, *, code: str = "AA", text: str = "") -> str:
    """构造 HL7 ACK 消息。

    HL7 要求对每条请求回 ACK。`AA` = 应用接受，
    `AE` = 应用错误。
    """
    parsed = parse_hl7_message(message)
    control_id = ""
    for seg in parsed["segments"]:
        tag, fields = next(iter(seg.items()))
        if tag == "MSH" and len(fields) > 9:
            control_id = fields[9]
    ts = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    return (
        f"MSH|^~\\&|{settings.hl7_facility}|{settings.hl7_facility}|"
        f"{settings.hl7_facility}|{settings.hl7_facility}|{ts}||"
        f"ACK^O01|{control_id or 'ACK'}|P|2.5.1\r"
        f"MSA|{code}|{control_id or 'ACK'}|{text}\r"
    )
