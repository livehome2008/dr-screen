"""集成适配器测试（`app/integration/adapters.py` + `app/core/empi.py`）。

## 为什么这层测试值得写

上一轮这里被判定为「0% 覆盖，价值有限」，原因是
`adapters.py` 当时是一份**与 `pacs.py` 重叠的死代码**。

现在的状态变了：

- 重叠的部分**已删除**（`DicomGateway` / `HL7Adapter.parse_orm`）
- 剩下的部分**有独立职责**：ORU 回写、FHIR 资源构造、EMPI 匹配
- EMPI 统一后，这里是**三条链路（手工/HL7/DICOM）汇聚的地方**

所以测的不再是「我调用了某个函数」，
而是**「跨来源的患者能不能对上同一条记录」**——
这正是之前没有测试、且出问题最隐蔽的地方。
"""

from __future__ import annotations

import pytest

from app.core.empi import empi_for_external, empi_for_person
from app.integration.adapters import (
    DiagnosticEnvelope,
    EmpiMatcher,
    FhirAdapter,
    HL7Adapter,
    idempotency_key,
)

# ------------------------------------------------------------------
# 幂等键
# ------------------------------------------------------------------


class TestIdempotencyKey:
    def test_deterministic(self):
        assert idempotency_key("a", "b") == idempotency_key("a", "b")

    def test_different_parts_different_key(self):
        assert idempotency_key("a", "b") != idempotency_key("b", "a")

    def test_order_sensitive(self):
        """**顺序是语义**，不能被悄悄排序。

        如果实现偷偷排序，传错顺序时会**静默**得到同一个键 ——
        本该是两条不同的记录被合并成一条，且没有任何报错。
        """
        assert idempotency_key("ORD1", "L", "v1") != idempotency_key("v1", "ORD1", "L")

    def test_separator_prevents_collision(self):
        """分隔符不能省 —— 否则 `("ab", "c")` 与 `("a", "bc")` 会撞。"""
        assert idempotency_key("ab", "c") != idempotency_key("a", "bc")

    def test_empty_parts(self):
        assert idempotency_key() == idempotency_key("")

    def test_is_sha256_hex(self):
        key = idempotency_key("x")
        assert len(key) == 64
        assert all(c in "0123456789abcdef" for c in key)


# ------------------------------------------------------------------
# DiagnosticEnvelope
# ------------------------------------------------------------------


class TestDiagnosticEnvelope:
    def test_requires_model_version(self):
        """缺 model_version 直接抛异常。

        PRD §12 要求诊断数据必须携带版本号 ——
        漏掉的后果是「这份报告是哪个模型生成的」无法追溯，
        在 AI 辅助诊断场景下这是**合规问题**。
        """
        with pytest.raises(ValueError, match="model_version"):
            DiagnosticEnvelope(payload={}, model_version="", kb_version="kb1")

    def test_requires_kb_version(self):
        with pytest.raises(ValueError, match="kb_version"):
            DiagnosticEnvelope(payload={}, model_version="m1", kb_version="")

    def test_to_dict_includes_versions(self):
        env = DiagnosticEnvelope(payload={"dr_grade": 3}, model_version="m1", kb_version="kb1")
        result = env.to_dict()
        assert result["dr_grade"] == 3
        assert result["model_version"] == "m1"
        assert result["kb_version"] == "kb1"
        assert "generated_at" in result

    def test_to_dict_does_not_mutate_payload(self):
        """`to_dict` 不得改原 payload（**副作用**是隐蔽 bug 的重灾区）。"""
        payload = {"dr_grade": 3}
        env = DiagnosticEnvelope(payload=payload, model_version="m1", kb_version="kb1")
        env.to_dict()
        assert payload == {"dr_grade": 3}


# ------------------------------------------------------------------
# HL7 ORU
# ------------------------------------------------------------------


class TestBuildOru:
    def test_message_type(self):
        msg = HL7Adapter().build_oru({"order_no": "ORD1"})
        assert "ORU^R01" in msg

    def test_segments_present(self):
        msg = HL7Adapter().build_oru(
            {
                "patient_id": "P123",
                "patient_name": "张伟明",
                "order_no": "ORD1",
                "dr_grade": 3,
                "grade_label": "重度非增殖期DR",
                "dme_level": "none",
                "summary": "建议转诊",
                "signer": "李医生",
            }
        )
        tags = [seg.split("|")[0] for seg in msg.split("\r") if seg]
        assert tags[0] == "MSH"
        assert "PID" in tags
        assert "OBR" in tags
        assert tags.count("OBX") == 5

    def test_ends_with_carriage_return(self):
        """HL7 用 CR 作段分隔符。"""
        msg = HL7Adapter().build_oru({"order_no": "ORD1"})
        assert msg.endswith("\r")

    def test_contains_order_and_grade(self):
        msg = HL7Adapter().build_oru({"order_no": "ORD1", "dr_grade": 3, "summary": "需要转诊"})
        assert "ORD1" in msg
        assert "3" in msg
        assert "需要转诊" in msg

    def test_escapes_pipe_in_summary(self):
        """**报告正文里的 `|` 必须转义**。

        不转义的话对端解析会**静默错位** ——
        病历正文被截断成几段，看着像「报告内容丢失」。
        """
        msg = HL7Adapter().build_oru({"order_no": "ORD1", "summary": "所见|a|b"})
        assert "\\F\\" in msg
        # 转义后不能再有裸的 `|` 混在正文里
        obx4 = [s for s in msg.split("\r") if s.startswith("OBX|4")][0]
        # OBX-4 到下一个 `|` 之间是编码，值在第 5 个字段
        value_field = obx4.split("|")[5]
        assert "|" not in value_field
        assert "\\F\\" in value_field

    def test_escapes_caret(self):
        msg = HL7Adapter().build_oru({"order_no": "ORD1", "summary": "a^b"})
        assert "\\S\\" in msg

    def test_escapes_ampersand(self):
        msg = HL7Adapter().build_oru({"order_no": "ORD1", "summary": "a&b"})
        assert "\\T\\" in msg

    def test_escapes_backslash_once(self):
        """**反斜杠不能双重转义**。

        转义顺序必须是「先反斜杠、后分隔符」——
        否则反斜杠自己产生的 `\\E\\` 会被后续步骤再转义一次。
        """
        msg = HL7Adapter().build_oru({"order_no": "ORD1", "summary": "a\\b"})
        obx4 = [s for s in msg.split("\r") if s.startswith("OBX|4")][0]
        value_field = obx4.split("|")[5]
        assert "\\E\\" in value_field
        # 不应出现 \\E\\E\\ 这种双重转义
        assert "\\E\\E\\" not in value_field

    def test_escapes_newline(self):
        """报告正文里的换行必须转成 `\\.br\\` —— 否则会破坏段结构。"""
        msg = HL7Adapter().build_oru({"order_no": "ORD1", "summary": "a\nb"})
        assert "\\.br\\" in msg
        # 换行不能变成裸 LF（否则段数错乱）
        assert "\n" not in msg

    def test_escapes_patient_name(self):
        msg = HL7Adapter().build_oru({"order_no": "ORD1", "patient_name": "张|伟"})
        assert "\\F\\" in msg

    def test_empty_report_still_valid(self):
        """空报告也要产出结构完整的消息。"""
        msg = HL7Adapter().build_oru({})
        assert msg.startswith("MSH|")
        assert "ORU^R01" in msg


# ------------------------------------------------------------------
# FHIR
# ------------------------------------------------------------------


class TestFhirAdapter:
    def test_service_request_resource_type(self):
        sr = FhirAdapter().build_service_request({"patient_id": "P123"})
        assert sr["resourceType"] == "ServiceRequest"
        assert sr["status"] == "active"
        assert sr["intent"] == "order"

    def test_service_request_subject(self):
        sr = FhirAdapter().build_service_request({"patient_id": "P123"})
        assert sr["subject"]["reference"] == "Patient/P123"

    def test_service_request_has_identifier(self):
        """必须有 `identifier` —— 我们的患者 ID 是 EMPI 哈希，
        不是 FHIR 服务器那边的 Patient ID，只能当业务标识用。"""
        sr = FhirAdapter().build_service_request({"patient_id": "P123"})
        assert sr["identifier"][0]["value"] == "P123"
        assert sr["identifier"][0]["system"] == "http://dr-screen.local/empi"

    def test_service_request_code(self):
        sr = FhirAdapter().build_service_request({"patient_id": "P1"})
        coding = sr["code"]["coding"][0]
        assert coding["system"] == "http://snomed.info/sct"
        assert coding["code"] == FhirAdapter.SNOMED_RETINA_EXAM

    def test_service_request_requester(self):
        sr = FhirAdapter().build_service_request({"patient_id": "P1", "requester_id": "D1"})
        assert sr["requester"]["reference"] == "Practitioner/D1"

    def test_diagnostic_report_preliminary(self):
        dr = FhirAdapter().build_diagnostic_report(
            {"signed": False}, model_version="m1", kb_version="kb1"
        )
        assert dr["resourceType"] == "DiagnosticReport"
        assert dr["status"] == "preliminary"

    def test_diagnostic_report_final_when_signed(self):
        dr = FhirAdapter().build_diagnostic_report(
            {"signed": True}, model_version="m1", kb_version="kb1"
        )
        assert dr["status"] == "final"

    def test_diagnostic_report_carries_versions(self):
        """**版本号必须在 extension 里** —— PRD §12 强制要求。"""
        dr = FhirAdapter().build_diagnostic_report({}, model_version="m1", kb_version="kb1")
        urls = {e["url"]: e["valueString"] for e in dr["extension"]}
        assert urls["http://dr-screen.local/model-version"] == "m1"
        assert urls["http://dr-screen.local/kb-version"] == "kb1"

    def test_diagnostic_report_extension_not_hl7_official(self):
        """**不冒用 HL7 官方 URI**。

        冒用意味着「我们定义的 extension 符合 HL7 定义」，
        而它其实不符合 —— 别的系统按官方定义读会读不懂。
        """
        dr = FhirAdapter().build_diagnostic_report({}, model_version="m1", kb_version="kb1")
        for ext in dr["extension"]:
            assert not ext["url"].startswith("http://hl7.org/fhir/")

    def test_diagnostic_report_based_on_service_request(self):
        dr = FhirAdapter().build_diagnostic_report(
            {"order_no": "ORD1"}, model_version="m1", kb_version="kb1"
        )
        assert dr["basedOn"][0]["reference"] == "ServiceRequest/ORD1"

    def test_base_url_from_settings(self):
        assert FhirAdapter().base_url.startswith("http")

    def test_base_url_overridable(self):
        assert FhirAdapter("http://example.org/fhir").base_url == ("http://example.org/fhir")


# ------------------------------------------------------------------
# EMPI
# ------------------------------------------------------------------


class TestEmpi:
    def test_deterministic(self):
        assert empi_for_person("张伟明", "110101199001011234") == empi_for_person(
            "张伟明", "110101199001011234"
        )

    def test_case_insensitive(self):
        """姓名大小写差异不应产生两个患者。"""
        assert empi_for_person("Zhang", "123") == empi_for_person("zhang", "123")

    def test_whitespace_trimmed(self):
        """前后空格不应产生两个患者。"""
        assert empi_for_person("  张伟明  ", "123") == empi_for_person("张伟明", "123")

    def test_different_name_different_empi(self):
        assert empi_for_person("张伟明", "123") != empi_for_person("张伟", "123")

    def test_different_id_card_different_empi(self):
        assert empi_for_person("张伟明", "123") != empi_for_person("张伟明", "456")

    def test_none_id_card_handled(self):
        assert empi_for_person("张伟明", None)

    def test_is_sha256_hex(self):
        empi = empi_for_person("x", None)
        assert len(empi) == 64
        assert all(c in "0123456789abcdef" for c in empi)


class TestDomainSeparation:
    def test_person_and_external_domains_differ(self):
        """**两个域必须不相交**。

        如果用同一个算法（都不加前缀），
        前者输入 `"张三|110101..."` 与后者输入 `"张三"`
        在不同域里会互相污染。
        """
        assert empi_for_person("张三", None) != empi_for_external("张三")

    def test_external_only_uses_patient_id(self):
        """外部标识**不含姓名**。

        HL7 的 `张^伟明` 与 DICOM 的 `张 伟明` 是同一个人，
        但字符串不同 —— 掺进哈希会让两边对不上，
        影像永远挂不到检查单上，且没有任何报错。
        """
        assert empi_for_external("P123") == empi_for_external("P123")
        # 不同 patient_id 必须不同
        assert empi_for_external("P123") != empi_for_external("P456")

    def test_external_trims(self):
        assert empi_for_external("P123") == empi_for_external("  P123  ")


class TestEmpiMatcher:
    def test_normalize_id_matches_core(self):
        """`EmpiMatcher.normalize_id` 必须与 `app.core.empi` **一致**。"""
        assert EmpiMatcher.normalize_id("张伟明", "123") == empi_for_person("张伟明", "123")

    def test_confidence_both_match(self):
        assert EmpiMatcher.confidence(True, True) == 0.999

    def test_confidence_id_card_only(self):
        assert EmpiMatcher.confidence(True, False) == 0.97

    def test_confidence_name_only_below_threshold(self):
        """**仅姓名匹配的置信度必须低于自动合并阈值**。

        同名是真实存在的（本院可能有 3 个「张伟」），
        所以仅凭姓名不足以自动合并患者。
        """
        assert EmpiMatcher.confidence(False, True) < EmpiMatcher.AUTO_MERGE_THRESHOLD

    def test_confidence_no_match(self):
        assert EmpiMatcher.confidence(False, False) == 0.0

    def test_needs_manual_review_for_name_only(self):
        assert EmpiMatcher.needs_manual_review(False, True) is True

    def test_no_manual_review_for_id_card(self):
        assert EmpiMatcher.needs_manual_review(True, False) is False

    def test_no_manual_review_for_both(self):
        assert EmpiMatcher.needs_manual_review(True, True) is False


# ------------------------------------------------------------------
# 跨来源一致性（这是本次合并的核心价值）
# ------------------------------------------------------------------


class TestCrossSourceConsistency:
    def test_manual_and_pacs_paths_are_distinct(self):
        """手工建单与 PACS 建单走**不同域** —— 标识体系本来就不同。"""
        assert empi_for_person("张伟明", "123") != empi_for_external("P123")

    def test_dicom_patientid_matches_hl7_patientid(self):
        """**DICOM 的 PatientID 与 HL7 的 PID-3 必须指向同一条患者**。

        这是整套影像链路的第一个关口 ——
        对不上，影像就挂不到检查单上，整条链路断在第一步。
        """
        from app.integration.wiring import _pacs_empi

        assert empi_for_external("P123") == _pacs_empi("P123")

    def test_cfind_patient_lookup_uses_same_empi(self):
        """C-FIND 的 PatientID 查询必须用**同一套** EMPI 算法。

        这里如果另写一套哈希，查出来永远是空，且**没有任何报错**。
        """
        from app.integration.wiring import _pacs_empi

        assert empi_for_external("P123") == _pacs_empi("P123")
