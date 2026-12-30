---
trigger: always_on
description: 主写的任务分级、验证、文档维护与交接。权限以协作约定和用户授权为准。
---

# 迭代与验证

## 开工和分级

先按 [AGENTS.md](../../AGENTS.md) 和[角色表](../../docs/AI_COLLABORATION.md#roles)核对本机配置、禁写路径、工程登记、交接、Git 与需求。只读角色到此按分工返回分析，不执行候选程序。以下步骤由主写负责。

大范围探索前说明范围、风险和验收条件。估计核心文件数、改动量与验证层次。按最高风险分级，范围不明先按 L2，明确后调整。复核级别与[测试范围](../../docs/REQUESTS.md#test-scope)分别判断。

| 级别 | 判断 | 做法 |
| --- | --- | --- |
| L1 | 至多 3 个文件，局部低风险 | 直接验证。规约和技能演进仍须[独立复核](../../docs/AI_COLLABORATION.md#governance-review)。 |
| L2 | 4–10 个文件、单层功能或更小的非局部改动 | 按 [safe-iteration](../skills/safe-iteration/SKILL.md) 执行，交付前按 [diff-review-workflow](../skills/diff-review-workflow/SKILL.md) 复核。 |
| L3 | 超过 10 个文件、跨层或高风险 | 在 L2 基础上先拆阶段。涉及用户数据、迁移、同步断点或回测时点，动工前先请只读方给反例。 |
| L4 | 用户明确要求跨架构并行重写 | 先商定隔离范围、集成顺序和验收，保留 L3 检查。并行写入按[工作树授权](../../docs/AI_COLLABORATION.md#worktree-developer)执行。 |

每个聊天聚焦一个可验收阶段。约 10–15 个核心文件是估算会话负荷的参考。深层引擎和多页联动并存时先交付引擎、契约与单测，再另开会话接续界面和端到端验证。重阶段结束先交接。

## 验证与维护

- 变更的 Python 文件做 `py_compile`，核对 `python -m src.config` 脱敏结果，按测试计划验证，要求 0 错误、0 警告。应全量或无法确定范围时完整运行 `python -m pytest -v`。用项目解释器和临时样本库。
- 量化公式交付前除离线对照外，还须按授权只读抽核至少一个真实股日。未获准时标明待核，禁止为抽核刷新实库。工程交接只写验证结论，实库统计仅由获授权的同步角色维护于 `STATUS.local.md`。
- 功能或版本里程碑更新 [STATUS](../../STATUS.md) 的能力、版本、验证范围与待办，在[开发日志](../../docs/DEVELOPER_CONTEXT.md)第 9 节追加摘要。用户操作有变同步 README 和用户指南，优先级有变更新路线图。
- 长期取舍记入 [DECISIONS](../../DECISIONS.md#governance)。已复现并修复的非显然陷阱在 [PITFALLS](../../docs/PITFALLS.md) 记现象、根因和验证办法。禁止写入私有数据或本机参数。

## Windows 与 Git

PowerShell 5.1 分行执行，检查外部命令的 `$LASTEXITCODE`。带引号的解释器路径用 `&` 调用。避免嵌套引号和重定向歧义。文档用 UTF-8。仓库所有权告警按本机配置单次传 `-c safe.directory`。交付授权和推送前检查见[发布技能](../skills/release-and-push-github/SKILL.md)。
