---
trigger: always_on
description: Python 业务边界、数据契约、兼容迁移、性能与缓存约束。
---

# 业务与契约

## 职责

- 依[迭代规则](iteration-discipline.md)分级。业务判定与计算放在 `src/`，保持与界面解耦。HTTP 层负责参数、权限边界、错误与序列化。React 展示服务返回的业务判定。公版代码、测试及构建须可在无私有扩展时独立运行。
- 先定义兼容范围。增改表、数据模型、结构化文件、外部端点或跨模块接口时，同步更新 [DATA_CONTRACTS.md](../../docs/DATA_CONTRACTS.md) 及其变更记录，核对旧库、调用方和 `tests/test_contracts.py`。保留门面与再导出，移除承诺另行裁决。
- 在 `tests/` 补离线反例。大重构前后用临时样本核对迁移、黄金结果、用户数据和端到端流程。只有获准接触本机数据时才按授权使用 `src.diagnostics` 核对只读指纹。新增依赖须兼容 GPL-3.0-or-later，维持现有 `pandas<3.0.0` 约束。

## 迁移与审计

- 通过 `src/migrations.py` 管理双库版本、`schema_migrations`、SQLite `PRAGMA user_version` 与升级前备份。按 [AGENTS.md](../../AGENTS.md) 保护笔记、成交、主观标签、题材与任务记录。
- A 类默认采用可兼容增量，如新表、索引、带默认值或可空的列、扩展 JSON 键。B 类只重算派生结果，不改原始行情或个人资产。C 类改主键、删列、改单位等破坏性操作默认禁止，须已批准的 ADR、迁移前备份和 `tests/test_migrations.py` 里的幂等验证。
- 新增后台同步、维护或按需回写经 `SyncJobManager` 或 `record_standalone_job_log()` 记录 `JobLogRecord`，含 `schema_version`、`db_delta` 与 `extra`。凭据、Webhook 和代理信息脱敏。

## 性能与正确性

- DuckDB 同一视图的多表读取合并到单次只读连接，批量取数，禁止逐股开库。优化前后在相同输入核对结果、耗时和调用次数。
- SQL 粗筛须保留所有可能命中的样本，用无预筛结果作对照。核对时间边界、停牌、缺项和除权。无法证明等价时保留精算。
- 缓存键覆盖请求参数、数据版本与失效条件，核对写后变化和跨日隔离。HTTP 接口不依赖界面缓存。
- 本地足量或查看历史日时避免重复联网。保留原有单股盘后恰缺一日才自动补齐的限制、连接和读取超时及短期缓存，勿将按需写入隐含在只读查询中。
