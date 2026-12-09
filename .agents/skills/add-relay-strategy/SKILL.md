---
name: add-relay-strategy
description: >-
  Use when designing, implementing, backtesting, and exposing a new A-share
  short-term cross-sectional strategy in src/strategies.py and Tab 6 Strategy Lab.
---

# Add Relay Strategy (Skeleton)

> Status: Minimal scaffold — expand with parameter templates and benchmark benchmarks as new strategies are added.

## Outline

1. **Confirm Signal Inputs**: Check whether required features already exist in `load_backtest_panel()` (`src/strategy_engine.py`) or need new DuckDB CTE columns (ensure zero lookahead bias).
2. **Implement Strategy Class**: Subclass `BaseStrategy` in `src/strategies.py`, declare `param_specs`, implement `select_candidates()`, and register in `STRATEGY_REGISTRY`.
3. **Verify Realism & Performance**: Run A-share T+1 / limit-up-down / ZT-hold backtest on `data/history.duckdb` and inspect `run_eod_probe()` output.
4. **Add Tests & Docs**: Add unit tests in `tests/test_strategy.py`, run `pytest -v`, and record strategy rules in `STATUS.md` / `docs/USER_GUIDE.md`.
