"""DICOM C-STORE SCP（Service Class Provider）。

## 角色

PACS 是 **SCU**（Service Class User，主动发起），
我们是 **SCP**（被动接收）。PACS 把眼底照相推到我们这里。

## 三个必须做对的事

### 1. 一个坏数据集不能拖垮监听器

DICOM 数据集来自**外部网络**，格式千奇百怪。
pynetdicom 的 `handle_store` 回调抛异常会导致 association 异常终止，
但**不会**让 server 停止监听 —— 这正是我们想要的隔离。

但我们仍然要在回调里兜住所有异常并记审计日志：
否则「一张坏图导致接收失败」这件事**在日志里看不到**。

### 2. 存储路径必须防目录穿越

见 `pacs.sanitize_uid` —— UID 来自外部，不能直接拼路径。

### 3. 必须记录「谁发的」

Calling AE Title + Calling IP 要落库。
事后审计「这张图来自哪台设备」时，除了 UID 还需要这个。

## 存储上下文

SCP 的 association 处理函数是**阻塞**的（在 association 线程里跑），
所以落盘、库写入都要尽量快 —— 重活（比如触发推理）应该**丢到队列**，
由 worker 去做。这与 §8 第 5 项的队列机制是一致的。
"""

from __future__ import annotations

import contextlib
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger
from app.integration.pacs import (
    MAX_DATASET_BYTES,
    CStoreResult,
    dataset_has_required_tags,
    parse_cstore_dataset,
    write_dataset,
)

logger = get_logger(__name__)

#: 支持的 SOP Class UID。
#:
#: 视网膜照相在 DICOM 里通常是 **Secondary Capture**（.1.1.1.7），
#: 也可能是 VL Photographic Image（.1.1.1.77.1.2）——
#: 不同厂商设备差别很大，所以**多列几个**。
#:
#: 列表之外的不是硬拒绝（见 `process_dataset`），只是记一条警告 ——
#: 因为漏掉一个类的代价（整条影像链路不可用）
#: 远大于多接受一个类。
SUPPORTED_SOP_CLASSES = (
    "1.2.840.10008.5.1.4.1.1.1.1",  # Computed Radiography
    "1.2.840.10008.5.1.4.1.1.1.2",  # CT Image Storage
    "1.2.840.10008.5.1.4.1.1.1.4",  # MR Image Storage
    "1.2.840.10008.5.1.4.1.1.7",  # Secondary Capture Image Storage
    "1.2.840.10008.5.1.4.1.1.77.1.6",  # VL Endoscopic Image Storage
    "1.2.840.10008.5.1.4.1.1.77.1.2",  # VL Photographic Image Storage
)


@dataclass
class CStoreContext:
    """SCP 运行上下文。"""

    storage_root: Path
    on_image: Any = None  # Callable[[StoredImage], None]
    max_dataset_bytes: int = MAX_DATASET_BYTES

    #: 接收计数（便于健康检查与测试断言）
    accepted_count: int = 0
    rejected_count: int = 0
    error_count: int = 0


def _storage_root() -> Path:
    """影像落盘根目录。

    `settings.storage_root` 下建 `dicom/` 子目录 ——
    与普通上传的影像分开，便于单独备份/清理。
    """
    root = Path(settings.storage_root) / "dicom"
    root.mkdir(parents=True, exist_ok=True)
    return root


def build_cstore_handler(ctx: CStoreContext):
    """构造 pynetdicom 的 `handle_store` 回调。

    ## 为什么把回调单独抽出来

    pynetdicom 的 handler 需要 `event`（association）与 `dataset`。
    在测试里构造一个真实的 association 是可行的但很重。
    把**逻辑**与**pynetdicom 的接线**分开：
    - `process_dataset(...)` 是纯逻辑，可直接测
    - `build_cstore_handler(...)` 只是接线
    """

    def handle_store(event):  # noqa: ANN001 - pynetdicom 签名
        """C-STORE 处理器。

        ## 签名只有 `event` 一个参数

        pynetdicom 3.x 的 `EVT_C_STORE` 处理器只接收 **event**，
        数据集从 `event.dataset` 取。

        2.x 时代的常见写法是 `handle_store(event, dataset)`，
        在 3.x 会抛：

            TypeError: handle_store() missing 1 required positional argument

        两种写法的差别在错误信息里完全看不出来，
        只能靠跑真 association 才会暴露。
        """
        try:
            dataset = event.dataset
        except Exception:
            ctx.error_count += 1
            logger.exception("cstore_dataset_unavailable")
            return 0xC000

        try:
            # pynetdicom 3.x：requestor 挂在 association 上，不在 event 上
            assoc = getattr(event, "assoc", None)
            requestor = getattr(assoc, "requestor", None)
            result = process_dataset(
                dataset,
                ctx=ctx,
                calling_aet=getattr(requestor, "ae_title", "") or "",
                calling_ip=getattr(requestor, "address", "") or "",
            )
        except Exception:
            ctx.error_count += 1
            logger.exception("cstore_handler_exception")
            # **不重新抛出** —— 让 pynetdicom 以 C-STORE 失败回应，
            # association 正常结束。抛出去会让对端看到协议级错误，
            # 反而更难排查。
            return 0xC000  # Cannot Understand

        if result.ok:
            ctx.accepted_count += 1
            return 0x0000  # Success

        # **区分「拒绝」与「出错」** ——
        # 拒绝 = 数据不完整（PACS 发了不该收的东西，是它的问题）
        # 出错 = 我们这边处理失败（是我们的问题）
        # 两者混在一个计数器里，运维就无法判断该找谁。
        if result.status == "error":
            ctx.error_count += 1
            logger.error("cstore_error", reason=result.reason)
        else:
            ctx.rejected_count += 1
            logger.warning(
                "cstore_rejected",
                reason=result.reason,
                sop_uid=result.image.sop_instance_uid if result.image else None,
            )
        # 0xC000 = Cannot Understand —— 对端知道没存成功，会重发或报警
        return 0xC000

    return handle_store


def process_dataset(
    dataset: Any,
    *,
    ctx: CStoreContext,
    calling_aet: str = "",
    calling_ip: str = "",
) -> CStoreResult:
    """处理一个 C-STORE 数据集（**纯逻辑，可独立测试**）。"""
    meta = parse_cstore_dataset(dataset)

    ok, reason = dataset_has_required_tags(meta)
    if not ok:
        return CStoreResult(status="rejected", reason=reason)

    sop_class = meta.get("sop_class_uid", "")
    if sop_class and sop_class not in SUPPORTED_SOP_CLASSES:
        # **不静默接受**未知 SOP Class —— 但也不直接丢弃。
        # 记一条警告，标记为降级接受：真实 PACS 会发我们没列全的类，
        # 直接拒绝会让整条链路不可用。
        logger.warning("cstore_unknown_sop_class", sop_class_uid=sop_class)

    meta["calling_aet"] = calling_aet
    meta["calling_ip"] = calling_ip

    try:
        payload = _dataset_bytes(dataset)
    except Exception as exc:
        return CStoreResult(status="error", reason=f"数据集序列化失败: {exc}")

    if len(payload) > ctx.max_dataset_bytes:
        return CStoreResult(
            status="rejected",
            reason=f"数据集过大（{len(payload)} > {ctx.max_dataset_bytes} 字节）",
        )

    image = write_dataset(ctx.storage_root, meta, payload)

    if ctx.on_image is not None:
        try:
            ctx.on_image(image)
        except Exception:
            # 回调失败（通常是建单/入队失败）**不能**让影像丢失 ——
            # 影像已经落盘了，记录下来让运维能补救。
            ctx.error_count += 1
            logger.exception("cstore_on_image_callback_failed", path=image.storage_path)

    return CStoreResult(status="ok", image=image)


def _dataset_bytes(dataset: Any) -> bytes:
    """把数据集序列化为字节。

    ## 为什么绕一圈写临时文件

    pydicom 3.0 删掉了 `Dataset.as_bytes()`，
    pynetdicom 3.0 也没有 `filewriter.write_dataset()` ——
    只剩 `Dataset.save_as(filename)`。

    所以这里用 `save_as` 写临时文件再读回来。
    看着绕，但这是当前依赖版本下唯一可靠的路径。

    ## 为什么不用 `pydicom.filewriter.dcmwrite` 到 BytesIO

    `dcmwrite` 对 `FileDataset` 需要 `file_meta` 完整
    （含 `TransferSyntaxUID`），否则抛异常。
    `save_as` 走的是同一条路，但会自己补 preamble 与 file meta ——
    对我们「落盘一份可被 `dcmread` 读回的文件」的目标更合适。
    """
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".dcm", delete=True) as tmp:
        tmp_path = tmp.name
        # `save_as` 需要路径；先释放 tmp 的占用
        dataset.save_as(tmp_path, enforce_file_format=False)
        return Path(tmp_path).read_bytes()


class DicomStoreScp:
    """C-STORE SCP 服务器。

    ## 生命周期

        scp = DicomStoreScp()
        scp.start()
        ...
        scp.stop()

    `start()` 会**阻塞**在 `server.start()`（pynetdicom 的设计），
    所以实际使用时放在后台线程里，或用 `blocking=False`。
    """

    def __init__(
        self,
        *,
        aet: str | None = None,
        host: str | None = None,
        port: int | None = None,
        ctx: CStoreContext | None = None,
        handler: Any = None,
        find_handler: Any = None,
    ) -> None:
        self.aet = aet or settings.dicom_store_aet
        self.host = host if host is not None else settings.pacs_host
        self.port = port if port is not None else settings.pacs_port
        self.ctx = ctx or CStoreContext(storage_root=_storage_root())
        #: 自定义的 C-STORE 回调（不传则用协议层默认实现）。
        #: 生产环境传 `wiring.build_cstore_business_handler()` ——
        #: 它在落盘之后还会建检查单、触发推理。
        self.handler = handler
        #: 自定义的 C-FIND 回调（工作列表）。
        #: 不传则**不注册** C-FIND 上下文 ——
        #: 对端会收到「Abstract Syntax Not Supported」，
        #: 这比返回一个空列表更诚实（明确告知能力边界）。
        self.find_handler = find_handler
        self._server = None
        self._thread: threading.Thread | None = None

    def build_server(self):
        """构造 pynetdicom `StoragePresentationContexts` + `Event`。

        抽出来是为了让「服务端配置」可测 —— 不用真起 socket。

        ## 为什么用 `add_supported_context` 而不是 `build_context`

        **这是 pynetdicom 3.x 的一个隐蔽陷阱。**

        DICOM 的 UI VR 要求 UID 长度为**偶数**，所以 `set_uid()` 会给
        奇数长度的 UID 补一个**结尾 null**：

            set_uid("1.2.840.10008.5.1.4.1.1.7", ...)
            -> 长度 25 -> 27（结尾补 null）

        而 `build_context()` 走的是 `UID(abstract_syntax)` ——
        **不经过 `set_uid`，所以不补 null**（保持 25）。

        两边的 UID 于是**字符串不同**（一个带 null 一个不带），
        `negotiate_as_acceptor` 用 dict 查找：

            acceptor_contexts = {cx.abstract_syntax: cx for cx in ac_contexts}
            if ab_syntax in acceptor_contexts:   # <- False！

        永远匹配不上 -> 每一个 presentation context 都被判为
        **「Abstract Syntax Not Supported」** -> association 协商失败。

        症状：SCP 起来了、端口在听，但**任何对端都连不上**。
        而且报错完全指向不了原因（不是「UID 不匹配」，
        是「不支持这个抽象语法」）。

        `add_supported_context()` 走 `set_uid()` 路径，
        两边都用同一套规范化的 UID，才能匹配上。
        """
        from pynetdicom import AE, evt

        handler = self.handler or build_cstore_handler(self.ctx)
        ae = AE(ae_title=self.aet)
        for sop_class in SUPPORTED_SOP_CLASSES:
            ae.add_supported_context(sop_class)

        evt_handlers = [(evt.EVT_C_STORE, handler)]
        if self.find_handler is not None:
            # C-FIND 用的是**另一个 SOP Class**（查询/检索信息模型），
            # 不能加在存储类那组 context 里 ——
            # presentation context 的 abstract syntax 必须对应
            # 该服务类的语义。
            from app.integration.cfind import CFIND_SOP_CLASS_UID

            ae.add_supported_context(CFIND_SOP_CLASS_UID)
            evt_handlers.append((evt.EVT_C_FIND, self.find_handler))

        server = ae.start_server(
            (self.host, self.port),
            block=False,
            evt_handlers=evt_handlers,
        )
        return server

    def start(self) -> None:
        """启动 SCP（非阻塞）。

        ## 为什么用 `serve_forever` 而不是 `start`

        pynetdicom 3.x 的 `ThreadedAssociationServer` 是
        `socketserver.ThreadingTCPServer` 的子类 ——
        它的服务循环叫 **`serve_forever()`**，没有 `start()`。

        2.x 时代常见的 `server.start()` 写法在 3.x 会
        `AttributeError: 'ThreadedAssociationServer' object has no attribute 'start'`。
        """
        self._server = self.build_server()
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="dicom-scp", daemon=True
        )
        self._thread.start()
        logger.info("dicom_scp_started", aet=self.aet, host=self.host, port=self.port)

    def stop(self) -> None:
        """停止 SCP。"""
        if self._server is not None:
            with contextlib.suppress(Exception):
                self._server.shutdown()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        logger.info("dicom_scp_stopped")

    @property
    def bound_port(self) -> int:
        """**实际监听**的端口。

        ## 为什么需要这个属性

        构造时传 `port=0` 可以让操作系统分配一个空闲端口，
        但那时 `self.port` 仍是 0 —— 想知道真实端口只能问 server。

        这对测试尤其重要：**固定端口会在并行运行时互相冲突**。
        两个 worker 同时起 SCP、抢同一个端口，其中一个就会
        `OSError: [Errno 48] Address already in use` —— 表现为
        「偶发失败」，且失败原因与被测代码毫无关系。

        server 还没起时退回到构造时传的端口（通常也是 0）。
        """
        if self._server is not None:
            try:
                return int(self._server.socket.getsockname()[1])
            except Exception:
                pass
        return self.port

    @property
    def status(self) -> dict[str, Any]:
        """运行状态（健康检查用）。"""
        status = {
            "running": self._server is not None,
            "aet": self.aet,
            "host": self.host,
            "port": self.bound_port,
            "accepted": self.ctx.accepted_count,
            "rejected": self.ctx.rejected_count,
            "errors": self.ctx.error_count,
        }
        # C-FIND 能力与计数（只在注册了工作列表处理器时才有）
        status["cfind_enabled"] = self.find_handler is not None
        if self.find_handler is not None:
            counters = getattr(self.find_handler, "counters", None)
            if counters is not None:
                status["cfind_queries"] = counters.get("queries", 0)
                status["cfind_matches"] = counters.get("matches", 0)
                status["cfind_errors"] = counters.get("errors", 0)
        return status
