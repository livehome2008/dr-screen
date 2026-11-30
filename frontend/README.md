# 前端

React 18 + TypeScript + Vite + Ant Design + Three.js。

## 页面

| 路由 | 页面 | 对应 PRD |
|---|---|---|
| `/worklist` | 阅片工作台 | FR-7-01 待复核队列（按风险分排序） |
| `/capture` | 影像采集 | FR-1/FR-2 上传 + 质控 + 重拍工单 |
| `/review/:orderId` | 复核页 | FR-7-02 一屏三栏 |
| `/knowledge` | 知识中枢 | FR-6 问答 / 检索调试 / 条目管理 |
| `/quality` | 质控看板 | FR-9 一致性 / 漂移 / 漏诊复盘 / 审计链 |
| `/three` | 3D 患教 | FR-12 3D 眼球 + 病灶解释 |

## 开发

```bash
npm install
npm run dev      # http://127.0.0.1:5173，/api 代理到 127.0.0.1:8000
```

改后端地址：`VITE_API_TARGET=http://<host>:8000 npm run dev`

## 构建

```bash
npm run build    # 产物在 dist/
```

Docker 构建见 `deploy/Dockerfile.frontend`，nginx 配置见 `deploy/nginx.conf`。

## 合规说明

- 全站顶部常驻免责条（AI 辅助意见，不构成诊断）
- 报告"依据引用"区在无引用时显示红色告警，提示不可签发
- 3D 页面顶部与 3D 画布底部双处标注"示意可视化，不用于诊断与测量"
- 3D 组件在 WebGL 不可用时降级提示，不白屏

## 组件

| 组件 | 说明 |
|---|---|
| `components/FundusViewer.tsx` | 眼底图 + 病灶框叠加，画布点击反查最近病灶，与列表双向联动 |
| `three/Eyeball3D.tsx` | 参数化生成的 3D 眼球（巩膜壳 + 视网膜面 + 视神经 + 象限分区线），零外部资产 |
