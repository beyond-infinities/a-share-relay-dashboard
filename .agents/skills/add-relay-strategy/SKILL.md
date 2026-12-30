---
name: add-relay-strategy
description: 评估或按已确认口径接入连板策略，核对选股、回测和盘后探测的一致性。研究假设和实盘操作分开处理。
---

# 策略研究与接入

按[协作约定](../../../docs/AI_COLLABORATION.md#roles)区分研究、工程改动和实库授权。只讨论想法时给出可被推翻的假设、已有策略能否复用、最小验证与局限。未确认口径不注册策略。私有研究不进入公版，通用化后公开仍由用户决定。

## 实现前

- 写明每个输入在什么日期和时刻可得、信号与可成交时点、缺失与停牌处理、参数范围及对照策略。核对 [数据契约](../../../docs/DATA_CONTRACTS.md) 和 `src/strategy_engine.py` 的 `load_backtest_panel()`，不要把回看结果用作事前条件。
- 例如第 2 日形成候选、第 4 日才确认的合成样本，截到第 2 日应看不到第 4 日的确认。改变未来数据不应改写早期可见信号。若无法确定某一列何时可得，停止使用该列并说明缺证。

## 获准接入与验收

1. 在 `src/strategies.py` 复用 `BaseStrategy`、`param_specs`、`select_candidates()` 和 `STRATEGY_REGISTRY`。核对 `src/experience_strategy.py` 的参数校验、策略列表与结果字段。不要在界面里重新计算信号。
2. 在临时样本逐日截断原始输入后重建面板，对照全量回放和 `run_eod_probe()`。分别核对候选、实际可成交性、T+1、涨跌停、空样本及交易成本。列清收盘假设与次日执行差异。发现未来信息或不可解释差异时保留反例，停止宣称策略有效。
3. 扩展 [策略测试](../../../tests/test_strategy.py) 与[接口测试](../../../tests/test_experience_strategy.py)，记录样本区间、基准与局限，更新受影响的契约与用户说明。实库抽核按[迭代规则](../../rules/iteration-discipline.md)另行处理，禁止自动同步、下单或推送。
