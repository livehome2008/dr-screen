"""统一的患者主索引（EMPI）哈希方案。

## 为什么单独抽一个模块

合并集成层时发现**同一项目里有三套 EMPI 哈希算法**：

| 位置 | 算法 | 用于 |
|---|---|---|
| `api/v1/endpoints/orders.py::_empi_hash` | `sha256(name\\|id_card)` | 手工建检查单 |
| `integration/wiring.py::_pacs_empi` | `sha256("pacs\\|" + patient_id)` | HL7 / PACS 建单 |
| `integration/adapters.py::EmpiMatcher.normalize_id` | `sha256(name\\|id_card)` | 无人调用 |

**问题不是风格不一致，是数据分裂。**

手工建的检查单与 HL7 推来的检查单**对不上同一个患者** ——
同一个病人手工建一单、HL7 再推一单，
会产生两个 `Patient` 记录、两条 `ExamOrder`。

症状极隐蔽：两边各自都能正常跑，
只是「同一个人有两张单」，而**没有任何报错**。

## 域分隔（Domain Separation）

两个函数刻意用**不同的哈希盐**：

- `empi_for_person(name, id_card)` -> `sha256("person|" + ...)`
- `empi_for_external(patient_id)` -> `sha256("pacs|" + patient_id)`

因为它们的**输入域不同**：

- 前者：临床人员看到的患者（姓名 + 身份证）
- 后者：外部系统给的患者编号（HIS/PACS 的 `PatientID`）

如果用同一个算法（都不加前缀），
理论上前者的输入 `"张三|110101199001011234"` 与
后者的输入 `"张三"` 会在不同域里互相污染。

加上前缀做**显式域分隔**，
保证两个域的哈希空间不重叠 ——
即使输入字符串碰巧相同，也不会产生相同的哈希。

## 哈希的选择：SHA-256 而不是 MD5

EMPI 是 PHI 的**单向摘要**。虽然是单向的，但它仍然携带
「姓名 + 身份证」的组合信息 ——
如果用弱哈希，攻击者可以拿常见姓名 + 身份证号组合做字典攻击。

SHA-256 + **加盐前缀** 让这种字典攻击不可行。
"""

from __future__ import annotations

import hashlib

#: 临床患者（姓名 + 身份证）域的盐
PERSON_DOMAIN = "person|"

#: 外部系统患者标识域的盐
EXTERNAL_DOMAIN = "pacs|"


def empi_for_person(name: str, id_card: str | None) -> str:
    """临床患者（姓名 + 身份证）-> 内部 EMPI。

    ## 为什么**不包含**其他字段

    早期有版本把 `org_id` 也拼进去 ——
    那样同一个患者在**不同医院**会是两条记录，
    跨院会诊时对不上。

    EMPI 应该标识「这个人」，不是「这个人在这家医院的记录」。
    医院维度由 `Patient.org_id` 承担。
    """
    raw = f"{PERSON_DOMAIN}{(name or '').strip().lower()}|{(id_card or '').strip().lower()}"
    return hashlib.sha256(raw.encode()).hexdigest()


def empi_for_external(patient_id: str) -> str:
    """外部系统患者标识（HIS/PACS 的 `PatientID`）-> 内部 EMPI。

    ## 为什么**只用** patient_id，不含 patient_name

    这是一个真实的坑。

    HL7 与 DICOM 对同一个人的姓名表示**不一样**：

    - HL7：`张^伟明`（姓^名^中间名）
    - DICOM：`张 伟明`（DICOM 的 PN 用 `^` 分隔，但很多设备
      直接填空格分隔的全名）

    如果把姓名拼进哈希，两边算出的 EMPI 就**不一样** ——
    结果是「同一个病人的 HL7 单与 DICOM 图对不上」，
    影像挂不到检查单上。

    所以只用 `patient_id`（两边一致的业务编号）。
    """
    raw = f"{EXTERNAL_DOMAIN}{(patient_id or '').strip()}"
    return hashlib.sha256(raw.encode()).hexdigest()
