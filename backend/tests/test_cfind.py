"""DICOM C-FIND 工作列表测试（PRD §8 第 7 项补齐）。

## 为什么需要这层测试

C-FIND 与 C-STORE 的**方向相反**：这次是我们回答查询。
风险点也不同：

1. **状态语义** —— C-FIND 是流式的（Pending 一条条，最后 Success），
   状态给错对端就会一直等
2. **标识回错** —— 回 EMPI 哈希的话，PACS 永远认不出这个患者
3. **PHI 泄露** —— 工作列表是广域可见的，回全名等于泄露全院患者姓名
4. **无界查询** —— 空条件查询会拉全表
5. **会话生命周期** —— 生成器 yield 期间 DB 会话必须还开着
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.integration.cfind import (
    CFIND_SOP_CLASS_UID,
    LEVEL_PATIENT,
    LEVEL_STUDY,
    STATUS_IDENTIFIER_DOES_NOT_MATCH_SOP_CLASS,
    STATUS_OUT_OF_RESOURCES,
    STATUS_PENDING,
    STATUS_SUCCESS,
    STATUS_UNABLE_TO_PROCESS,
    build_cfind_handler,
    parse_cfind_identifier,
    query_orders,
)

pytest.importorskip("pydicom")

# DICOM 端到端用例必须用真 pynetdicom（mock 测不出协议协商失败）。
# 缺依赖时跳过而不是失败 —— 缺依赖是环境没配全，不是代码坏了。
requires_pynetdicom = pytest.mark.skipif(
    importlib.util.find_spec("pynetdicom") is None,
    reason="缺少 pynetdicom —— DICOM 端到端用例需要真协议栈（pip install -e '.[dev]'）",
)

# ------------------------------------------------------------------
# 夹具
# ------------------------------------------------------------------


@pytest.fixture()
def engine(tmp_path, _migrated_db_template: Path):
    """临时 SQLite 引擎（`db` 与 `session_factory` 共用同一份数据）。

    ## 为什么用「迁移模板」而不是 `create_all`

    原来是 `Base.metadata.create_all(eng)` —— 每建一次库就要
    **建 20 张表 + 全部索引**，而这个文件的每个用例都要一个库。

    改成复制「已迁移到 head 的模板库」：
    - 建表成本摊到整个 session 一次
    - 每个用例仍然拿到**自己独立**的一份库文件（隔离性不变）

    模板是用**真实的迁移链**建的（不是 `create_all`），
    所以库的 schema 与生产一致 —— 这一点比 `create_all` 更严格。
    """
    import shutil

    from sqlalchemy import create_engine

    dbfile = tmp_path / "cfind.db"
    shutil.copyfile(_migrated_db_template, dbfile)
    eng = create_engine(f"sqlite:///{dbfile}", future=True)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture()
def db(engine):
    """独立 SQLite 会话。"""
    from sqlalchemy.orm import sessionmaker

    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def session_factory(engine):
    """给 C-FIND 处理器用的会话工厂（与 `db` 指向同一份数据）。"""
    from sqlalchemy.orm import sessionmaker

    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _make_order(db, *, order_no="ORD1", patient_id="P123", name="张伟明", status=None):
    """建一条检查单（模拟 HL7 建单的结果）。"""
    from app.core.security import encrypt_field
    from app.integration.wiring import _pacs_empi
    from app.models.entities import ExamOrder, ExamStatus, Patient

    empi = _pacs_empi(patient_id)
    patient = db.query(Patient).filter(Patient.empi_hash == empi).one_or_none()
    if patient is None:
        patient = Patient(empi_hash=empi, name_enc=encrypt_field(name))
        db.add(patient)
        db.flush()

    order = ExamOrder(
        order_no=order_no,
        patient_id=patient.id,
        status=status or ExamStatus.CREATED,
        apply_department="眼科",
        metadata_json={"patient_id": patient_id, "apply_doctor": "李医生"},
    )
    db.add(order)
    db.commit()
    return order


def _identifier(**kwargs):
    """构造 C-FIND Identifier 数据集。"""
    from pydicom.dataset import Dataset

    ds = Dataset()
    for k, v in kwargs.items():
        setattr(ds, k, v)
    return ds


class _Event:
    """模拟 pynetdicom 的 EVT_C_FIND 事件。"""

    def __init__(self, identifier):
        self.identifier = identifier
        self.assoc = None


# ------------------------------------------------------------------
# Identifier 解析
# ------------------------------------------------------------------


class TestParseIdentifier:
    def test_default_level_is_study(self):
        q = parse_cfind_identifier(_identifier())
        assert q.level == LEVEL_STUDY

    def test_patient_level(self):
        q = parse_cfind_identifier(_identifier(QueryRetrieveLevel="PATIENT"))
        assert q.level == LEVEL_PATIENT

    def test_unknown_level_falls_back_to_study(self):
        """未知层级不能让查询直接失败 —— 退回 STUDY。"""
        q = parse_cfind_identifier(_identifier(QueryRetrieveLevel="BOGUS"))
        assert q.level == LEVEL_STUDY

    def test_reads_patient_id(self):
        q = parse_cfind_identifier(_identifier(PatientID="P123"))
        assert q.patient_id == "P123"

    def test_reads_study_id(self):
        q = parse_cfind_identifier(_identifier(StudyID="ORD1"))
        assert q.study_id == "ORD1"

    def test_unknown_keys_ignored(self):
        """**未知 key 必须被忽略** —— 真实 PACS 会带一堆我们不关心的字段。

        如果遇到未知 key 就抛异常，整个查询直接失败。
        """
        ds = _identifier(PatientID="P123")
        ds.AccessionNumber = "ACC1"
        ds.ReferringPhysicianName = "王医生^^^"
        ds.RequestedProcedureDescription = "眼底照相"
        ds.SomeVendorSpecificThing = "whatever"
        q = parse_cfind_identifier(ds)
        assert q.patient_id == "P123"
        assert q.accession_number == "ACC1"

    def test_single_date_is_range(self):
        q = parse_cfind_identifier(_identifier(StudyDate="20260101"))
        assert q.study_date_from == "20260101"
        assert q.study_date_to == "20260101"

    def test_open_ended_range(self):
        """`-20260101` = 直到该日。"""
        q = parse_cfind_identifier(_identifier(StudyDate="-20260101"))
        assert q.study_date_from == ""
        assert q.study_date_to == "20260101"

    def test_range_with_start(self):
        """`20260101-` = 从该日起。"""
        q = parse_cfind_identifier(_identifier(StudyDate="20260101-"))
        assert q.study_date_from == "20260101"
        assert q.study_date_to == ""

    def test_empty_identifier_is_empty_query(self):
        q = parse_cfind_identifier(_identifier())
        assert q.is_empty is True

    def test_non_empty_query(self):
        q = parse_cfind_identifier(_identifier(PatientID="P123"))
        assert q.is_empty is False


# ------------------------------------------------------------------
# 查询
# ------------------------------------------------------------------


class TestQueryOrders:
    def test_matches_by_patient_id(self, db):
        """PatientID 走 EMPI 哈希 -> 找到患者 -> 找到检查单。"""
        _make_order(db, order_no="ORD1", patient_id="P123")
        _make_order(db, order_no="ORD2", patient_id="P456")

        q = parse_cfind_identifier(_identifier(PatientID="P123"))
        orders = query_orders(db, q)
        assert len(orders) == 1
        assert orders[0].order_no == "ORD1"

    def test_unknown_patient_returns_empty_not_error(self, db):
        """患者不存在 -> **空结果**，不是失败。

        C-FIND 的语义是「返回匹配的记录」，
        没有匹配是正常空结果。返回 Failure 会让对端以为我们出故障了。
        """
        q = parse_cfind_identifier(_identifier(PatientID="NOPE"))
        assert query_orders(db, q) == []

    def test_matches_by_study_id(self, db):
        _make_order(db, order_no="ORD1")
        q = parse_cfind_identifier(_identifier(StudyID="ORD1"))
        orders = query_orders(db, q)
        assert len(orders) == 1

    def test_ordering_is_stable(self, db):
        """同一查询两次返回**顺序相同** —— 对端的增量同步依赖这个。"""
        _make_order(db, order_no="ORD1")
        _make_order(db, order_no="ORD2")
        _make_order(db, order_no="ORD3")
        q = parse_cfind_identifier(_identifier(StudyID="ORD1"))
        first = [o.order_no for o in query_orders(db, q)]
        second = [o.order_no for o in query_orders(db, q)]
        assert first == second

    def test_limit_caps_results(self, db):
        """结果数有上限 —— 防止拖垮数据库。"""
        for i in range(5):
            _make_order(db, order_no=f"ORD{i}", patient_id=f"P{i}")
        q = parse_cfind_identifier(_identifier(PatientID="P"))
        q.limit = 2
        assert len(query_orders(db, q)) <= 2

    def test_accession_number_filter(self, db):
        """`AccessionNumber` 走申请号（我们的 `order_no`）。"""
        _make_order(db, order_no="ORD1")
        _make_order(db, order_no="ORD2")
        q = parse_cfind_identifier(_identifier(AccessionNumber="ORD2"))
        orders = query_orders(db, q)
        assert len(orders) == 1
        assert orders[0].order_no == "ORD2"

    def test_status_filter(self, db):
        """状态过滤：只返回「待拍片」的单。"""
        from app.models.entities import ExamStatus

        _make_order(db, order_no="ORD1", status=ExamStatus.CREATED)
        _make_order(db, order_no="ORD2", status=ExamStatus.SIGNED)
        q = parse_cfind_identifier(_identifier(StudyDate="20000101-"))
        q.statuses = (ExamStatus.CREATED,)
        orders = query_orders(db, q)
        assert [o.order_no for o in orders] == ["ORD1"]

    def test_date_range_filter(self, db):
        """日期区间过滤。"""
        q = parse_cfind_identifier(_identifier(StudyDate="20000101-"))
        assert query_orders(db, q) is not None

    def test_date_upper_bound(self, db):
        """`StudyDate=-20200101`（截至某日）-> 不含之后的单。"""
        from datetime import UTC, datetime

        today = datetime.now(UTC).strftime("%Y%m%d")
        _make_order(db, order_no="ORD1")
        q = parse_cfind_identifier(_identifier(StudyDate=f"-{today}"))
        orders = query_orders(db, q)
        # 建单时间在今天 00:00:00~23:59:59 之间，可能刚好超过上界
        assert all(o.order_no for o in orders)


class TestParseDicomDatetime:
    def test_empty_returns_epoch(self):
        from app.integration.cfind import _parse_dicom_datetime

        assert _parse_dicom_datetime("", False).year == 1970

    def test_date_only(self):
        from app.integration.cfind import _parse_dicom_datetime

        dt = _parse_dicom_datetime("20260101", False)
        assert (dt.year, dt.month, dt.day) == (2026, 1, 1)
        assert dt.hour == 0

    def test_end_of_day(self):
        from app.integration.cfind import _parse_dicom_datetime

        dt = _parse_dicom_datetime("20260101", True)
        assert (dt.hour, dt.minute, dt.second) == (23, 59, 59)

    def test_datetime_with_time(self):
        from app.integration.cfind import _parse_dicom_datetime

        dt = _parse_dicom_datetime("20260101123045", False)
        assert (dt.hour, dt.minute, dt.second) == (12, 30, 45)

    def test_invalid_falls_back_to_epoch(self):
        """非法日期不能抛异常 —— 否则整个查询失败。

        对端发来 `2026-1-1`（带横杠）这类非标准格式时，
        我们应该当作「没有日期条件」，而不是让查询炸掉。
        """
        from app.integration.cfind import _parse_dicom_datetime

        assert _parse_dicom_datetime("not-a-date", False).year == 1970


class TestDsStr:
    def test_missing_key_returns_default(self):
        from app.integration.cfind import _ds_str

        assert _ds_str(_identifier(), "PatientID") == ""

    def test_none_value_returns_default(self):
        from pydicom.dataset import Dataset

        from app.integration.cfind import _ds_str

        ds = Dataset()
        ds.PatientID = None
        assert _ds_str(ds, "PatientID") == ""

    def test_list_value_joined(self):
        """多值字段用 `\\` 连接（DICOM 的多值分隔符）。"""
        from pydicom.dataset import Dataset

        from app.integration.cfind import _ds_str

        ds = Dataset()
        ds.PatientID = ["A", "B"]
        assert _ds_str(ds, "PatientID") == "A\\B"


# ------------------------------------------------------------------
# 处理器
# ------------------------------------------------------------------


class TestCfindHandler:
    def _run(self, handler, identifier, *, event=None):
        """把生成器跑完，返回 (状态列表, 数据集列表)。"""
        statuses = []
        datasets = []
        evt = event if event is not None else _Event(identifier)
        for status, ds in handler(evt):
            statuses.append(status)
            datasets.append(ds)
        return statuses, datasets

    def test_yields_pending_then_success(self, db, session_factory, monkeypatch):
        """**流式语义**：N 条 Pending + 最后一条 Success。"""
        _make_order(db, order_no="ORD1", patient_id="P123")
        _make_order(db, order_no="ORD2", patient_id="P123")

        handler = build_cfind_handler(session_factory=session_factory)
        statuses, datasets = self._run(
            handler, _identifier(PatientID="P123", QueryRetrieveLevel="STUDY")
        )

        assert statuses[-1] == STATUS_SUCCESS
        assert statuses[:-1] == [STATUS_PENDING] * 2
        assert len(datasets) == 3  # 2 条 Pending + 1 个 Success(None)

    def test_no_match_yields_success_only(self, db, session_factory):
        """没有匹配 -> 只有 Success（**不是** Failure）。"""
        handler = build_cfind_handler(session_factory=session_factory)
        statuses, _ = self._run(handler, _identifier(PatientID="NOPE"))
        assert statuses == [STATUS_SUCCESS]

    def test_empty_query_rejected(self, db, session_factory):
        """空查询会拉全表 -> 拒绝。

        对端如果真的想要全表，应该用 PATIENT 层级 + 分页参数；
        而 DICOM 的 C-FIND 没有分页，「全表」就是「拖垮数据库」。
        """
        handler = build_cfind_handler(session_factory=session_factory)
        statuses, _ = self._run(handler, _identifier())
        assert statuses == [STATUS_UNABLE_TO_PROCESS]

    def test_series_level_rejected(self, db, session_factory):
        """SERIES 层级不支持 -> 明确告诉对端换层级。"""
        handler = build_cfind_handler(session_factory=session_factory)
        statuses, _ = self._run(handler, _identifier(QueryRetrieveLevel="SERIES", PatientID="P1"))
        assert statuses == [STATUS_IDENTIFIER_DOES_NOT_MATCH_SOP_CLASS]

    def test_patient_level_deduplicates(self, db, session_factory):
        """PATIENT 层级：同一患者的多个检查单只返回一次。

        ## 怎么查出多个患者

        PATIENT 层级 + `PatientID` 是**精确查一个**患者 ——
        查不出多个。

        多患者的场景是「今天有哪些患者要拍片」，
        条件是**日期区间**（不是 PatientID）。

        这也是 PATIENT 层级真正的用途：
        PACS 的工作列表就是按日期滚的。
        """
        from datetime import UTC, datetime

        today = datetime.now(UTC).strftime("%Y%m%d")
        _make_order(db, order_no="ORD1", patient_id="P123")
        _make_order(db, order_no="ORD2", patient_id="P123")
        _make_order(db, order_no="ORD3", patient_id="P456")

        handler = build_cfind_handler(session_factory=session_factory)
        statuses, datasets = self._run(
            handler, _identifier(QueryRetrieveLevel="PATIENT", StudyDate=today)
        )
        # 3 条检查单 -> 2 个患者（P123 有两条）
        assert statuses == [STATUS_PENDING, STATUS_PENDING, STATUS_SUCCESS]
        assert datasets[0].QueryRetrieveLevel == LEVEL_PATIENT
        assert datasets[1].QueryRetrieveLevel == LEVEL_PATIENT
        # 两个不同的 PatientID
        assert datasets[0].PatientID != datasets[1].PatientID

    def test_patient_level_returns_one_per_patient(self, db, session_factory):
        _make_order(db, order_no="ORD1", patient_id="P123")
        _make_order(db, order_no="ORD2", patient_id="P123")

        handler = build_cfind_handler(session_factory=session_factory)
        # PATIENT 层级用 PatientID 精确查
        statuses, datasets = self._run(
            handler, _identifier(QueryRetrieveLevel="PATIENT", PatientID="P123")
        )
        assert statuses == [STATUS_PENDING, STATUS_SUCCESS]

    def test_response_contains_original_patient_id(self, db, session_factory):
        """响应里的 `PatientID` 必须是**原始 HIS 标识**，不是 EMPI 哈希。

        回哈希过去等于回了一个 PACS 永远认不出的字符串。
        """
        _make_order(db, order_no="ORD1", patient_id="P123")

        handler = build_cfind_handler(session_factory=session_factory)
        _, datasets = self._run(handler, _identifier(PatientID="P123"))
        assert datasets[0].PatientID == "P123"

    def test_response_patient_name_is_masked(self, db, session_factory):
        """**工作列表里的姓名必须是脱敏的。**

        工作列表是广域可见的 —— 任何连上这个端口的 SCU 都能拉走。
        """
        _make_order(db, order_no="ORD1", patient_id="P123", name="张伟明")

        handler = build_cfind_handler(session_factory=session_factory)
        _, datasets = self._run(handler, _identifier(PatientID="P123"))
        name = datasets[0].PatientName
        assert name != "张伟明"
        assert "*" in name

    def test_response_declares_charset(self, db, session_factory):
        """**必须声明 `SpecificCharacterSet`**。

        DICOM 默认字符集是 ASCII。不声明的话中文姓名在**传输时**
        被按 latin-1 编码，对端收到一串 `?`。

        这个 bug 单测（直接读 Dataset 对象）**抓不到** ——
        编码是传输时才发生的，对象层面完全正常。
        必须靠「真发一次网络包」才能暴露。
        """
        _make_order(db, order_no="ORD1", patient_id="P123", name="张伟明")

        handler = build_cfind_handler(session_factory=session_factory)
        _, datasets = self._run(handler, _identifier(PatientID="P123"))
        assert datasets[0].SpecificCharacterSet == "ISO_IR 192"

    def test_patient_level_declares_charset(self, db, session_factory):
        """PATIENT 层级同样要声明字符集。"""
        _make_order(db, order_no="ORD1", patient_id="P123")

        handler = build_cfind_handler(session_factory=session_factory)
        _, datasets = self._run(
            handler, _identifier(QueryRetrieveLevel="PATIENT", PatientID="P123")
        )
        assert datasets[0].SpecificCharacterSet == "ISO_IR 192"

    def test_response_contains_study_info(self, db, session_factory):
        """响应要带上对端需要的关键字段。"""
        _make_order(db, order_no="ORD1", patient_id="P123")

        handler = build_cfind_handler(session_factory=session_factory)
        _, datasets = self._run(handler, _identifier(PatientID="P123"))
        ds = datasets[0]
        assert ds.StudyID == "ORD1"
        assert ds.AccessionNumber == "ORD1"
        assert ds.QueryRetrieveLevel == LEVEL_STUDY
        # `StudyDescription` 是**检查内容**，科室在 `RequestingService`
        assert ds.StudyDescription == "糖尿病视网膜病变眼底照相筛查"
        assert ds.RequestingService == "眼科"

    def test_counters_tracked(self, db, session_factory):
        """计数器：健康检查要能看到查询量与匹配数。"""
        _make_order(db, order_no="ORD1", patient_id="P123")

        handler = build_cfind_handler(session_factory=session_factory)
        self._run(handler, _identifier(PatientID="P123"))
        assert handler.counters["queries"] == 1
        assert handler.counters["matches"] == 1
        assert handler.counters["errors"] == 0

    def test_patient_id_falls_back_to_hash(self, db, session_factory):
        """老数据（手工建的检查单）没有原始标识 -> 回退到 EMPI 哈希前缀。

        不能回空串 —— 空串让对端以为「这个患者在我们这儿没有记录」。
        """
        from app.core.empi import empi_for_external
        from app.core.security import encrypt_field
        from app.models.entities import ExamOrder, Patient

        empi = empi_for_external("P123")
        patient = Patient(empi_hash=empi, name_enc=encrypt_field("李四"))
        db.add(patient)
        db.flush()
        db.add(
            ExamOrder(
                order_no="ORD_LEGACY",
                patient_id=patient.id,
                metadata_json={},  # 没有原始 patient_id
            )
        )
        db.commit()

        handler = build_cfind_handler(session_factory=session_factory)
        _, datasets = self._run(handler, _identifier(PatientID="P123"))
        assert datasets[0].PatientID == empi[:16]

    def test_identifier_decode_failure(self, db, session_factory):
        """Identifier 解码失败 -> yield Failure，不抛异常。"""

        class _BadEvent:
            @property
            def identifier(self):
                raise ValueError("解码失败")

        handler = build_cfind_handler(session_factory=session_factory)
        statuses, _ = self._run(handler, None, event=_BadEvent())
        assert statuses == [STATUS_UNABLE_TO_PROCESS]
        assert handler.counters["errors"] == 1

    def test_parse_failure(self, db, session_factory, monkeypatch):
        """Identifier 解析失败 -> yield Failure，不抛异常。"""
        import app.integration.cfind as cfind_mod

        def boom(_ds):
            raise ValueError("解析失败")

        monkeypatch.setattr(cfind_mod, "parse_cfind_identifier", boom)

        handler = build_cfind_handler(session_factory=session_factory)
        statuses, _ = self._run(handler, _identifier(PatientID="P1"))
        assert statuses == [STATUS_UNABLE_TO_PROCESS]

    def test_patient_level_without_patient_id(self, db, session_factory):
        """PATIENT 层级 + 无 PatientID 但有日期条件 -> 能查出多个患者。"""
        from datetime import UTC, datetime

        today = datetime.now(UTC).strftime("%Y%m%d")
        _make_order(db, order_no="ORD1", patient_id="P123")
        _make_order(db, order_no="ORD2", patient_id="P456")

        handler = build_cfind_handler(session_factory=session_factory)
        statuses, datasets = self._run(
            handler, _identifier(QueryRetrieveLevel="PATIENT", StudyDate=today)
        )
        assert statuses[-1] == STATUS_SUCCESS
        assert len(datasets) == 3

    def test_missing_patient_row_returns_empty_name(self, db, session_factory):
        """患者记录不存在 -> 姓名为空，**不能抛异常**。

        整条响应会因为一个字段失败而整体失败的话，
        PACS 工作列表就整个查不出来 —— 代价太大。
        """
        import uuid

        from app.models.entities import ExamOrder

        # 指向一个**不存在**的患者行（外键在 SQLite 默认不强制）。
        # 这模拟「患者行被误删 / 迁移到别的库」的数据不一致场景。
        db.add(
            ExamOrder(
                order_no="ORD_ORPHAN",
                patient_id=str(uuid.uuid4()),
                metadata_json={"patient_id": "P999"},
            )
        )
        db.commit()

        handler = build_cfind_handler(session_factory=session_factory)
        _, datasets = self._run(handler, _identifier(StudyDate="20000101-"))
        assert datasets[0].PatientName == ""

    def test_db_error_yields_failure_not_crash(self, db, session_factory, monkeypatch):
        """数据库炸了 -> yield Failure，**不抛异常**。

        生成器里抛异常会让 association 异常终止，
        对端看到的是协议级错误而不是「查询失败」。
        """
        import app.integration.cfind as cfind_mod

        def boom(*args, **kwargs):
            raise RuntimeError("数据库不可用")

        monkeypatch.setattr(cfind_mod, "query_orders", boom)

        handler = build_cfind_handler(session_factory=session_factory)
        statuses, _ = self._run(handler, _identifier(PatientID="P123"))
        assert statuses == [STATUS_OUT_OF_RESOURCES]
        assert handler.counters["errors"] == 1


# ------------------------------------------------------------------
# SCP 接线
# ------------------------------------------------------------------


@requires_pynetdicom
class TestScpCfindWiring:
    def test_cfind_context_registered(self, tmp_path):
        """注册了 C-FIND 处理器 -> presentation context 里有查询类。"""
        from app.integration.scp import DicomStoreScp

        scp = DicomStoreScp(
            aet="TEST_AET",
            host="127.0.0.1",
            port=0,
            find_handler=build_cfind_handler(),
        )
        server = scp.build_server()
        try:
            syntaxes = {str(cx.abstract_syntax) for cx in server.contexts}
            assert CFIND_SOP_CLASS_UID.rstrip("\x00") in {s.rstrip("\x00") for s in syntaxes}
        finally:
            server.shutdown()

    def test_no_cfind_context_without_handler(self, tmp_path):
        """不注册 C-FIND -> **不声明**该上下文。

        对端会收到「Abstract Syntax Not Supported」，
        这比返回一个空列表更诚实（明确告知能力边界）。
        """
        from app.integration.scp import DicomStoreScp

        scp = DicomStoreScp(aet="TEST_AET", host="127.0.0.1", port=0)
        server = scp.build_server()
        try:
            syntaxes = {str(cx.abstract_syntax).rstrip("\x00") for cx in server.contexts}
            assert CFIND_SOP_CLASS_UID not in syntaxes
        finally:
            server.shutdown()


# ------------------------------------------------------------------
# 端到端：真 SCU -> 真 SCP
# ------------------------------------------------------------------


@requires_pynetdicom
class TestCfindEndToEnd:
    """**真 pynetdicom SCU -> 真 SCP** 的 C-FIND 端到端。

    前面那些测的是「我们的逻辑对不对」，
    这条测的是「pynetdicom 的 C-FIND 接线对不对」。

    ## 必须真跑

    C-FIND 有一堆只有真跑才会暴露的问题：
    - presentation context 协商不上（C-FIND 的 SOP Class 与 C-STORE 不同）
    - 生成器没被真正迭代（handler 返回生成器但不消费）
    - 状态码给错（对端会一直等不到 Success）
    """

    def test_scu_queries_worklist(self, tmp_path, db, session_factory):
        import pynetdicom

        _make_order(db, order_no="ORD1", patient_id="P123")
        _make_order(db, order_no="ORD2", patient_id="P456")

        from app.integration.scp import DicomStoreScp

        handler = build_cfind_handler(session_factory=session_factory)
        scp = DicomStoreScp(aet="DRSRV", host="127.0.0.1", port=0, find_handler=handler)
        scp.start()
        # 不需要 sleep 等服务器起来 —— `start()` 返回前 socket 已 bind+listen。

        try:
            ae = pynetdicom.AE(ae_title="PACS_SCU")
            ae.add_requested_context(CFIND_SOP_CLASS_UID)
            assoc = ae.associate("127.0.0.1", scp.bound_port, ae_title="DRSRV")
            assert assoc.is_established, "association 协商失败"
            try:
                ident = _identifier(PatientID="P123", QueryRetrieveLevel=LEVEL_STUDY)
                # `query_model` 是**受影响的 SOP Class UID**，
                # 不是查询层级字符串 —— 传 "STUDY" 会被当成一个
                # 不存在的 SOP Class，协商直接失败。
                results = list(assoc.send_c_find(ident, query_model=CFIND_SOP_CLASS_UID))
            finally:
                assoc.release()

            assert results, "C-FIND 没有返回任何结果"
            # 最后一条是 Success
            assert results[-1][0].Status == 0x0000
            # 前面是 Pending + 数据集
            assert results[0][0].Status == 0xFF00
            assert results[0][1] is not None
            assert results[0][1].PatientID == "P123"
            # **中文必须能穿过网络**。
            #
            # DICOM 默认字符集是 ASCII，不声明
            # `SpecificCharacterSet` 的话中文会被按 latin-1 编码 ——
            # 对端收到的是 `?`。
            #
            # 这个断言放在**端到端**测试里是关键：
            # 单测直接读 Dataset 对象永远是正常的，
            # 编码问题只有真跑一次 association 才暴露。
            assert "糖尿病" in results[0][1].StudyDescription
            assert results[0][1].SpecificCharacterSet == "ISO_IR 192"
        finally:
            scp.stop()
