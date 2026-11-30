"""生成知识库条目（K1–K7），输出 knowledge/entries.jsonl。

说明：
- 本条目集为**工程演示用示例语料**，用于打通链路与评测基线。
- 正式注册版本必须由医学部基于获授权的指南原文逐条录入（PRD §16 R6 版权风险）。
- 每条携带三元组元数据：来源 + 版本 + 生效日期（PRD 原则 3）。
- 每条同时携带 `next_review_date`（下次复审到期日）。到期未复核的条目
  会从检索中排除 —— 知识库正式化的"定期复审"在语料层也要成立。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

KB_VERSION = "KB-20261129-1"

#: 各域复审周期（月），与 knowledge/manifest.json 的 review_policy 一致
REVIEW_INTERVAL_MONTHS: dict[str, int] = {
    "K1": 36,
    "K2": 24,
    "K3": 24,
    "K4": 12,
    "K5": 12,
    "K6": 12,
    "K7": 3,
    "K8": 12,
    "K9": 12,
}


def _review_due(domain: str, base: datetime) -> str:
    """按域复审周期计算下次复审日。"""
    months = REVIEW_INTERVAL_MONTHS.get(domain, 12)
    return (base + timedelta(days=int(months * 30.4))).strftime("%Y-%m-%d")


ENTRIES: list[dict] = [
    # ---------------- K1 分级标准 ----------------
    {
        "id": "K1-ICDR-001",
        "domain": "K1",
        "title": "ICDR 糖尿病视网膜病变严重程度分级",
        "clause_no": "1.1",
        "section_path": "国际临床 DR 严重程度分级",
        "source_doc": "International Clinical Diabetic Retinopathy (ICDR) Disease Severity Scale",
        "publisher": "国际糖尿病视网膜病变分级共识",
        "version": "2010",
        "effective_date": "2010-01-01",
        "evidence_level": "共识",
        "population": [],
        "access_level": "staff",
        "status": "active",
        "tags": ["grade_0", "grade_1", "grade_2", "grade_3", "grade_4", "grading"],
        "content": (
            "ICDR 五级分级：无糖尿病视网膜病变；轻度非增殖期 DR；中度非增殖期 DR；"
            "重度非增殖期 DR；增殖期 DR。分级由双眼分别判定，整体结论以较重眼为准。"
        ),
    },
    {
        "id": "K1-421-001",
        "domain": "K1",
        "title": "4:2:1 规则（重度 NPDR 判据）",
        "clause_no": "2.3",
        "section_path": "重度 NPDR 判定规则",
        "source_doc": "ICDR Disease Severity Scale（4:2:1 规则）",
        "publisher": "国际糖尿病视网膜病变分级共识",
        "version": "2010",
        "effective_date": "2010-01-01",
        "evidence_level": "共识",
        "population": [],
        "access_level": "staff",
        "status": "active",
        "tags": ["grade_3", "4_2_1", "rule", "irma"],
        "content": (
            "重度非增殖期 DR 判定需满足以下任一条件："
            "4 个象限各有超过 20 处视网膜内出血；"
            "在至少 2 个象限有明确静脉串珠；"
            "在至少 1 个象限有显著 IRMA。"
            "任一条件成立即判定为重度非增殖期 DR。"
        ),
    },
    {
        "id": "K1-PDR-001",
        "domain": "K1",
        "title": "增殖期 DR 判定",
        "clause_no": "2.5",
        "section_path": "PDR 定义",
        "source_doc": "ICDR Disease Severity Scale",
        "publisher": "国际糖尿病视网膜病变分级共识",
        "version": "2010",
        "effective_date": "2010-01-01",
        "evidence_level": "共识",
        "population": [],
        "access_level": "staff",
        "status": "active",
        "tags": ["grade_4", "nv", "rule"],
        "content": (
            "增殖期 DR 表现为出现新生血管（NV），可伴玻璃体积血、纤维血管增殖、"
            "牵拉性视网膜脱离。出现新生血管即可判定为增殖期 DR。"
        ),
    },
    {
        "id": "K1-IRMA-001",
        "domain": "K1",
        "title": "IRMA 与新生血管的鉴别",
        "clause_no": "2.6",
        "section_path": "病灶鉴别",
        "source_doc": "ICDR Disease Severity Scale",
        "publisher": "国际糖尿病视网膜病变分级共识",
        "version": "2010",
        "effective_date": "2010-01-01",
        "evidence_level": "共识",
        "population": [],
        "access_level": "staff",
        "status": "active",
        "tags": ["irma", "nv", "grading"],
        "content": (
            "IRMA 位于视网膜内，形态为迂曲扩张的血管，不跨越视网膜层；"
            "新生血管常自视盘或血管弓新生，可位于视网膜表面或玻璃体。"
            "IRMA 计入 4:2:1 规则的第三项判据。"
        ),
    },
    # ---------------- K2 诊疗指南 ----------------
    {
        "id": "K2-REFERRAL-001",
        "domain": "K2",
        "title": "转诊指征：中度及以上 DR",
        "clause_no": "4.1",
        "section_path": "转诊与分级诊疗",
        "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
        "publisher": "国家卫生健康委相关专家共识",
        "version": "2023",
        "effective_date": "2023-06-01",
        "evidence_level": "推荐意见",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["referral", "grade_2", "grade_3", "grade_4"],
        "content": (
            "中度非增殖期 DR 及以上者应转诊至上级医疗机构眼科进一步评估与治疗；"
            "增殖期 DR 应立即转诊。"
        ),
    },
    {
        "id": "K2-DME-001",
        "domain": "K2",
        "title": "糖尿病黄斑水肿的评估要求",
        "clause_no": "5.2",
        "section_path": "糖尿病黄斑水肿",
        "source_doc": "我国糖尿病视网膜病变临床诊疗指南",
        "publisher": "中华医学会眼科学分会",
        "version": "2022",
        "effective_date": "2022-01-01",
        "evidence_level": "推荐意见",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["dme", "oct"],
        "content": (
            "糖尿病黄斑水肿的判定与中心受累情况需结合 OCT 检查确认。"
            "单纯依据彩色眼底照相的硬性渗出位置只能作为提示，不足以确定中心受累。"
        ),
    },
    {
        "id": "K2-NV-001",
        "domain": "K2",
        "title": "新生血管的处置原则",
        "clause_no": "6.1",
        "section_path": "增殖期病变管理",
        "source_doc": "我国糖尿病视网膜病变临床诊疗指南",
        "publisher": "中华医学会眼科学分会",
        "version": "2022",
        "effective_date": "2022-01-01",
        "evidence_level": "推荐意见",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["nv", "referral_immediate", "treatment"],
        "content": (
            "一旦确诊增殖期 DR 或疑似新生血管，应尽快转诊至具备眼底激光与玻璃体手术条件的医院，"
            "由专科医师评估抗血管生成治疗与激光治疗指征。"
        ),
    },
    {
        "id": "K2-PREG-001",
        "domain": "K2",
        "title": "妊娠期合并糖尿病视网膜病变管理",
        "clause_no": "7.4",
        "section_path": "特殊人群",
        "source_doc": "糖尿病视网膜病变特殊人群管理专家共识",
        "publisher": "中华医学会眼科学分会",
        "version": "2023",
        "effective_date": "2023-03-01",
        "evidence_level": "推荐意见",
        "population": ["pregnancy"],
        "access_level": "doctor",
        "status": "active",
        "tags": ["population_pregnancy", "followup", "dme"],
        "content": (
            "妊娠期合并糖尿病患者眼底检查频率高于常规；"
            "合并中度及以上 DR 或黄斑水肿者建议每 3 个月复查眼底，"
            "并由内分泌科与眼科联合管理，血糖控制目标应个体化。"
        ),
    },
    # ---------------- K3 治疗与用药（不出剂量） ----------------
    {
        "id": "K3-ANTI-VEGF-001",
        "domain": "K3",
        "title": "抗血管生成治疗适应证范围",
        "clause_no": "8.1",
        "section_path": "药物治疗",
        "source_doc": "抗血管内皮生长因子类药物说明书（适应证章节）",
        "publisher": "药品说明书",
        "version": "2024",
        "effective_date": "2024-01-01",
        "evidence_level": "说明书",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["treatment", "anti_vegf", "dme"],
        "content": (
            "抗血管生成类药物适用于糖尿病视网膜病变合并黄斑水肿的治疗适应证，"
            "具体用药方案须由专科医师依据 OCT 结果与全身情况评估决定。"
            "本条目不提供剂量信息。"
        ),
    },
    # ---------------- K4 影像与设备 ----------------
    {
        "id": "K4-SHOOT-001",
        "domain": "K4",
        "title": "免散瞳眼底照相拍摄规范",
        "clause_no": "9.1",
        "section_path": "采集规范",
        "source_doc": "糖尿病视网膜病变眼底照相拍摄规范",
        "publisher": "本产品设备参数与拍摄规范文档",
        "version": "v1",
        "effective_date": "2026-01-01",
        "evidence_level": "操作规范",
        "population": [],
        "access_level": "staff",
        "status": "active",
        "tags": ["capture", "qc", "quality"],
        "content": (
            "拍摄 45 度后极部彩色眼底照，图像应完整包含视盘、黄斑与血管弓。"
            "拍摄前嘱患者注视注视灯，暗适应 2 至 3 分钟以扩大瞳孔；"
            "拍摄者需清除睫毛入镜并擦拭镜头，避免反光与污渍遮挡。"
        ),
    },
    {
        "id": "K4-QC-001",
        "domain": "K4",
        "title": "图像不合格的常见原因与处理",
        "clause_no": "9.3",
        "section_path": "采集规范",
        "source_doc": "糖尿病视网膜病变眼底照相拍摄规范",
        "publisher": "本产品设备参数与拍摄规范文档",
        "version": "v1",
        "effective_date": "2026-01-01",
        "evidence_level": "操作规范",
        "population": [],
        "access_level": "staff",
        "status": "active",
        "tags": ["qc", "quality", "retake"],
        "content": (
            "常见不合格原因包括：运动模糊、曝光不足或过度、睫毛遮挡、镜头污渍、"
            "瞳孔过小、视野偏移未包含视盘与黄斑。"
            "出现上述情况应现场重拍，不应将不可用图像提交阅片。"
        ),
    },
    # ---------------- K5 报告规范 ----------------
    {
        "id": "K5-TPL-001",
        "domain": "K5",
        "title": "结构化报告固定字段",
        "clause_no": "10.1",
        "section_path": "报告规范",
        "source_doc": "糖尿病视网膜病变辅助筛查报告规范（本产品）",
        "publisher": "本产品质量体系文件",
        "version": "TPL-v1",
        "effective_date": "2026-01-01",
        "evidence_level": "内部规范",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["report", "template"],
        "content": (
            "报告固定包含：检查信息、图像质量、病灶所见、分级结论、DME 提示、"
            "随访建议、依据引用、医师意见。字段缺失时不得签发。"
        ),
    },
    {
        "id": "K5-TERM-001",
        "domain": "K5",
        "title": "报告用词与合规要求",
        "clause_no": "10.3",
        "section_path": "报告规范",
        "source_doc": "糖尿病视网膜病变辅助筛查报告规范（本产品）",
        "publisher": "本产品质量体系文件",
        "version": "TPL-v1",
        "effective_date": "2026-01-01",
        "evidence_level": "内部规范",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["report", "compliance"],
        "content": (
            "报告中应使用「提示」「建议」「需进一步评估」等表述，"
            "避免使用「确诊」「必须手术」「治愈」等断言性词汇。"
            "AI 生成内容须标注为辅助参考，最终结论由医师签名确认。"
        ),
    },
    # ---------------- K6 随访路径 ----------------
    {
        "id": "K6-FU-0",
        "domain": "K6",
        "title": "无 DR 随访间隔",
        "clause_no": "11.1",
        "section_path": "随访路径",
        "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
        "publisher": "国家卫生健康委相关专家共识",
        "version": "2023",
        "effective_date": "2023-06-01",
        "evidence_level": "推荐意见",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["grade_0", "followup_12m", "followup"],
        "content": "无糖尿病视网膜病变者，建议 12 个月复查眼底照相；合并血糖控制不佳者应缩短复查间隔。",
    },
    {
        "id": "K6-FU-1",
        "domain": "K6",
        "title": "轻度 NPDR 随访间隔",
        "clause_no": "11.2",
        "section_path": "随访路径",
        "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
        "publisher": "国家卫生健康委相关专家共识",
        "version": "2023",
        "effective_date": "2023-06-01",
        "evidence_level": "推荐意见",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["grade_1", "followup_6_12m", "followup"],
        "content": "轻度非增殖期 DR，建议 6 至 12 个月复查眼底照相。",
    },
    {
        "id": "K6-FU-2",
        "domain": "K6",
        "title": "中度 NPDR 随访间隔",
        "clause_no": "11.3",
        "section_path": "随访路径",
        "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
        "publisher": "国家卫生健康委相关专家共识",
        "version": "2023",
        "effective_date": "2023-06-01",
        "evidence_level": "推荐意见",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["grade_2", "followup_3_6m", "followup", "referral"],
        "content": (
            "中度非增殖期 DR，建议 3 至 6 个月复查眼底照相，"
            "同时应转诊至上级医疗机构眼科进一步评估。"
        ),
    },
    {
        "id": "K6-FU-3",
        "domain": "K6",
        "title": "重度 NPDR 随访间隔",
        "clause_no": "11.4",
        "section_path": "随访路径",
        "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
        "publisher": "国家卫生健康委相关专家共识",
        "version": "2023",
        "effective_date": "2023-06-01",
        "evidence_level": "推荐意见",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["grade_3", "followup_1_3m", "followup", "referral"],
        "content": ("重度非增殖期 DR，建议 1 至 3 个月复查，并应尽快转诊至上级医疗机构眼科。"),
    },
    {
        "id": "K6-FU-4",
        "domain": "K6",
        "title": "增殖期 DR 处置",
        "clause_no": "11.5",
        "section_path": "随访路径",
        "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
        "publisher": "国家卫生健康委相关专家共识",
        "version": "2023",
        "effective_date": "2023-06-01",
        "evidence_level": "推荐意见",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["grade_4", "referral_immediate", "referral"],
        "content": "增殖期 DR 应立即转诊至上级医疗机构眼科处理，不宜等待常规复查周期。",
    },
    {
        "id": "K6-FU-DME",
        "domain": "K6",
        "title": "合并疑似黄斑水肿的随访",
        "clause_no": "11.6",
        "section_path": "随访路径",
        "source_doc": "糖尿病视网膜病变分级诊疗服务技术方案",
        "publisher": "国家卫生健康委相关专家共识",
        "version": "2023",
        "effective_date": "2023-06-01",
        "evidence_level": "推荐意见",
        "population": [],
        "access_level": "doctor",
        "status": "active",
        "tags": ["dme", "followup_1_3m", "oct"],
        "content": (
            "疑似糖尿病黄斑水肿者建议 1 至 3 个月内完成 OCT 检查确认，"
            "并按分级结果确定进一步复查间隔。"
        ),
    },
    {
        "id": "K6-PREG-FU",
        "domain": "K6",
        "title": "妊娠期随访路径",
        "clause_no": "11.7",
        "section_path": "随访路径",
        "source_doc": "糖尿病视网膜病变特殊人群管理专家共识",
        "publisher": "中华医学会眼科学分会",
        "version": "2023",
        "effective_date": "2023-03-01",
        "evidence_level": "推荐意见",
        "population": ["pregnancy"],
        "access_level": "doctor",
        "status": "active",
        "tags": ["population_pregnancy", "followup_3_6m", "followup"],
        "content": "妊娠期合并糖尿病者建议每 3 个月复查眼底照相，孕期血糖与血压应同步监测。",
    },
    # ---------------- K7 患教素材 ----------------
    {
        "id": "K7-EDU-001",
        "domain": "K7",
        "title": "什么是糖尿病视网膜病变",
        "clause_no": "12.1",
        "section_path": "疾病科普",
        "source_doc": "糖尿病视网膜病变患者教育手册",
        "publisher": "本产品医学部审核患教库",
        "version": "2026-Q1",
        "effective_date": "2026-01-01",
        "evidence_level": "科普",
        "population": [],
        "access_level": "patient",
        "status": "active",
        "tags": ["education", "basic"],
        "content": (
            "糖尿病视网膜病变是长期高血糖造成的视网膜血管损伤。"
            "早期往往没有症状，等感觉到视力下降时通常已经比较严重。"
            "定期眼底检查是唯一能早发现的方法。"
        ),
    },
    {
        "id": "K7-EDU-002",
        "domain": "K7",
        "title": "出血和渗出是什么意思",
        "clause_no": "12.2",
        "section_path": "疾病科普",
        "source_doc": "糖尿病视网膜病变患者教育手册",
        "publisher": "本产品医学部审核患教库",
        "version": "2026-Q1",
        "effective_date": "2026-01-01",
        "evidence_level": "科普",
        "population": [],
        "access_level": "patient",
        "status": "active",
        "tags": ["education", "lesion", "he", "ex"],
        "content": (
            "视网膜出血表现为眼底出现点状或斑状的血点，"
            "硬性渗出表现为黄色的小点或斑块。"
            "这些改变提示血管已经受到损伤，需要按时复查并控制血糖。"
        ),
    },
    {
        "id": "K7-EDU-003",
        "domain": "K7",
        "title": "为什么要按时复查",
        "clause_no": "12.3",
        "section_path": "疾病科普",
        "source_doc": "糖尿病视网膜病变患者教育手册",
        "publisher": "本产品医学部审核患教库",
        "version": "2026-Q1",
        "effective_date": "2026-01-01",
        "evidence_level": "科普",
        "population": [],
        "access_level": "patient",
        "status": "active",
        "tags": ["education", "followup", "adherence"],
        "content": (
            "定期复查能在病情变重之前发现问题。"
            "复查间隔由医生根据本次结果确定，"
            "按时复查可以大大降低失明风险。"
        ),
    },
    {
        "id": "K7-EDU-004",
        "domain": "K7",
        "title": "日常可以做什么",
        "clause_no": "12.4",
        "section_path": "生活方式",
        "source_doc": "糖尿病视网膜病变患者教育手册",
        "publisher": "本产品医学部审核患教库",
        "version": "2026-Q1",
        "effective_date": "2026-01-01",
        "evidence_level": "科普",
        "population": [],
        "access_level": "patient",
        "status": "active",
        "tags": ["education", "lifestyle"],
        "content": (
            "控制好血糖、血压和血脂有助于延缓病情进展。"
            "建议规律作息、适度运动、少吃高糖高油食物、戒烟限酒。"
            "具体用药方案请遵医嘱，不要自行调整药物。"
        ),
    },
    {
        "id": "K7-EDU-005",
        "domain": "K7",
        "title": "出现哪些情况要马上就医",
        "clause_no": "12.5",
        "section_path": "就医提示",
        "source_doc": "糖尿病视网膜病变患者教育手册",
        "publisher": "本产品医学部审核患教库",
        "version": "2026-Q1",
        "effective_date": "2026-01-01",
        "evidence_level": "科普",
        "population": [],
        "access_level": "patient",
        "status": "active",
        "tags": ["education", "emergency", "redline"],
        "content": (
            "如果出现突然的视力明显下降、眼前大片黑影、"
            "闪光感或眼痛，请立即前往眼科急诊就诊，不要等待下次复查。"
        ),
    },
]


def main() -> None:
    root = Path(__file__).resolve().parents[3] / "knowledge"
    root.mkdir(parents=True, exist_ok=True)
    out = root / "entries.jsonl"
    base = datetime.now(UTC)
    rows: list[dict] = []
    for e in ENTRIES:
        row = dict(e)
        # 每条补上下次复审到期日（按域周期），复审逾期者会被检索层排除
        row["next_review_date"] = _review_due(row["domain"], base)
        rows.append(row)
    with out.open("w", encoding="utf-8") as f:
        for e in rows:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    meta = root / "snapshot.json"
    meta.write_text(
        json.dumps(
            {
                "kb_version": KB_VERSION,
                "entry_count": len(rows),
                "domains": sorted({e["domain"] for e in rows}),
                "review_interval_months": REVIEW_INTERVAL_MONTHS,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"写入 {len(rows)} 条知识条目 -> {out}")
    for d in sorted({e["domain"] for e in rows}):
        print(f"  {d}: {sum(1 for e in rows if e['domain'] == d)}")


if __name__ == "__main__":
    main()
