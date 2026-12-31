---
trigger: always_on
description: React 和本机接口的展示约束、A 股视觉约定与交互验证。
---

# 界面与交互

## 页面框架、看板、图表

按 [ADR-048](../../DECISIONS.md#adr-048) 和[目录契约](../../docs/DATA_CONTRACTS.md#board-directory)维护 React 主界面。新增、拆分、移动或改名可独立阅读的内容时，先查 `frontend/src/components/catalog.ts` 和现有组件。

- 页面框架负责一级功能分组、导航、搜索、公共工具栏和窄屏抽屉。每个二级入口只对应一个看板。看板组织图表顺序、布局和选择联动，继续按需加载。
- 图表是最小可复用展示单元，包括可独立定位的表格、指标组和编辑区。先复用已有图表及标识，只有含义或交互确实独立时才新增。标题用 `ChartTitle` 引用同一份定义，计数、日期、筛选和操作留在标题旁。可自由组合的看板用 `BoardCharts` 按登记顺序装配。强联动表单保留共享状态和提交边界。
- 例如把「双层周期观察」放到另一个看板，复用组件与图表标识，并验证各看板的独立落点。给梯队表加列、换颜色、更新弹窗或行内详情，不增加目录层级。内嵌只读兼容页不接入主框架。
- 增改入口须核对目录与实装、旧书签、跨看板复用、同页定位、异步空态、键盘和窄屏。检查切页取消后草稿和选中项仍在，定位不触发提交、同步或回测。不在导航层新增业务判断、数据权限或网络调用。移除旧入口或变更兼容范围先按协作约定确认。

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
