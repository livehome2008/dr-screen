"""PACS 业务接线测试（PRD §8 第 7 项）。

## 这层测试在证明什么

`test_pacs_integration.py` 证明「协议层解析正确」，
`test_dicom_scp.py` 证明「DICOM 收发正确」。

本文件证明的是**业务后果**：

    HL7 ORM 进来  ->  系统里真的多了一个检查单
    DICOM 进来    ->  影像真的挂在了正确的检查单上

## 为什么这层最容易出**静默**错误

- 检查单挂到了**别的患者**上 -> 结论会串，但没有报错
- 同一份申请重复建了两条 -> 医师不知道签哪份
- 影像挂到了**另一只眼**的检查单上 -> DR 分级算到错误的眼别

这几种错误都不会让任何接口返回 5xx —— 它们只是让结果**不对**。
所以必须用断言把「结果对不对」钉死。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from app.integration.pacs import (
    build_ack,
    map_laterality,
    parse_hl7_message,
    to_internal_eye,
)
from app.integration.wiring import (
    Hl7OrderHandler,
    _pacs_empi,
    attach_image_to_order,
    resolve_order_for_image,
    upsert_order,
    upsert_patient,
)

# ------------------------------------------------------------------
# 测试用的 HL7 消息
# ------------------------------------------------------------------

ORM_MESSAGE = (
    "MSH|^~\\&|HIS|HOSP-A|DR-SCREEN|DR-SCREEN|20260101120000||ORM^O01|MSG001|P|2.5.1\r"
    "PID|1||P123456^^^HOSP-A^MR||张伟明||19700101|M\r"
    # OBR-4 通用服务标识 = 编码^名称^编码系统^眼别（眼别在第 4 个组件）
    # OBR-16 申请医生、OBR-19 申请科室（v2.5.1）
    "OBR|1||ORD20260101001^^^HOSP-A^ORDER|DR_FUNDUS^眼底照相^L^OD|S|20260101120000"
    "||||||||||D^李医生|||眼科^OPH\r"
)

ORM_MESSAGE_NO_ORDER = (
    "MSH|^~\\&|HIS|HOSP-A|DR-SCREEN|DR-SCREEN|20260101120000||ORM^O01|MSG002|P|2.5.1\r"
    "PID|1||P123456^^^HOSP-A^MR||张伟明||19700101|M\r"
)


@pytest.fixture()
def db(tmp_path, _migrated_db_template: Path):
    """一个干净的数据库会话（独立 SQLite 文件）。

    ## 为什么用「迁移模板」而不是 `create_all`

    原来是 `Base.metadata.create_all(engine)` —— 每建一次库就要
    **建 20 张表 + 全部索引**。这个文件有 41 个用例各要一个库，
    于是同样的建表工作做了 41 遍（CI 上是主要耗时来源之一）。

    改成复制「已迁移到 head 的模板库」：
    - 建表成本摊到整个 session 一次
    - 每个用例仍然拿到**自己独立**的一份库文件（隔离性不变）

    模板是用**真实的迁移链**建的（不是 `create_all`），
    所以库的 schema 与生产一致 —— 这一点比 `create_all` 更严格。
    """
    import shutil

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    dbfile = tmp_path / "wiring.db"
    shutil.copyfile(_migrated_db_template, dbfile)
    engine = create_engine(f"sqlite:///{dbfile}", future=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def session_factory(tmp_path, _migrated_db_template: Path):
    """给 `Hl7OrderHandler` 用的会话工厂（指向临时库）。

    同样改用迁移模板（见上面 `db` fixture 的说明）。
    """
    import shutil

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    dbfile = tmp_path / "hl7.db"
    shutil.copyfile(_migrated_db_template, dbfile)
    engine = create_engine(f"sqlite:///{dbfile}", future=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        yield Session
    finally:
        engine.dispose()


@pytest.fixture()
def hl7_handler(session_factory):
    return Hl7OrderHandler(session_factory=session_factory)


# ------------------------------------------------------------------
# 患者
# ------------------------------------------------------------------


class TestUpsertPatient:
    def test_creates_patient(self, db):
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        assert patient.id
        assert patient.empi_hash == _pacs_empi("P123")

    def test_is_idempotent(self, db):
        """同一条消息重复投递 -> 同一条患者记录。"""
        from app.models.entities import Patient

        p1 = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        p2 = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        assert p1.id == p2.id
        assert len(db.execute(select(Patient)).scalars().all()) == 1

    def test_different_ids_different_patients(self, db):
        p1 = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        p2 = upsert_patient(db, patient_id="P456", patient_name="李四")
        assert p1.id != p2.id

    def test_name_not_part_of_hash(self, db):
        """姓名**不参与**哈希 —— 否则 DICOM 侧永远对不上号。

        HL7 的 PID-5 与 DICOM 的 PatientName 格式不同
        （`张^伟明` vs `张 伟明`），掺姓名会导致影像挂不上检查单。
        """
        h1 = _pacs_empi("P123")
        h2 = _pacs_empi("P123")
        assert h1 == h2

        # 同 ID 不同姓名 -> 命中同一条记录
        p1 = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        p2 = upsert_patient(db, patient_id="P123", patient_name="张 伟 明")
        assert p1.id == p2.id

    def test_his_id_not_written_to_id_card(self, db):
        """HIS 患者标识**不能**写进身份证字段。

        两者是不同的标识。混填会让档案里的「身份证号」显示错误。
        """
        from app.core.security import decrypt_field
        from app.models.entities import Patient

        patient = upsert_patient(db, patient_id="P123456", patient_name="张伟明")
        row = db.get(Patient, patient.id)
        assert row.id_card_enc is None
        assert decrypt_field(row.name_enc) == "张伟明"


# ------------------------------------------------------------------
# 检查单
# ------------------------------------------------------------------


class TestUpsertOrder:
    def test_creates_order(self, db):
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        order, created = upsert_order(db, order_no="ORD1", patient=patient, apply_department="眼科")
        assert created is True
        assert order.order_no == "ORD1"
        assert order.patient_id == patient.id
        assert order.apply_department == "眼科"

    def test_is_idempotent(self, db):
        """HL7 重发 -> 复用同一条检查单。

        这是最关键的一条：HIS 重发是**常态**（ACK 丢了、网络抖动）。
        每次都新建会出现同一份申请的多条记录和多份报告。
        """
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        o1, c1 = upsert_order(db, order_no="ORD1", patient=patient)
        o2, c2 = upsert_order(db, order_no="ORD1", patient=patient)
        assert c1 is True
        assert c2 is False
        assert o1.id == o2.id

    def test_rejects_empty_order_no(self, db):
        """没有申请号就无法幂等 -> 拒绝建单。"""
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        with pytest.raises(ValueError, match="order_no"):
            upsert_order(db, order_no="", patient=patient)

    def test_priority_and_metadata(self, db):
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        order, _ = upsert_order(
            db,
            order_no="ORD1",
            patient=patient,
            priority=2,
            metadata={"source": "hl7_orm"},
        )
        assert order.priority == 2
        assert order.metadata_json["source"] == "hl7_orm"


# ------------------------------------------------------------------
# HL7 处理器（端到端：消息 -> 检查单）
# ------------------------------------------------------------------


class TestHl7OrderHandler:
    def test_creates_order_from_message(self, hl7_handler, session_factory):
        """一条 ORM 消息 -> 库里多一个检查单。"""
        ack = hl7_handler.handle(ORM_MESSAGE)
        assert "MSA|AA" in ack

        from app.models.entities import ExamOrder, Patient

        with session_factory() as db:
            orders = db.execute(select(ExamOrder)).scalars().all()
            assert len(orders) == 1
            assert orders[0].order_no == "ORD20260101001"

            patients = db.execute(select(Patient)).scalars().all()
            assert len(patients) == 1

    def test_duplicate_message_does_not_duplicate_order(self, hl7_handler, session_factory):
        """**重发同一条消息 -> 仍然只有一条检查单。**

        这是 HL7 集成的头号事故：HIS 重发，我们在建一条新单，
        最后同一个申请有两条记录、两份报告。
        """
        hl7_handler.handle(ORM_MESSAGE)
        hl7_handler.handle(ORM_MESSAGE)
        hl7_handler.handle(ORM_MESSAGE)

        from app.models.entities import ExamOrder

        with session_factory() as db:
            orders = db.execute(select(ExamOrder)).scalars().all()
            assert len(orders) == 1

    def test_missing_order_no_returns_ae(self, hl7_handler):
        """关键字段缺失 -> 回 AE（应用错误），让 HIS 知道没成功。"""
        ack = hl7_handler.handle(ORM_MESSAGE_NO_ORDER)
        assert "MSA|AE" in ack
        assert "OBR" in ack

    def test_non_orm_message_returns_aa_without_creating_order(self, hl7_handler, session_factory):
        """非 ORM 消息 -> 回 AA 但不建单。

        回 AA 是刻意的：报 AE 会让 HIS 一直重试一条我们
        **永远不会**处理的消息（ORU 等）。
        """
        oru = (
            "MSH|^~\\&|HIS|HOSP-A|DR-SCREEN|DR-SCREEN|20260101120000||ORU^R01|MSG9|P|2.5.1\r"
            "PID|1||P999^^^HOSP-A^MR||王五\r"
        )
        ack = hl7_handler.handle(oru)
        assert "MSA|AA" in ack

        from app.models.entities import ExamOrder

        with session_factory() as db:
            assert db.execute(select(ExamOrder)).scalars().all() == []

    def test_metadata_recorded(self, hl7_handler, session_factory):
        """来源信息要落库 —— 事后要能回答「这条单从哪来的」。"""
        hl7_handler.handle(ORM_MESSAGE)

        from app.models.entities import ExamOrder

        with session_factory() as db:
            order = db.execute(select(ExamOrder)).scalars().one()
            assert order.metadata_json["source"] == "hl7_orm"
            assert order.metadata_json["laterality"] == "OD"
            assert order.apply_department  # 科室应被记录


# ------------------------------------------------------------------
# 影像挂载与检查单匹配
# ------------------------------------------------------------------


class TestResolveOrderForImage:
    def test_matches_by_study_id(self, db):
        """StudyID == 检查单号 -> 直接对上（最精确）。"""
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        order, _ = upsert_order(db, order_no="ORD1", patient=patient)

        found, reason = resolve_order_for_image(db, patient_id="P123", study_id="ORD1")
        assert found is not None
        assert found.id == order.id
        assert reason == "study_id_match"

    def test_falls_back_to_patient_recent_order(self, db):
        """StudyID 对不上 -> 兜底到患者最近一个未收图的检查单。"""
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        order, _ = upsert_order(db, order_no="ORD1", patient=patient)

        found, reason = resolve_order_for_image(db, patient_id="P123", study_id="UNKNOWN")
        assert found is not None
        assert found.id == order.id
        assert reason == "patient_recent_open_order"

    def test_no_patient_returns_none(self, db):
        found, reason = resolve_order_for_image(db, patient_id="NOPE", study_id="X")
        assert found is None
        assert "患者不存在" in reason

    def test_no_open_order_returns_none(self, db):
        """患者存在但没有可用检查单 -> 明确失败，不乱挂。"""
        upsert_patient(db, patient_id="P123", patient_name="张伟明")
        found, reason = resolve_order_for_image(db, patient_id="P123", study_id="X")
        assert found is None
        assert "未找到可接收影像的检查单" in reason

    def test_order_with_image_not_reused(self, db):
        """**已收过图的检查单不应被再次选中。**

        DR 是双眼检查：同一患者可能有两个检查单（左右眼分开）。
        如果不排除已收图的检查单，第二只眼的影像会挂到第一个单上 ——
        这是最危险的错误类型（结论串了但没有任何报错）。
        """
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        order, _ = upsert_order(db, order_no="ORD1", patient=patient)
        attach_image_to_order(
            db,
            order=order,
            storage_path="/tmp/x.dcm",
            meta={"sop_instance_uid": "1.2.3", "patient_id": "P123"},
        )

        found, reason = resolve_order_for_image(db, patient_id="P123", study_id="OTHER")
        assert found is None
        assert "未找到可接收影像的检查单" in reason


class TestAttachImage:
    def test_attaches_image(self, db):
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        order, _ = upsert_order(db, order_no="ORD1", patient=patient)

        asset = attach_image_to_order(
            db,
            order=order,
            storage_path="/tmp/x.dcm",
            meta={
                "sop_instance_uid": "1.2.3",
                "patient_id": "P123",
                "laterality": "L",
                "calling_aet": "PACS_A",
            },
            sha256="abc",
        )
        assert asset.eye.value == "L"
        assert asset.dicom_tags["sop_instance_uid"] == "1.2.3"
        assert asset.dicom_tags["calling_aet"] == "PACS_A"

    def test_is_idempotent(self, db):
        """同一张影像重发 -> 不重复建记录。"""
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        order, _ = upsert_order(db, order_no="ORD1", patient=patient)
        meta = {"sop_instance_uid": "1.2.3", "patient_id": "P123"}

        a1 = attach_image_to_order(db, order=order, storage_path="/tmp/x.dcm", meta=meta)
        a2 = attach_image_to_order(db, order=order, storage_path="/tmp/x.dcm", meta=meta)
        assert a1.id == a2.id

    def test_unknown_laterality(self, db):
        patient = upsert_patient(db, patient_id="P123", patient_name="张伟明")
        order, _ = upsert_order(db, order_no="ORD1", patient=patient)
        asset = attach_image_to_order(
            db,
            order=order,
            storage_path="/tmp/x.dcm",
            meta={"sop_instance_uid": "1.2.3", "patient_id": "P123", "laterality": "X"},
        )
        assert asset.eye.value == "U"


# ------------------------------------------------------------------
# ACK 构造
# ------------------------------------------------------------------


class TestBuildAck:
    def test_aa_code(self):
        ack = build_ack(ORM_MESSAGE, code="AA", text="已接收")
        assert "MSA|AA" in ack
        assert ack.startswith("MSH|")

    def test_ae_code(self):
        ack = build_ack(ORM_MESSAGE, code="AE", text="缺少字段")
        assert "MSA|AE" in ack
        assert "缺少字段" in ack

    def test_control_id_echoed(self):
        """ACK 必须回显原消息的控制号 —— HIS 靠它配对。"""
        ack = build_ack(ORM_MESSAGE, code="AA")
        assert "MSG001" in ack


# ------------------------------------------------------------------
# 眼别映射
# ------------------------------------------------------------------


class TestLateralityMapping:
    def test_left(self):
        assert map_laterality("L") == "OD"

    def test_right(self):
        assert map_laterality("R") == "OS"

    def test_both(self):
        assert map_laterality("B") == "OU"

    def test_unknown(self):
        assert map_laterality("") == "UNKNOWN"
        assert map_laterality("Z") == "UNKNOWN"


class TestInternalEyeConversion:
    """HL7/DICOM 眼别 -> 数据库 `Laterality` 枚举值。

    这层转换**必须有测试** —— 缺了它，映射函数是对的、
    单测也全绿，但一接数据库就抛 `ValueError: 'OD' is not a valid Laterality`。
    """

    def test_left_to_l(self):
        assert to_internal_eye("L") == "L"
        assert to_internal_eye("OD") == "L"

    def test_right_to_r(self):
        assert to_internal_eye("R") == "R"
        assert to_internal_eye("OS") == "R"

    def test_both_to_unknown(self):
        """双眼标记 -> 未知（不能瞎猜是哪只眼）。"""
        assert to_internal_eye("B") == "U"
        assert to_internal_eye("OU") == "U"

    def test_unknown_to_u(self):
        assert to_internal_eye("") == "U"
        assert to_internal_eye("X") == "U"

    def test_result_is_valid_enum_value(self):
        """转换结果必须**直接是** `Laterality` 的合法值。"""
        from app.models.entities import Laterality

        for raw in ("L", "R", "B", "OD", "OS", "OU", "", "X"):
            # 不抛异常即为通过
            Laterality(to_internal_eye(raw))


class TestHl7ParseFields:
    def test_parses_laterality_from_message(self):
        parsed = parse_hl7_message(ORM_MESSAGE)
        assert parsed["laterality"] == "OD"
        assert parsed["patient_id"] == "P123456"
        assert parsed["order_no"] == "ORD20260101001"


# ------------------------------------------------------------------
# 端到端：HL7 建单 -> DICOM 挂图
# ------------------------------------------------------------------


class TestEndToEndOrderThenImage:
    """**整条链路**：HIS 推申请 -> PACS 推影像 -> 影像挂到检查单上。

    这是整个 §8 第 7 项**唯一**能证明「两套系统真的接上了」的测试。

    前面的测试各自证明一段：
    - HL7 解析对
    - DICOM 解析对
    - 单条挂载对

    但**接缝处**最容易出问题：两边用**不同的患者标识体系**。
    这里用同一组真实数据走一遍，验证接缝。
    """

    def test_image_attaches_to_hl7_created_order(self, session_factory, tmp_path):
        from app.models.entities import ExamOrder, ImageAsset

        # 1) HIS 推检查申请
        handler = Hl7OrderHandler(session_factory=session_factory)
        ack = handler.handle(ORM_MESSAGE)
        assert "MSA|AA" in ack

        # 2) PACS 推影像（同一患者、同一 StudyID）
        from app.integration.wiring import attach_image_to_order, resolve_order_for_image

        with session_factory() as db:
            found, reason = resolve_order_for_image(
                db, patient_id="P123456", study_id="ORD20260101001"
            )
            assert found is not None, f"影像找不到检查单：{reason}"
            assert reason == "study_id_match"

            asset = attach_image_to_order(
                db,
                order=found,
                storage_path=str(tmp_path / "img.dcm"),
                meta={
                    "sop_instance_uid": "1.2.840.113619.2.55.3.999",
                    "patient_id": "P123456",
                    "laterality": "OD",
                    "study_id": "ORD20260101001",
                    "calling_aet": "PACS_A",
                },
                sha256="deadbeef",
            )
            db.commit()

            assert asset.eye.value == "L"

            orders = db.execute(select(ExamOrder)).scalars().all()
            assert len(orders) == 1
            assert len(orders[0].images) == 1
            assert db.execute(select(ImageAsset)).scalars().one().sha256 == "deadbeef"

    def test_image_without_hl7_order_is_not_attached(self, session_factory, tmp_path):
        """没有对应检查单时**不能乱挂**。

        宁可影像停在盘上等人工处理，也不能挂到一个「看起来差不多」的
        检查单上 —— 后者会让结论挂到错误的患者/眼别上。
        """
        from app.integration.wiring import resolve_order_for_image

        with session_factory() as db:
            found, reason = resolve_order_for_image(db, patient_id="UNKNOWN_PATIENT", study_id="X")
            assert found is None
            assert "患者不存在" in reason

            # 没有检查单 -> 没有影像记录
            from app.models.entities import ImageAsset

            assert db.execute(select(ImageAsset)).scalars().all() == []

    def test_second_eye_goes_to_own_order(self, session_factory, tmp_path):
        """**双眼必须各自成单** —— 这是 DR 筛查的核心约束。

        场景：同一患者左右眼各做一个检查单。
        第一张图挂到单 1；第二张图必须挂到单 2，
        **不能**因为「患者相同」就挂到单 1 上。

        挂错的代价：两只眼的结论合并成一条，DR 分级算到错误的眼别，
        而且没有任何报错。
        """
        from app.integration.wiring import attach_image_to_order, resolve_order_for_image
        from app.models.entities import ExamOrder

        # HL7 推两次申请（两个申请号 = 双眼两次检查）
        handler = Hl7OrderHandler(session_factory=session_factory)
        msg2 = ORM_MESSAGE.replace("ORD20260101001", "ORD20260101002")
        handler.handle(ORM_MESSAGE)
        handler.handle(msg2)

        with session_factory() as db:
            orders = db.execute(select(ExamOrder)).scalars().all()
            assert len(orders) == 2

            # 第一张图：StudyID 精确匹配到单 1
            o1, _ = resolve_order_for_image(db, patient_id="P123456", study_id="ORD20260101001")
            assert o1 is not None
            attach_image_to_order(
                db,
                order=o1,
                storage_path="/tmp/left.dcm",
                meta={
                    "sop_instance_uid": "1.2.3.LEFT",
                    "patient_id": "P123456",
                    "laterality": "OD",
                    "study_id": "ORD20260101001",
                },
            )

            # 第二张图：StudyID 精确匹配到单 2（**不是**单 1）
            o2, _ = resolve_order_for_image(db, patient_id="P123456", study_id="ORD20260101002")
            assert o2 is not None
            assert o2.id != o1.id
            attach_image_to_order(
                db,
                order=o2,
                storage_path="/tmp/right.dcm",
                meta={
                    "sop_instance_uid": "1.2.3.RIGHT",
                    "patient_id": "P123456",
                    "laterality": "OS",
                    "study_id": "ORD20260101002",
                },
            )
            db.commit()

            # 每单各一张图
            assert len(o1.images) == 1
            assert len(o2.images) == 1
            assert o1.images[0].eye.value == "L"
            assert o2.images[0].eye.value == "R"


# ------------------------------------------------------------------
# 健康检查端点
# ------------------------------------------------------------------


class TestPacsHealthEndpoint:
    """`GET /api/v1/health/pacs` 必须**如实**反映服务状态。

    ## 这条测试在防什么

    端点里如果写 `from app.main import _dicom_scp`，
    拿到的是**导入那一刻的值**（`None`）——
    因为 `_dicom_scp` 是在 lifespan 里被重新赋值的模块级变量。

    结果：SCP 好好地在跑，健康检查却永远报 `running: false`。

    这是**最坏的一类 bug**：监控说一切正常，
    运维据此判断「影像接入没问题」，问题被掩盖。
    """

    def test_reports_disabled_state(self, client):
        """未启用时如实报 `enabled: false` / `running: false`。"""
        r = client.get("/api/v1/health/pacs")
        assert r.status_code == 200
        body = r.json()
        assert "dicom_scp" in body
        assert "hl7_mllp" in body
        assert body["dicom_scp"]["running"] is False
        assert body["hl7_mllp"]["running"] is False

    def test_reports_running_state_after_startup(self, client, monkeypatch):
        """**启动后必须报 running: true** —— 这是本测试的核心断言。"""

        class _FakeScp:
            status = {
                "running": True,
                "aet": "DRSCREEN",
                "host": "127.0.0.1",
                "port": 11112,
                "accepted": 3,
                "rejected": 0,
                "errors": 0,
            }

        class _FakeListener:
            _running = True
            received_count = 5
            ack_count = 5
            error_count = 0

        monkeypatch.setattr("app.main._dicom_scp", _FakeScp(), raising=False)
        monkeypatch.setattr("app.main._mllp_listener", _FakeListener(), raising=False)

        r = client.get("/api/v1/health/pacs")
        assert r.status_code == 200
        body = r.json()

        assert body["dicom_scp"]["running"] is True
        assert body["dicom_scp"]["accepted"] == 3
        assert body["hl7_mllp"]["running"] is True
        assert body["hl7_mllp"]["acked"] == 5

    def test_does_not_use_stale_import_value(self, client, monkeypatch):
        """直接验证「不能用 `from ... import` 取模块级变量」这个坑。

        端点必须在**调用时**读 `app.main` 的当前值。
        """
        import app.main as main

        class _FakeListener:
            _running = True
            received_count = 42
            ack_count = 40
            error_count = 2

        monkeypatch.setattr(main, "_mllp_listener", _FakeListener(), raising=False)

        body = client.get("/api/v1/health/pacs").json()
        assert body["hl7_mllp"]["received"] == 42
        assert body["hl7_mllp"]["acked"] == 40
        assert body["hl7_mllp"]["errors"] == 2
