"""真 SCU -> 真 SCP 的 C-FIND 手工联调脚本（非 pytest）。

用法：
    cd backend
    .venv/bin/python scripts/manual_cfind_check.py

会：
1. 在临时 SQLite 库建一条检查单
2. 起一个真实的 DICOM SCP（带 C-FIND 处理器）
3. 用真实的 pynetdicom SCU 发 C-FIND
4. 打印对端收到的结果
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.core.base import Base  # noqa: E402
from app.core.empi import empi_for_external  # noqa: E402
from app.core.security import encrypt_field  # noqa: E402
from app.integration.cfind import CFIND_SOP_CLASS_UID, build_cfind_handler  # noqa: E402
from app.integration.scp import DicomStoreScp  # noqa: E402
from app.models.entities import ExamOrder, Patient  # noqa: E402

PORT = 11119


def main() -> int:
    import pynetdicom
    from pydicom.dataset import Dataset

    db_path = Path("/tmp/dr_cfind_manual.db")
    if db_path.exists():
        db_path.unlink()
    engine = create_engine(f"sqlite:///{db_path}", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    with Session() as db:
        empi = empi_for_external("P12345")
        patient = Patient(empi_hash=empi, name_enc=encrypt_field("张伟明"))
        db.add(patient)
        db.flush()
        db.add(
            ExamOrder(
                order_no="ACC-2026-001",
                patient_id=patient.id,
                apply_department="眼科门诊",
                metadata_json={"patient_id": "P12345", "apply_doctor": "李医生"},
            )
        )
        db.commit()

    handler = build_cfind_handler(session_factory=Session)
    scp = DicomStoreScp(aet="DRSRV", host="127.0.0.1", port=PORT, find_handler=handler)
    scp.start()
    time.sleep(0.6)

    try:
        ae = pynetdicom.AE(ae_title="PACS_SCU")
        ae.add_requested_context(CFIND_SOP_CLASS_UID)
        assoc = ae.associate("127.0.0.1", PORT, ae_title="DRSRV")
        if not assoc.is_established:
            print("FAIL: association 协商失败")
            return 1
        try:
            ident = Dataset()
            ident.QueryRetrieveLevel = "STUDY"
            ident.PatientID = "P12345"
            results = list(assoc.send_c_find(ident, query_model=CFIND_SOP_CLASS_UID))
        finally:
            assoc.release()

        print(f"\n收到 {len(results)} 条响应：")
        for status, ds in results:
            print(f"  status=0x{status.Status:04X}")
            if ds is not None:
                print(f"    PatientID={ds.PatientID}")
                print(f"    PatientName={ds.PatientName}")
                print(f"    StudyID={ds.StudyID}")
                print(f"    StudyDescription={ds.StudyDescription}")
                print(f"    RequestingService={ds.RequestingService}")
                print(f"    StudyDate={ds.StudyDate}")
        print(f"\n计数器：{handler.counters}")
        return 0
    finally:
        scp.stop()


if __name__ == "__main__":
    raise SystemExit(main())
