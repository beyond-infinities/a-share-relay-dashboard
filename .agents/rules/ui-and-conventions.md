---
trigger: always_on
description: React 和本机接口的展示约束、A 股视觉约定与交互验证。
---

# 界面与交互

## 新界面与共同约定

按[当前架构](../../docs/ROADMAP.md#streamlit)在 `frontend/` 使用现有 React、TypeScript 与 ECharts。通过本机 HTTP 接口访问业务能力。界面按[数据契约](../../docs/DATA_CONTRACTS.md)展示来源、日期、缺项、加载与失败，保留零值和未知的差别。切换日期或对象时防止旧请求覆盖新结果，写操作按实际回执反馈。

保护编辑中的笔记，避免刷新或重复点击造成隐式提交。公版支持空扩展，不引入私有路径、文案或资源。跨端变化核对相同样本、日期、口径与错误状态。按影响验证窄屏、长表、图表和键盘交互。

- **Colors**: Red (`#ef4444`) = Up / Profit / Hot / Danger; Green (`#22c55e`) = Down / Loss / Safe headroom; Orange (`#f59e0b`) = Divergence / Warning; Cyan (`#38bdf8`) = Freeze zone / Sell marker (`S`) / Limit-up line.
- **Percentages & Prices**:
  - Severe-anomaly deviations, T+1..T+5 headroom percentages, and related badges MUST display **2 decimal places** (`.2f%`); trigger ratios display **3 decimal places** (`.3f`); prices display **2 decimal places** (`¥xx.xx`).
  - Always display `数据日` when anomaly metrics can come from cached/blended daily bars so stale closes are never hidden.

- 使用统计仅在实际切页或明确操作时记录，限本机存储，统计故障不得阻断页面任务。
- 网络默认值和配置状态来自本机服务。界面与错误提示不得返回推送地址、凭据或个人路径。
- 按用户任务核对入口、空数据、缺项、冲突和恢复路径。关键判定在服务和业务层保留可复现的离线测试。
