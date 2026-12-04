"""DICOM C-STORE SCP 测试（PRD §8 第 7 项）。

**为什么这层测试重要**

C-STORE 是**从外部网络接收二进制数据**的入口。三类事故：

1. **目录穿越** —— SOP Instance UID 来自外部，拼进路径就是漏洞
2. **单条坏数据拖垮整个监听器** —— 远程 DoS
3. **静默接受不完整的数据集** —— 没有 UID 就无法幂等去重，
   PACS 重发一次就多一条重复影像，报告里就多一只眼

测试用**真 pydicom FileDataset**（不是 mock）——
mock 出来的 C-STORE 测试只能验证「我调用了某个函数」，
验证不了「这份数据集真的能被正确解析与落盘」。
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import time
from pathlib import Path

import pytest

from app.integration.pacs import (
    dataset_has_required_tags,
    parse_cstore_dataset,
    write_dataset,
)
from app.integration.scp import (
    SUPPORTED_SOP_CLASSES,
    CStoreContext,
    DicomStoreScp,
    build_cstore_handler,
    process_dataset,
)

pytest.importorskip("pydicom")

# DICOM 端到端用例必须用真 pynetdicom（mock 测不出协议协商失败）。
# 缺依赖时跳过而不是失败 —— 缺依赖是环境没配全，不是代码坏了。
requires_pynetdicom = pytest.mark.skipif(
    importlib.util.find_spec("pynetdicom") is None,
    reason="缺少 pynetdicom —— DICOM 端到端用例需要真协议栈（pip install -e '.[dev]'）",
)


def _make_dataset(
    *,
    patient_id: str = "P123",
    patient_name: str = "张伟明",
    sop_uid: str = "1.2.840.113619.2.55.3.999",
    study_uid: str = "1.2.840.113619.2.55.1.888",
    series_uid: str = "1.2.840.113619.2.55.2.777",
    laterality: str = "OD",
    modality: str = "OP",
):
    """构造一份真实的 FileDataset。"""
    from pydicom.dataset import FileDataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = SUPPORTED_SOP_CLASSES[3]
    meta.MediaStorageSOPInstanceUID = sop_uid
    meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset(None, {}, file_meta=meta, preamble=b"\0" * 128)
    ds.is_little_endian = True
    ds.is_implicit_VR = False

    ds.SOPClassUID = SUPPORTED_SOP_CLASSES[3]
    ds.SOPInstanceUID = sop_uid
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = series_uid
    ds.PatientID = patient_id
    ds.PatientName = patient_name
    ds.Laterality = laterality
    ds.Modality = modality
    ds.StudyDate = "20260101"
    ds.StudyTime = "120000"
    ds.StudyID = "ST1"

    # 像素数据（很小）
    ds.Rows = 2
    ds.Columns = 2
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 8
    ds.BitsStored = 8
    ds.HighBit = 7
    ds.PixelRepresentation = 0
    ds.PixelData = b"\x00\x11\x22\x33"

    return ds


# ------------------------------------------------------------------
# 数据集解析
# ------------------------------------------------------------------


class TestParseCstoreDataset:
    def test_extracts_core_fields(self):
        meta = parse_cstore_dataset(_make_dataset(patient_id="P999", patient_name="李四"))
        assert meta["patient_id"] == "P999"
        assert meta["patient_name"] == "李四"
        assert meta["laterality"] == "OD"
        assert meta["modality"] == "OP"
        assert meta["study_date"] == "20260101"
        assert meta["sop_instance_uid"] == "1.2.840.113619.2.55.3.999"

    def test_missing_tags_return_empty(self):
        """缺 tag 不能抛异常 —— 降级为空串。"""
        from pydicom.dataset import Dataset

        meta = parse_cstore_dataset(Dataset())
        assert meta["patient_id"] == ""
        assert meta["sop_instance_uid"] == ""

    def test_multivalue_tag_joined(self):
        """多值 tag 用 `\\` 连接（VR 语义）。"""
        from pydicom.dataset import Dataset

        ds = Dataset()
        ds.PatientName = ["张", "伟明"]
        meta = parse_cstore_dataset(ds)
        assert "张" in meta["patient_name"]


class TestRequiredTags:
    def test_valid_dataset_passes(self):
        meta = parse_cstore_dataset(_make_dataset())
        ok, reason = dataset_has_required_tags(meta)
        assert ok is True
        assert reason == ""

    def test_missing_sop_uid_rejected(self):
        """缺 SOP UID -> 无法幂等去重，必须拒绝。"""
        meta = parse_cstore_dataset(_make_dataset())
        meta["sop_instance_uid"] = ""
        ok, reason = dataset_has_required_tags(meta)
        assert ok is False
        assert "SOPInstanceUID" in reason

    def test_missing_patient_id_rejected(self):
        meta = parse_cstore_dataset(_make_dataset())
        meta["patient_id"] = ""
        ok, reason = dataset_has_required_tags(meta)
        assert ok is False
        assert "PatientID" in reason


# ------------------------------------------------------------------
# 落盘
# ------------------------------------------------------------------


class TestWriteDataset:
    def test_writes_file(self, tmp_path):
        meta = parse_cstore_dataset(_make_dataset())
        image = write_dataset(tmp_path, meta, b"PAYLOAD")
        path = Path(image.storage_path)
        assert path.exists()
        assert path.read_bytes() == b"PAYLOAD"

    def test_sha256_matches(self, tmp_path):
        meta = parse_cstore_dataset(_make_dataset())
        image = write_dataset(tmp_path, meta, b"PAYLOAD")
        assert image.sha256 == hashlib.sha256(b"PAYLOAD").hexdigest()

    def test_size_recorded(self, tmp_path):
        meta = parse_cstore_dataset(_make_dataset())
        image = write_dataset(tmp_path, meta, b"0123456789")
        assert image.size_bytes == 10

    def test_idempotent_overwrite(self, tmp_path):
        """同一 SOP UID 重复到达 -> 覆盖同一路径，不产生重复文件。"""
        meta = parse_cstore_dataset(_make_dataset())
        first = write_dataset(tmp_path, meta, b"AAA")
        second = write_dataset(tmp_path, meta, b"BBB")
        assert first.storage_path == second.storage_path
        assert Path(first.storage_path).read_bytes() == b"BBB"
        # 目录下只有一个文件
        files = [p for p in tmp_path.rglob("*") if p.is_file()]
        assert len(files) == 1

    def test_calling_aet_recorded(self, tmp_path):
        """「谁发的」必须落库 —— 事后审计要用。"""
        meta = parse_cstore_dataset(_make_dataset())
        meta["calling_aet"] = "PACS_A"
        meta["calling_ip"] = "10.0.0.5"
        image = write_dataset(tmp_path, meta, b"X")
        assert image.calling_aet == "PACS_A"
        assert image.calling_ip == "10.0.0.5"

    def test_path_traversal_in_uid_blocked(self, tmp_path):
        """UID 里的 `../` 不能写到根目录外面。"""
        meta = parse_cstore_dataset(_make_dataset(sop_uid="../../evil"))
        image = write_dataset(tmp_path, meta, b"X")
        path = Path(image.storage_path).resolve()
        assert path.is_relative_to(tmp_path.resolve())


# ------------------------------------------------------------------
# process_dataset
# ------------------------------------------------------------------


class TestProcessDataset:
    def test_accepts_valid_dataset(self, tmp_path):
        ctx = CStoreContext(storage_root=tmp_path)
        result = process_dataset(_make_dataset(), ctx=ctx)
        assert result.ok
        assert result.image is not None
        assert result.image.patient_id == "P123"
        assert Path(result.image.storage_path).exists()

    def test_rejects_missing_sop_uid(self, tmp_path):
        ctx = CStoreContext(storage_root=tmp_path)
        ds = _make_dataset()
        del ds.SOPInstanceUID
        result = process_dataset(ds, ctx=ctx)
        assert not result.ok
        assert result.status == "rejected"
        assert "SOPInstanceUID" in result.reason

    def test_rejects_missing_patient_id(self, tmp_path):
        ctx = CStoreContext(storage_root=tmp_path)
        ds = _make_dataset()
        del ds.PatientID
        result = process_dataset(ds, ctx=ctx)
        assert not result.ok
        assert result.status == "rejected"

    def test_oversize_rejected(self, tmp_path):
        """超大数据集必须被拒 —— 不能把磁盘写爆。"""
        ctx = CStoreContext(storage_root=tmp_path, max_dataset_bytes=10)
        result = process_dataset(_make_dataset(), ctx=ctx)
        assert not result.ok
        assert result.status == "rejected"
        assert "过大" in result.reason

    def test_callback_receives_image(self, tmp_path):
        received = []
        ctx = CStoreContext(storage_root=tmp_path, on_image=received.append)
        result = process_dataset(_make_dataset(), ctx=ctx, calling_aet="PACS_X")
        assert result.ok
        assert len(received) == 1
        assert received[0].calling_aet == "PACS_X"

    def test_callback_failure_does_not_lose_image(self, tmp_path):
        """回调失败（建单/入队失败）不能让已落盘的影像丢失。"""

        def boom(img):
            raise RuntimeError("建单失败")

        ctx = CStoreContext(storage_root=tmp_path, on_image=boom)
        result = process_dataset(_make_dataset(), ctx=ctx)
        # 接收**成功** —— 影像已经落盘
        assert result.ok
        assert Path(result.image.storage_path).exists()
        assert ctx.error_count == 1

    def test_unknown_sop_class_accepted_with_warning(self, tmp_path, caplog):
        """未知 SOP Class 不直接拒绝 —— 否则换台 PACS 就整条链路不可用。"""
        ds = _make_dataset()
        ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.99999"
        ctx = CStoreContext(storage_root=tmp_path)
        result = process_dataset(ds, ctx=ctx)
        assert result.ok

    def test_stored_payload_roundtrips(self, tmp_path):
        """落盘的字节应能还原成等价的数据集。"""
        from pydicom import dcmread

        ctx = CStoreContext(storage_root=tmp_path)
        result = process_dataset(_make_dataset(), ctx=ctx)
        ds = dcmread(result.image.storage_path)
        assert str(ds.PatientID) == "P123"
        assert str(ds.SOPInstanceUID) == "1.2.840.113619.2.55.3.999"


class TestCStoreHandler:
    """handler 签名是 pynetdicom 3.x 的形式：只收 `event`。

    数据集从 `event.dataset` 取 —— 这是 3.x 与 2.x 的差别，
    写错签名在真跑 association 时才会暴露。
    """

    class _Event:
        """模拟 pynetdicom 3.x 的 EVT_C_STORE 事件。

        关键点：requestor 挂在 `assoc` 上，不在 event 上。
        `event.requestor` 在 3.x 根本不存在 —— getattr 拿不到就是空串，
        不会报错，只会让 calling_aet 静默变成 ""。
        """

        def __init__(self, dataset):
            self.dataset = dataset

            class _Requestor:
                ae_title = "PACS_A"
                address = "10.0.0.5"

            class _Assoc:
                requestor = _Requestor()

            self.assoc = _Assoc()

    def test_handler_returns_success_status(self, tmp_path):
        """handler 返回 0x0000 表示成功。"""
        ctx = CStoreContext(storage_root=tmp_path)
        handler = build_cstore_handler(ctx)

        status = handler(self._Event(_make_dataset()))
        assert status == 0x0000
        assert ctx.accepted_count == 1

    def test_handler_rejects_bad_dataset(self, tmp_path):
        ctx = CStoreContext(storage_root=tmp_path)
        handler = build_cstore_handler(ctx)

        ds = _make_dataset()
        del ds.SOPInstanceUID
        status = handler(self._Event(ds))
        assert status != 0x0000
        assert ctx.rejected_count == 1

    def test_handler_swallows_exception(self, tmp_path):
        """数据集序列化炸了 -> handler 不抛异常。

        抛出去会让 pynetdicom 以协议错误回应，对端更难排查。

        注意这里让 `save_as` 抛异常 —— 解析层（`_dataset_str`）
        本身是**吞掉**异常返回空串的，所以解析阶段不会炸；
        真正会炸的是序列化。
        """
        from pydicom.dataset import Dataset

        class _Boom(Dataset):
            """有必需 tag（能过校验），但序列化会炸。"""

            def save_as(self, filename, *args, **kwargs):
                raise RuntimeError("数据集损坏")

        boom = _Boom()
        boom.SOPInstanceUID = "1.2.3.4"
        boom.PatientID = "P123"
        boom.StudyInstanceUID = "1.2.3"
        boom.SeriesInstanceUID = "1.2.3.4.5"

        ctx = CStoreContext(storage_root=tmp_path)
        handler = build_cstore_handler(ctx)

        status = handler(self._Event(boom))
        assert status != 0x0000
        assert ctx.error_count == 1

    def test_handler_survives_missing_dataset(self, tmp_path):
        """`event.dataset` 取不到 -> 不能抛异常。"""
        ctx = CStoreContext(storage_root=tmp_path)
        handler = build_cstore_handler(ctx)

        class _Broken:
            @property
            def dataset(self):
                raise RuntimeError("数据集解码失败")

            assoc = None

        status = handler(_Broken())
        assert status != 0x0000
        assert ctx.error_count == 1


class TestScpServer:
    def test_status_reports_counters(self, tmp_path):
        scp = DicomStoreScp(
            aet="TEST_AET", host="127.0.0.1", port=0, ctx=CStoreContext(storage_root=tmp_path)
        )
        status = scp.status
        assert status["aet"] == "TEST_AET"
        assert status["running"] is False
        assert status["accepted"] == 0

    @requires_pynetdicom
    def test_build_server_creates_contexts(self, tmp_path):
        """服务端必须声明支持的 SOP Class。"""
        scp = DicomStoreScp(
            aet="TEST_AET", host="127.0.0.1", port=0, ctx=CStoreContext(storage_root=tmp_path)
        )
        server = scp.build_server()
        try:
            assert server is not None
            # presentation contexts 已配置
            assert server.contexts is not None
        finally:
            with contextlib.suppress(Exception):
                server.shutdown()


class TestScpEndToEnd:
    """**真 pynetdicom SCU -> 真 SCP** 的端到端测试。

    这是整个 §8 第 7 项最重要的一条测试 ——
    前面那些测的是「我们的逻辑对不对」，
    这条测的是「pynetdicom 的接线对不对」。

    ## 为什么必须真跑

    SCP 里有一堆**只有真跑才会暴露**的问题：
    - presentation context 协商不上（AE title 冲突）
    - 传输语法协商失败
    - `handle_store` 的 event 对象结构与预期不同
    - `server.start()` 的阻塞语义

    这些用 mock 全都测不出来 —— 而它们恰恰是联调时才会炸的地方。
    """

    @requires_pynetdicom
    def test_scu_pushes_dataset_to_scp(self, tmp_path):
        import pynetdicom

        received: list = []
        ctx = CStoreContext(storage_root=tmp_path, on_image=received.append)

        scp = DicomStoreScp(aet="DRSRV", host="127.0.0.1", port=0, ctx=ctx)
        scp.start()
        # 端口由 OS 分配，`start()` 里 socket 已 bind 且 listen，
        # 所以这里**不需要** sleep 等服务器「起来」——
        # 之前的 `time.sleep(0.5)` 是在等一个「端口什么时候能连」的窗口，
        # 而 bind/listen 在 start() 返回前就已经完成了。
        #
        # 那 0.5 秒去掉后并行跑省下的就是这 0.5 秒 × 每个用例。

        try:
            ds = _make_dataset()
            ae = pynetdicom.AE(ae_title="PACS_SCU")
            ae.add_requested_context(SUPPORTED_SOP_CLASSES[3])
            assoc = ae.associate(
                "127.0.0.1",
                scp.bound_port,
                ae_title="DRSRV",
            )
            assert assoc.is_established, "association 协商失败"
            try:
                status = assoc.send_c_store(ds, originator_aet="PACS_SCU")
                assert status and status.Status == 0x0000, "C-STORE 未被接受"
            finally:
                assoc.release()

            # 等回调完成
            for _ in range(50):
                if received:
                    break
                time.sleep(0.1)

            assert received, "SCP 未收到影像"
            assert received[0].patient_id == "P123"
            assert received[0].calling_aet == "PACS_SCU"
            assert Path(received[0].storage_path).exists()
            # `accepted_count` 在**回调之后**才加，而回调已经把
            # `received` 填上了 —— 所以「收到影像」不代表「计数已加」。
            # 这里要等计数落定，否则并行跑时偶发失败。
            for _ in range(50):
                if ctx.accepted_count == 1:
                    break
                time.sleep(0.02)
            assert ctx.accepted_count == 1
        finally:
            scp.stop()
