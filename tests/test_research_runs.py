"""All checks use temporary synthetic data. No archived quotes, accounts or network."""
import json
from dataclasses import replace
from datetime import datetime

import pandas as pd
import pytest

from src import research_runs as runs, strategy_engine as engine
from src.history_store import get_history_connection
from src.strategies import STRATEGY_REGISTRY
from tests.test_strategy import _seed_mini_duckdb


@pytest.fixture
def market(tmp_path, monkeypatch):
    monkeypatch.setattr(engine.availability, "_now", lambda: datetime(2026, 10, 16, 17))
    db = tmp_path / "replay.duckdb"
    _seed_mini_duckdb(db)
    return db


def run(db, end="20261015", **settings):
    model = STRATEGY_REGISTRY["relay_main_theme"]
    params = dict(model.default_params(), min_emotion=0, max_emotion=100)
    return engine.run_backtest(model, params, engine.BacktestConfig("20261009", end, **settings), db)


def archive(result):
    curve = result.equity_curve[["trade_date", "equity", "cum_return_pct", "drawdown_pct"]].to_dict("records")
    return dict(strategy_name=result.strategy_name, start_date=result.config.start_date,
                end_date=result.config.end_date, params_json=json.dumps(result.saved_params()),
                equity_curve_json=json.dumps(curve), **result.metrics)


def labels(comparison):
    return {row["label"]: row["dates"] for row in comparison["groups"]}


def _metrics(pnl, equity=(100., 110., 99.)):
    curve = pd.DataFrame({"equity": equity, "drawdown_pct": 0.})
    trades = pd.DataFrame(dict(net_pnl=pnl, return_pct=pnl, holding_days=1))
    sample = {}
    metrics = engine._compute_backtest_metrics(curve, trades, 100., sample=sample)
    return dict(version=2, metrics=metrics, sample=sample, days=list(range(len(curve))))


@pytest.mark.parametrize("pnl, raw, display, win", [
    ([99., -1.], 99., "99.00", "50.0%（1/2）"),
    ([99., 0.], 99., "无亏损样本，无法计算", "50.0%（1/2）"),
    ([-1.], 0., "0.00", "0.0%（0/1）"),
    ([0.], 0., "无亏损样本，无法计算", "0.0%（0/1）"),
    ([], 0., "暂无平仓样本", "暂无平仓样本"),
])
def test_distinguish_placeholders_from_observed_ratios(pnl, raw, display, win):
    trace = _metrics(pnl)
    shown = runs.metric_display(trace)
    assert trace["metrics"]["profit_factor"] == raw
    assert shown["profit_factor"] == display and shown["win_rate"] == win
    assert shown["sharpe_ratio"] == "0.00"
    assert shown["days"] == 3
    if not pnl:
        assert shown["avg_return_pct"] == shown["avg_holding_days"] == "暂无平仓样本"


def test_sharpe_requires_observed_variation():
    for equity, cause in [([100, 110], "收益样本不足"), ([100, 100, 100], "收益波动不足")]:
        trace = _metrics([], equity)
        assert trace["metrics"]["sharpe_ratio"] == 0
        assert cause in runs.metric_display(trace)["sharpe_ratio"]


def test_archive_metric_sample_is_checked_without_inferring_old_counts(market):
    result = run(market)
    row = archive(result)
    data = runs.read_archive(row)
    trace = data["replay"]
    assert trace["version"] == 3 and trace["sample"]["wins"] > 0
    assert runs.metric_display(trace)["profit_factor"] == "无亏损样本，无法计算"
    other = json.loads(row["params_json"])
    changed = other.pop("replay")
    changed["sample"]["losses"] = 1
    assert runs.read_archive(dict(row, params_json=json.dumps(dict(other, replay=changed)))) is None
    changed.pop("id")
    changed["sample"]["wins"] = changed["metrics"]["trade_count"] + 1

    def stamped():
        saved = dict(changed, id=runs._digest([other, changed]))
        return dict(row, params_json=json.dumps(dict(other, replay=saved)))

    assert runs.read_archive(stamped()) is None
    changed.pop("sample")
    changed.pop("events")
    changed["version"] = 1
    old = runs.read_archive(stamped())
    assert old and runs.replay_settings(old, "20261009", "20261015")
    assert "待核" in runs.metric_display(old["replay"])["profit_factor"]
    diff = runs.compare(old, data)
    assert diff["same"] and not diff["groups"] and "旧档" in diff["summary"]
    assert "旧档" in diff["review"]["status"] and diff["review"]["decision"] is None

    # Identical raw numbers can have different statistical meaning.
    left = dict(data, replay={**trace, **_metrics([99., -1.]), "days": trace["days"]})
    right = dict(data, replay={**trace, **_metrics([99., 0.]), "days": trace["days"]})
    diff = runs.compare(left, right)
    assert not diff["same"]
    assert any(c["label"] == "盈利因子" and c["before"] == "99.00"
               and "无亏损" in c["after"] for c in diff["changes"])


@pytest.mark.parametrize("entry,exit_mode,buy,sell", [
    ("next_open", "open", 12.4, 13.5),
    ("next_open", "close", 12.4, 14.64),
    ("signal_close", "open", 12.1, 12.4),
    ("signal_close", "close", 12.1, 13.31),
])
def test_trade_reference_and_slippage_follow_execution_clock(market, entry, exit_mode, buy, sell):
    result = run(market, entry_mode=entry, exit_mode=exit_mode, keep_holding_if_zt=False)
    trade = result.trades[result.trades.code == "000001"].iloc[0]
    assert trade.entry_reference == buy and trade.exit_reference == sell
    assert trade.entry_slippage == round(buy * .001 * int(trade.shares), 2)
    assert trade.exit_slippage == round(sell * .001 * int(trade.shares), 2)
    assert (trade.entry_price, trade.exit_price) == (round(buy * 1.001, 3), round(sell * .999, 3))


def test_replay_uses_runtime_config_and_distinguishes_engine_upgrade(market, monkeypatch):
    model = STRATEGY_REGISTRY["relay_main_theme"]
    params = dict(model.default_params(), min_emotion=0, max_emotion=100)
    cfg = engine.BacktestConfig("20261009", "20261015")
    first = engine.run_backtest(model, params, cfg, market)
    cfg.hold_days = 7
    params["min_emotion"] = 70
    monkeypatch.setattr(engine, "ENGINE_VERSION", "upgraded")
    data = runs.read_archive(archive(first))
    assert data["hold_days"] == 1 and data["min_emotion"] == 0
    second = engine.run_backtest(*runs.replay_settings(data, "20261009", "20261015"), market)
    comparison = runs.compare(data, second.saved_params())
    assert not comparison["same"] and not comparison["groups"]
    assert comparison["changes"] == [dict(label="引擎", before="eod-v3", after="upgraded")]
    assert runs.replay_settings(data, "20261012", "20261015") is None


@pytest.mark.parametrize("entry,exit_mode", [("next_open", "open"), ("signal_close", "close")])
def test_all_strategies_same_inputs_and_prefix_stable(market, entry, exit_mode):
    cfg = engine.BacktestConfig("20261009", "20261014", entry_mode=entry, exit_mode=exit_mode)
    for model in STRATEGY_REGISTRY.values():
        params = model.default_params()
        left = engine.run_backtest(model, params, cfg, market)
        record = runs.read_archive(archive(left))
        assert record
        again = engine.run_backtest(model, dict(reversed(list(params.items()))), cfg, market)
        assert runs.compare(record, again.saved_params())["same"]
        assert left.replay["id"] == again.replay["id"]
        longer = engine.run_backtest(model, params, replace(cfg, end_date="20261015"), market)
        diff = runs.compare(record, longer.saved_params())
        assert labels(diff)["仅对照有模拟记录"] == ["20261015"]
        assert diff["first_date"] == "20261015"


def test_open_position_is_compared_even_with_no_closed_trades(market):
    left = run(market, "20261013")
    with get_history_connection(market) as conn:
        conn.execute("UPDATE daily_bars SET open=12.5 WHERE trade_date='20261013' AND code='000001'")
    right = run(market, "20261013")
    assert left.trades.empty and right.trades.empty
    assert left.replay["buys"] == left.replay["open_positions"] == 1
    assert "期末持仓 1" in runs.execution_note(left.replay, left.config)
    diff = runs.compare(left.saved_params(), right.saved_params())
    assert diff["first_date"] == "20261013"
    assert diff["review"]["input_date"] == "20261013" and diff["review"]["decision"] is None
    assert "未发现操作" in diff["review"]["status"] and "含估值" in "".join(diff["review"]["limits"])
    assert set(labels(diff)) == {"行情、判板及前置窗口", "模拟买卖与跳过", "资金与持仓估值"}
    assert any(r["label"] == "期末权益" for r in diff["changes"])
    with get_history_connection(market) as conn:
        conn.execute("UPDATE daily_bars SET close=12.7 WHERE trade_date='20261013' AND code='000001'")
    marked = run(market, "20261013")
    diff = runs.compare(right.saved_params(), marked.saved_params())
    assert "资金与持仓估值" in labels(diff) and "模拟买卖与跳过" not in labels(diff)


def test_warmup_change_and_revision_of_evidence_only(market):
    model = STRATEGY_REGISTRY["first_yin_pullback"]
    def replay():
        return engine.run_backtest(model, model.default_params(), engine.BacktestConfig("20261013", "20261015"), market)
    before = replay()
    with get_history_connection(market) as conn:
        conn.execute("UPDATE daily_bars SET amount=amount+100 WHERE trade_date='20261009'")
    corrected = replay()
    diff = runs.compare(before.saved_params(), corrected.saved_params())
    assert diff["first_date"] == "20261013" and "行情、判板及前置窗口" in labels(diff)
    with get_history_connection(market) as conn:
        conn.execute("UPDATE observation_batches SET observed_at=TIMESTAMP '2026-10-09 09:00:00'")
    later = replay()
    diff = runs.compare(corrected.saved_params(), later.saved_params())
    assert set(labels(diff)) == {"选股依据等级或待核项"} and not diff["changes"]
    assert diff["review"]["input_date"] is diff["review"]["decision"] is None
    pd.testing.assert_frame_equal(later.equity_curve, corrected.equity_curve)


def test_unmatched_dragon_observation_is_not_a_change_in_market_emotion(market):
    left = run(market)
    with get_history_connection(market) as conn:
        conn.execute("""INSERT INTO dragon_candidates(wave_id, trade_date, code, concept_code, concept_name)
                        VALUES ('unmatched', '20261012', '000001', 'A', 'synthetic')""")
    right = run(market)
    assert left.metrics == right.metrics
    assert labels(runs.compare(left.saved_params(), right.saved_params())) == {"证券、行业与题材": ["20261012"]}


def test_legacy_or_damaged_receipts_are_not_equivalent(market):
    row = archive(run(market))
    assert runs.read_archive(row)
    assert runs.read_archive(dict(row, equity_curve_json="[]")) is None
    for text in ("{", "{}", "null", "[]", None):
        assert runs.read_archive(dict(row, params_json=text)) is None
    for key, value in (("strategy_name", "other"), ("end_date", "20261014"), ("trade_count", 88)):
        assert runs.read_archive(dict(row, **{key: value})) is None
    for key, value in (("days", {}), ("version", 5), ("metrics", {})):
        data = json.loads(row["params_json"])
        data["replay"][key] = value
        assert runs.read_archive(dict(row, params_json=json.dumps(data))) is None


def test_same_profit_does_not_hide_a_change_in_unfilled_candidate_order(market, monkeypatch):
    model = STRATEGY_REGISTRY["relay_main_theme"]
    original = model.select_candidates
    def swap(td, *args):
        rows = original(td, *args)
        return rows.iloc[::-1] if td == "20261012" else rows
    before = run(market, "20261012")
    monkeypatch.setattr(model, "select_candidates", swap)
    after = run(market, "20261012")
    assert before.metrics == after.metrics
    diff = runs.compare(before.saved_params(), after.saved_params())
    assert labels(diff) == {"候选及排序": ["20261012"]}
    assert diff["review"]["candidate_date"] == "20261012" and diff["review"]["decision"] is None
