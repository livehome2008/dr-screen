"""PACS 集成测试（PRD §8 第 7 项）。

**为什么这层测试重要**

PACS 是**唯一从不可信外部网络接收数据**的入口。
两个方向的坏数据都可能进来：

- **DICOM**：数据集来自 PACS，字段可能缺失、UID 可能含路径穿越字符、
  文件可能超大
- **HL7**：消息来自 HIS，帧边界可能错乱、消息可能永不结束、
  字段可能缺失

这类代码的典型事故形态是**静默降级**：
一条坏数据让整个接入停摆，或者让目录穿越写出去，
或者让内存被吃光。测试要钉住这些。

## 覆盖策略

**纯逻辑直接测，协议接线靠真 socket 验**：

- `MllpFrameBuffer` / `parse_hl7_message` / `sanitize_uid` 等纯函数直接测
- `MllpListener` 用**真 socket** 发真字节，验帧切分与异常隔离
- `process_dataset` 用**真 pydicom 数据集**（FileDataset），
  不 mock —— mock 出来的 C-STORE 测试价值有限
"""

from __future__ import annotations

import socket
import time

import pytest

from app.integration.pacs import (
    MAX_HL7_MESSAGE_BYTES,
    MLLP_END,
    MLLP_START,
    MllpFrameBuffer,
    MllpListener,
    build_ack,
    encode_mllp,
    map_laterality,
    map_priority,
    parse_hl7_message,
    sanitize_uid,
    storage_path_for,
)

# ------------------------------------------------------------------
# UID 净化（目录穿越防线）
# ------------------------------------------------------------------


class TestSanitizeUid:
    """外部来源的 UID 必须净化后才能进路径。"""

    def test_normal_uid_unchanged(self):
        assert sanitize_uid("1.2.840.113619.2.55.3.1234567890") == (
            "1.2.840.113619.2.55.3.1234567890"
        )

    def test_path_traversal_stripped(self):
        """目录穿越必须被阻断。"""
        cleaned = sanitize_uid("../../../../etc/passwd")
        assert "/" not in cleaned
        assert ".." not in cleaned
        assert cleaned == "etc_passwd"

    def test_absolute_path_stripped(self):
        cleaned = sanitize_uid("/etc/shadow")
        assert not cleaned.startswith("/")

    def test_null_byte_stripped(self):
        cleaned = sanitize_uid("a\x00b")
        assert "\x00" not in cleaned

    def test_empty_returns_fallback(self):
        assert sanitize_uid("") == "unknown"
        assert sanitize_uid(None) == "unknown"

    def test_only_dots_returns_fallback(self):
        """全是点的情况不能变成空路径。"""
        assert sanitize_uid("...") == "unknown"

    def test_length_capped(self):
        assert len(sanitize_uid("a" * 500)) <= 128

    def test_leading_dot_removed(self):
        """开头的点要去掉，避免 `..` 形态。"""
        assert not sanitize_uid(".hidden").startswith(".")

    def test_unicode_stripped(self):
        """非 ASCII 字符被替换 —— 文件名要可移植。"""
        cleaned = sanitize_uid("患者^数据")
        assert cleaned.isascii()


class TestStoragePath:
    def test_path_is_under_root(self, tmp_path):
        meta = {
            "patient_id": "../../etc",
            "study_instance_uid": "1.2.3",
            "sop_instance_uid": "1.2.3.4",
        }
        path = storage_path_for(tmp_path, meta)
        assert path.resolve().is_relative_to(tmp_path.resolve())

    def test_filename_is_sanitized(self, tmp_path):
        meta = {
            "patient_id": "P1",
            "study_instance_uid": "S1",
            "sop_instance_uid": "../../evil",
        }
        path = storage_path_for(tmp_path, meta)
        assert path.parent == tmp_path / "P1" / "S1"
        assert "/" not in path.name


# ------------------------------------------------------------------
# MLLP 帧切分
# ------------------------------------------------------------------


class TestMllpFrameBuffer:
    """TCP 是字节流，不是消息流。"""

    def test_single_frame(self):
        buf = MllpFrameBuffer()
        frames = buf.feed(MLLP_START + b"MSG" + MLLP_END)
        assert len(frames) == 1
        assert frames[0].payload == b"MSG"

    def test_split_across_chunks(self):
        """一条消息被切成两半 —— 必须能拼回来。"""
        buf = MllpFrameBuffer()
        assert buf.feed(MLLP_START + b"MS") == []
        frames = buf.feed(b"G" + MLLP_END)
        assert len(frames) == 1
        assert frames[0].payload == b"MSG"

    def test_byte_by_byte(self):
        """逐字节喂 —— 最坏情况的分片。"""
        buf = MllpFrameBuffer()
        data = MLLP_START + b"HELLO" + MLLP_END
        frames = []
        for i in range(len(data)):
            frames.extend(buf.feed(data[i : i + 1]))
        assert len(frames) == 1
        assert frames[0].payload == b"HELLO"

    def test_two_frames_one_chunk(self):
        buf = MllpFrameBuffer()
        frames = buf.feed(MLLP_START + b"A" + MLLP_END + MLLP_START + b"B" + MLLP_END)
        assert [f.payload for f in frames] == [b"A", b"B"]

    def test_noise_before_start_discarded(self):
        """帧起始符之前的垃圾字节要丢掉。"""
        buf = MllpFrameBuffer()
        frames = buf.feed(b"garbage" + MLLP_START + b"OK" + MLLP_END)
        assert len(frames) == 1
        assert frames[0].payload == b"OK"

    def test_noise_only_no_frames(self):
        buf = MllpFrameBuffer()
        assert buf.feed(b"just garbage bytes") == []

    def test_oversize_discards_until_end(self):
        """超长帧必须被丢弃，而不是无限累积内存。"""
        buf = MllpFrameBuffer(max_bytes=100)
        frames = buf.feed(MLLP_START + b"x" * 500)
        assert frames == []
        # 后续喂一个正常帧 —— 丢弃模式应能恢复
        frames = buf.feed(b"more garbage" + MLLP_START + b"OK" + MLLP_END)
        assert [f.payload for f in frames] == [b"OK"]

    def test_pending_bytes_tracked(self):
        buf = MllpFrameBuffer()
        buf.feed(MLLP_START + b"partial")
        assert buf.pending_bytes > 0

    def test_noise_only_buffer_kept_bounded(self):
        """纯噪声不能让缓冲区无限增长。"""
        buf = MllpFrameBuffer()
        for _ in range(100):
            buf.feed(b"x" * 100)
        # 只保留可能跨越 chunk 的起始符长度
        assert buf.pending_bytes <= 1

    def test_discard_mode_with_noise_only(self):
        """丢弃模式下遇到纯噪声 -> 保持丢弃状态，不崩。"""
        buf = MllpFrameBuffer(max_bytes=10)
        buf.feed(MLLP_START + b"x" * 100)
        frames = buf.feed(b"y" * 50)
        assert frames == []
        # 之后再喂一个正常帧仍能恢复
        frames = buf.feed(MLLP_START + b"OK" + MLLP_END)
        assert [f.payload for f in frames] == [b"OK"]

    def test_discard_mode_start_split_across_chunks(self):
        """起始符本身被切成两半时也要正确恢复。"""
        buf = MllpFrameBuffer(max_bytes=10)
        buf.feed(MLLP_START + b"x" * 100)
        # 半个起始符
        buf.feed(MLLP_START[:1])
        frames = buf.feed(MLLP_START[1:] + b"OK" + MLLP_END)
        assert [f.payload for f in frames] == [b"OK"]


class TestMllpListener:
    """真 socket 收真字节。"""

    def _send(self, port: int, payload: bytes) -> bytes:
        """发一条消息并读回对端的回应（可能为空）。"""
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            s.sendall(payload)
            s.settimeout(2)
            try:
                return s.recv(65536)
            except (TimeoutError, OSError):
                return b""
        finally:
            s.close()

    def _wait_counter(self, listener, attr: str, expected: int, timeout: float = 3.0) -> int:
        """等监听器的计数器到达期望值，返回最终值。

        ## 为什么需要等

        ACK 是**在后台线程里**发的，而 `_send_ack` 的顺序是：

            conn.sendall(encode_mllp(ack))   # <- 字节先到对端
            self.ack_count += 1               # <- 计数器后更新

        也就是说，**客户端收到 ACK 字节的那一刻，服务端的计数器
        可能还没加**。串行跑时这个窗口小到看不出来，
        并行跑（CPU 被另一个 worker 抢）时窗口会放大到几十毫秒 ——
        于是 `assert listener.ack_count == 1` 偶发失败。

        这不是被测代码的 bug，是**断言写在了异步边界上**。
        """
        deadline = time.time() + timeout
        value = getattr(listener, attr)
        while value != expected and time.time() < deadline:
            time.sleep(0.01)
            value = getattr(listener, attr)
        return value

    def test_receives_message(self):
        received: list[str] = []
        listener = MllpListener(received.append, host="127.0.0.1", port=0)
        # 端口 0 -> 让 OS 分配；需要拿到实际端口
        listener.start()
        port = listener._server.getsockname()[1]
        try:
            self._send(port, encode_mllp("MSH|^~\\&|A\rPID|||123||张伟明\r"))
            for _ in range(50):
                if received:
                    break
                time.sleep(0.1)
            assert received
            assert "MSH" in received[0]
            assert "张伟明" in received[0]
        finally:
            listener.stop()

    # ---------------- ACK ----------------

    def test_returns_ack_when_handler_returns_string(self):
        """回调返回字符串 -> 作为 ACK 回给对端。

        ## 为什么这条最重要

        HL7 要求每条请求都有一条 ACK。**不回 ACK 不是「少了个功能」** ——
        HIS 收不到回应会一直重发，或者干脆把这条申请标成
        「传输失败」从工作列表移走。

        后果：检查单在 HIS 里显示已发送，在我们系统里根本不存在，
        而且**没有任何报错**。
        """
        listener = MllpListener(
            lambda m: "MSH|^~\\&|ACK\rMSA|AA|MSG1\r",
            host="127.0.0.1",
            port=0,
        )
        listener.start()
        port = listener._server.getsockname()[1]
        try:
            resp = self._send(port, encode_mllp("MSH|^~\\&|A\r"))
            assert resp.startswith(MLLP_START)
            assert resp.endswith(MLLP_END)
            assert b"MSA|AA" in resp
            assert self._wait_counter(listener, "ack_count", 1) == 1
        finally:
            listener.stop()

    def test_no_ack_when_handler_returns_none(self):
        """回调返回 None -> 不回 ACK（尊重回调的意图）。"""
        listener = MllpListener(lambda m: None, host="127.0.0.1", port=0)
        listener.start()
        port = listener._server.getsockname()[1]
        try:
            resp = self._send(port, encode_mllp("MSH|^~\\&|A\r"))
            assert resp == b""
            assert listener.ack_count == 0
        finally:
            listener.stop()

    def test_handler_exception_returns_ae_ack(self):
        """回调抛异常 -> 回一条 `AE` ACK。

        ## 为什么不能沉默

        回调炸了但我们什么都不回 -> HIS 会**重发**这条消息。
        重发本身不会造成重复建单（幂等挡住了），但 HIS 侧会一直重试
        直到放弃，并把这单标成失败。

        回一条明确的 `AE`（应用错误）-> HIS 知道我们收到了但处理失败，
        停止无谓的重试，转人工处理。
        """

        def boom(msg: str) -> str:
            raise RuntimeError("处理失败")

        listener = MllpListener(boom, host="127.0.0.1", port=0)
        listener.start()
        port = listener._server.getsockname()[1]
        try:
            resp = self._send(port, encode_mllp("MSH|^~\\&|A\r"))
            assert b"MSA|AE" in resp
            assert self._wait_counter(listener, "error_count", 1) == 1
            assert self._wait_counter(listener, "ack_count", 1) == 1
        finally:
            listener.stop()

    def test_ack_uses_mllp_framing(self):
        """ACK 必须用 MLLP 帧包裹 —— HIS 按帧边界解析。"""
        listener = MllpListener(
            lambda m: "MSH|^~\\&|ACK\rMSA|AA|X\r",
            host="127.0.0.1",
            port=0,
        )
        listener.start()
        port = listener._server.getsockname()[1]
        try:
            resp = self._send(port, encode_mllp("MSH|^~\\&|A\r"))
            payload = resp[len(MLLP_START) : -len(MLLP_END)]
            assert payload.startswith(b"MSH|")
            assert payload.endswith(b"\r")
        finally:
            listener.stop()

    def test_handler_exception_isolated(self):
        """回调抛异常**不能**让监听器退出。

        这是「不可信输入不能拖垮服务」的具体落实。
        """
        calls: list[str] = []

        def boom(msg: str) -> None:
            calls.append(msg)
            raise RuntimeError("处理失败")

        listener = MllpListener(boom, host="127.0.0.1", port=0)
        listener.start()
        port = listener._server.getsockname()[1]
        try:
            self._send(port, encode_mllp("MSH|^~\\&|A\r"))
            time.sleep(0.3)
            # 监听器还活着 —— 第二条消息仍被接收
            self._send(port, encode_mllp("MSH|^~\\&|B\r"))
            for _ in range(50):
                if len(calls) >= 2:
                    break
                time.sleep(0.1)
            assert len(calls) >= 2, "回调异常后监听器应继续接收"
            assert listener.error_count >= 1
            assert listener._running is True
        finally:
            listener.stop()

    def test_stop_ends_thread(self):
        listener = MllpListener(lambda m: None, host="127.0.0.1", port=0)
        listener.start()
        listener.stop()
        assert listener._running is False


# ------------------------------------------------------------------
# HL7 解析
# ------------------------------------------------------------------


#: 一条真实的 ORM^O01（检查申请）。
#:
#: 字段位置按 HL7 v2.5.1 标准（`fields[0]` 是段名，`fields[n]` = OBR-n）：
#: - OBR-2 放置号 = 申请号（OBR-3 填充号作为兜底）
#: - OBR-4 通用服务标识 = `编码^名称^编码系统^眼别`
#: - OBR-5 优先级、OBR-6 申请时间
#: - OBR-16 申请医生、OBR-18 放置字段 1（科室）
ORM_MESSAGE = (
    "MSH|^~\\&|HIS|HOSP-A|DR-SCREEN|DR-SCREEN|20260101120000||ORM^O01|MSG001|P|2.5.1\r"
    "PID|1||P123456^^^HOSP-A^MR||张伟明||19700101|M\r"
    "OBR|1|ACC-2026-001|ACC-2026-001|DR^眼底照相^L^OD|S|20260101110000||||||||||"
    "D^李医生|||眼科^OPH||ACC-2026-001\r"
)


class TestParseHl7:
    def test_message_type(self):
        assert parse_hl7_message(ORM_MESSAGE)["message_type"] == "ORM"

    def test_patient_id(self):
        assert parse_hl7_message(ORM_MESSAGE)["patient_id"] == "P123456"

    def test_patient_name(self):
        assert "张伟明" in parse_hl7_message(ORM_MESSAGE)["patient_name"]

    def test_order_no(self):
        assert parse_hl7_message(ORM_MESSAGE)["order_no"] == "ACC-2026-001"

    def test_item_code(self):
        assert parse_hl7_message(ORM_MESSAGE)["item_code"] == "DR"

    def test_item_name(self):
        assert parse_hl7_message(ORM_MESSAGE)["item_name"] == "眼底照相"

    def test_apply_department(self):
        assert parse_hl7_message(ORM_MESSAGE)["apply_department"] == "眼科"

    def test_segments_parsed(self):
        parsed = parse_hl7_message(ORM_MESSAGE)
        tags = [next(iter(s)) for s in parsed["segments"]]
        assert tags == ["MSH", "PID", "OBR"]

    def test_empty_message_safe(self):
        """空消息不能抛异常。"""
        parsed = parse_hl7_message("")
        assert parsed["segments"] == []
        assert parsed["patient_id"] == ""

    def test_garbage_message_safe(self):
        parsed = parse_hl7_message("not a hl7 message at all")
        assert parsed["segments"] == []

    def test_lf_line_endings(self):
        """有的 HIS 发 LF 而不是 CR。"""
        msg = ORM_MESSAGE.replace("\r", "\n")
        parsed = parse_hl7_message(msg)
        assert parsed["patient_id"] == "P123456"

    def test_crlf_line_endings(self):
        """CRLF 也不能切出空段。"""
        msg = ORM_MESSAGE.replace("\r", "\r\n")
        parsed = parse_hl7_message(msg)
        tags = [next(iter(s)) for s in parsed["segments"]]
        assert tags == ["MSH", "PID", "OBR"]
        assert parsed["patient_id"] == "P123456"

    def test_priority_read(self):
        assert parse_hl7_message(ORM_MESSAGE)["priority"] == "S"

    def test_apply_doctor_read(self):
        assert parse_hl7_message(ORM_MESSAGE)["apply_doctor"] == "D"

    def test_laterality_from_obr4(self):
        """眼别在 OBR-4 的第 4 个组件。"""
        assert parse_hl7_message(ORM_MESSAGE)["laterality"] == "OD"

    def test_field_positions_overridable(self, monkeypatch):
        """换一家 HIS 改了字段位置 -> 能覆盖映射表。

        没有这个能力就只能改代码 —— 而改完忘了改回去，
        就会**静默**取到空值（检查单建出来了，科室是空的）。
        """
        from app.integration import pacs

        monkeypatch.setitem(pacs.HL7_FIELD_POSITIONS, "apply_department", 7)
        msg = (
            "MSH|^~\\&|HIS|A|B|C|20260101120000||ORM^O01|M1|P|2.5.1\r"
            "PID|1||P1||张伟明\r"
            "OBR|1||ACC1|DR^眼底照相^L|||内科\r"
        )
        assert pacs.parse_hl7_message(msg)["apply_department"] == "内科"

    def test_department_from_orc_fallback(self):
        """ORC 有科室、OBR 没有 -> 用 ORC 的。

        ORC 段在 OBR 段**之前**，所以主循环里 ORC 先跑 ——
        这时 `apply_department` 还空着，需要后续兜底。
        """
        msg = (
            "MSH|^~\\&|HIS|A|B|C|20260101120000||ORM^O01|M1|P|2.5.1\r"
            "ORC|RE|ACC1||ACC1||||||||||||眼科^OPH\r"
            "PID|1||P1||张伟明\r"
            "OBR|1||ACC1|DR^眼底照相^L\r"
        )
        parsed = parse_hl7_message(msg)
        assert parsed["apply_department"] == "眼科"
        assert parsed["order_control_code"] == "RE"

    def test_order_no_from_orc_when_obr_missing(self):
        """OBR 没有申请号 -> 用 ORC-5。"""
        msg = (
            "MSH|^~\\&|HIS|A|B|C|20260101120000||ORM^O01|M1|P|2.5.1\r"
            "ORC|RE||ACC1|ACC1||||||||||||\r"
            "PID|1||P1||张伟明\r"
            "OBR|1||\r"
        )
        assert parse_hl7_message(msg)["order_no"] == "ACC1"

    def test_non_hl7_segments_filtered(self):
        """段名不是 3 个大写字母的段要被过滤掉。

        否则「一段垃圾」会被当成一个叫「garbage」的段，
        后续按未知段处理 —— 看起来能跑，但字段全是错的。
        """
        msg = (
            "MSH|^~\\&|HIS|A|B|C|20260101120000||ORM^O01|M1|P|2.5.1\r"
            "GARBAGE|xx|yy\r"
            "PID|1||P1||张伟明\r"
        )
        tags = [next(iter(s)) for s in parse_hl7_message(msg)["segments"]]
        assert tags == ["MSH", "PID"]

    def test_multiple_patient_ids(self):
        """PID-3 可能有多个标识。"""
        msg = (
            "MSH|^~\\&|HIS|A|B|C|20260101120000||ORM^O01|M1|P|2.5.1\r"
            "PID|1||P111^^^A^MR~P222^^^B^MR||张伟明\r"
        )
        parsed = parse_hl7_message(msg)
        assert parsed["patient_id_list"] == ["P111", "P222"]
        assert parsed["patient_id"] == "P111"

    def test_laterality_from_obr4_custom(self):
        """眼别在 OBR-4 的第 4 个组件。"""
        msg = (
            "MSH|^~\\&|HIS|A|B|C|20260101120000||ORM^O01|M1|P|2.5.1\r"
            "PID|1||P1||张伟明\r"
            "OBR|1||ACC1|DR^眼底照相^L^OD||20260101110000\r"
        )
        assert parse_hl7_message(msg)["laterality"] == "OD"


class TestMapping:
    @pytest.mark.parametrize(
        ("hl7", "expected"),
        [
            ("L", "OD"),
            ("R", "OS"),
            ("B", "OU"),
            ("OD", "OD"),
            ("OS", "OS"),
            ("", "UNKNOWN"),
            ("X", "UNKNOWN"),
        ],
    )
    def test_laterality(self, hl7, expected):
        assert map_laterality(hl7) == expected

    @pytest.mark.parametrize(
        ("hl7", "expected"),
        [
            ("S", 2),
            ("STAT", 2),
            ("A", 2),
            ("URGENT", 2),
            ("R", 0),
            ("ROUTINE", 0),
            ("", 1),
        ],
    )
    def test_priority(self, hl7, expected):
        assert map_priority(hl7) == expected


class TestAck:
    def test_ack_has_msa(self):
        ack = build_ack(ORM_MESSAGE)
        assert "MSA|AA" in ack
        assert ack.startswith("MSH|")

    def test_ack_carries_control_id(self):
        ack = build_ack(ORM_MESSAGE)
        assert "MSG001" in ack

    def test_ack_error_code(self):
        ack = build_ack(ORM_MESSAGE, code="AE", text="检查单已存在")
        assert "MSA|AE" in ack
        assert "检查单已存在" in ack


class TestEncodeMllp:
    def test_roundtrip(self):
        buf = MllpFrameBuffer()
        frames = buf.feed(encode_mllp("MSH|^~\\&|A\rPID|||1||张\r"))
        assert len(frames) == 1
        assert "MSH" in frames[0].text

    def test_lf_normalized_to_cr(self):
        """HL7 段分隔符必须是 CR。

        注意 MLLP 的帧结束符本身就是 `\\x1c\\x0d`（含一个 CR），
        所以整个帧里会有 2 个 CR —— 这是协议要求，不是 bug。
        """
        payload = encode_mllp("A\nB")
        assert b"\n" not in payload
        # 1 个段分隔符 CR + 1 个帧结束符里的 CR
        assert payload.count(b"\r") == 2
        assert payload == MLLP_START + b"A\rB" + MLLP_END

    def test_crlf_normalized(self):
        """CRLF 不能变成双 CR。"""
        payload = encode_mllp("A\r\nB")
        assert payload == MLLP_START + b"A\rB" + MLLP_END


class TestMaxMessageConstant:
    def test_limit_is_sane(self):
        """上限必须是有限值 —— 无限制就是内存炸弹。"""
        assert 0 < MAX_HL7_MESSAGE_BYTES <= 64 * 1024 * 1024
