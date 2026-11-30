# 数据目录

## images/

按 `order_id` 分目录存放原始上传影像：

```
data/images/{order_id}/{timestamp}.{jpg|png|dcm}
```

原图**只读保留**，不做原地修改。预处理后的中间量（黑边裁剪框、视盘/黄斑坐标、象限基准、
反光抑制统计）存放在数据库 `image_assets.preprocessing` 字段中，不落盘。

## exports/

导出的监管报表、审计导出文件。

## 备份

```bash
tar czf dr_backup_$(date +%F).tar.gz data/ knowledge/ .env
```

数据库单独备份：

```bash
# SQLite
cp backend/drscreen.db backups/drscreen_$(date +%F).db

# PostgreSQL
pg_dump -U drscreen dr_screen > backups/dr_screen_$(date +%F).sql
```

## 保留策略

| 数据 | 保留 | 依据 |
|---|---|---|
| 影像原图 | 按院内病历保存年限（建议 ≥15 年） | 医疗数据惯例 |
| 审计日志 | ≥3 年 | PRD FR-10-02 |
| 知识库条目 | 永久（版本化，不物理删除，用 deprecated 标记） | PRD FR-6-02 |
| 偏差样本 | 永久 | 用于模型迭代（FR-9-03） |
| 推理结果 | 与影像同期 | 支撑 FR-10-04 完整复现 |
