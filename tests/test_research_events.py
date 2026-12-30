"""Decision logs use the same tiny panel as the simulator, never real market data."""
from dataclasses import replace
from datetime import datetime

import pandas as pd
import pytest

from src import research_events as events, research_runs as runs, strategy_engine as engine
from src.strategies import STRATEGY_REGISTRY
from tests.test_research_runs import archive
from tests.test_strategy import _seed_mini_duckdb


@pytest.mark.parametrize("entry", ["next_open", "signal_close"])
@pytest.mark.parametrize("exit_mode", ["open", "close"])
def test_recording_cannot_change_execution(tmp_path, monkeypatch, entry, exit_mode):
    monkeypatch.setattr(engine.availability, "_now", lambda: datetime(2026, 10, 16, 17))
    db = tmp_path / "events.duckdb"
    _seed_mini_duckdb(db)
    model = STRATEGY_REGISTRY["relay_main_theme"]
    params = dict(model.default_params(), min_emotion=0, max_emotion=100)
    cfg = engine.BacktestConfig("20261009", "20261015", entry_mode=entry, exit_mode=exit_mode)
    actual = engine.run_backtest(model, params, cfg, db)
    control = engine.run_backtest(model, params, cfg, db, record_events=False)
    assert actual.metrics == control.metrics and actual.evidence == control.evidence
    assert actual.skipped_signals == control.skipped_signals
    pd.testing.assert_frame_equal(actual.trades, control.trades)
    pd.testing.assert_frame_equal(actual.equity_curve, control.equity_curve)
    assert actual.replay["days"] == control.replay["days"]
    assert runs.compare(control.saved_params(), actual.saved_params())["same"]
    assert events.unpack(runs.read_archive(archive(control))["replay"]) is None
    rows = events.unpack(runs.read_archive(archive(actual))["replay"])
    assert rows and any(row[4] == "buy" for row in rows)
    assert sum(row[4] == "skip" for row in rows) == actual.skipped_signals
    assert all(row[1] == ("open" if entry == "next_open" else "retro") for row in rows if row[4] == "buy")
    assert all(row[1] == exit_mode for row in rows if row[4] == "sell")
    for end in ("20261012", "20261013", "20261014"):
        short = engine.run_backtest(model, params, replace(cfg, end_date=end), db)
        assert [r for r in events.unpack(short.replay) if r[1] != "end"] == [
            r for r in rows if r[0] <= end and r[1] != "end"]


def _simulate(monkeypatch, *, entry="next_open", initial=100_000, gap=0, price=10.,
              mode="open", limit=7.5, codes="ABC", mark=10., missing=False, record=True, slip=0, hold=3):
    days = ["20240110", "20240111", "20240112"]

    class Signals:
        name = title = "tiny"

        def select_candidates(self, day, *args):
            if day == days[0]:
                return pd.DataFrame([dict(code=c, reason=pd.NA if missing and c == "B" else "同分", score=10)
                                     for c in codes])
            return pd.DataFrame()

    bars = pd.DataFrame([dict(code=c, trade_date=d, tradestatus=1, open=price, open_gap_pct=gap,
                              close=mark, preclose=10., high=11., low=9., is_zt=0, is_dt=0)
                         for d in days for c in codes])
    monkeypatch.setattr(engine, "load_backtest_panel",
                        lambda *a, **k: (bars, pd.DataFrame(dict(trade_date=days))))
    return engine.run_backtest(Signals(), {}, engine.BacktestConfig(
        days[0], days[-1], entry_mode=entry, initial_capital=initial, max_positions=1,
        max_open_gap_pct=limit, hold_days=hold, exit_mode=mode, slippage_bps=slip), record_events=record)


def test_missing_reason_beyond_capacity_does_not_change_result(monkeypatch):
    baseline = _simulate(monkeypatch, entry="signal_close", missing=True, record=False)
    result = _simulate(monkeypatch, entry="signal_close", missing=True)
    assert result.replay["days"] == baseline.replay["days"]
    assert result.skipped_signals == baseline.skipped_signals == 0
    pd.testing.assert_frame_equal(result.equity_curve, baseline.equity_curve)
    assert any(row[2] == "B" and row[4] == "unused" for row in events.unpack(result.replay))


@pytest.mark.parametrize("entry", ["next_open", "signal_close"])
def test_missing_reason_on_filled_candidate_is_optional(monkeypatch, entry):
    opts = dict(entry=entry, codes="B", hold=1)
    reference = _simulate(monkeypatch, **opts)
    for record in (True, False):
        result = _simulate(monkeypatch, **opts, missing=True, record=record)
        assert result.trades.reason.tolist() == [""]
        assert result.skipped_signals == reference.skipped_signals
        assert result.metrics == reference.metrics
        pd.testing.assert_frame_equal(result.equity_curve, reference.equity_curve)
        pd.testing.assert_frame_equal(result.trades.drop(columns="reason"), reference.trades.drop(columns="reason"))


def test_fallback_mark_keeps_slippage_precision(monkeypatch):
    result = _simulate(monkeypatch, price=10.04, mark=0, slip=10)
    value = next(row[5] for row in events.unpack(result.replay) if row[4] == "value")
    assert "10.05004" in value
    day = result.equity_curve.iloc[1]
    assert day.equity - day.cash == pytest.approx(10.05004 * 9900, abs=.01)


@pytest.mark.parametrize("entry", ["next_open", "signal_close"])
def test_only_shortlist_and_actual_attempts_count(monkeypatch, entry):
    result = _simulate(monkeypatch, entry=entry)
    rows = events.unpack(result.replay)
    assert [r[2] for r in rows if r[4] == "selected"] == ["A", "B"]
    assert [r[2] for r in rows if r[4] == "buy"] == ["A"]
    assert [r[2] for r in rows if r[4] == "unused"] == ["B"]
    assert not any(r[2] == "C" for r in rows)
    assert result.skipped_signals == 0 and rows[-1][4] == "unclosed"
    for cash, reason in ((999, "可分配资金"), (1001, "计入费用后")):
        missed = _simulate(monkeypatch, entry=entry, initial=cash)
        assert missed.skipped_signals == 2
        assert len([r for r in events.unpack(missed.replay) if r[4] == "skip" and reason in r[5]]) == 2


def test_failed_execution_and_missing_close_are_distinct(monkeypatch):
    failed = _simulate(monkeypatch, entry="signal_close", mark=0.)
    assert failed.skipped_signals == 0
    assert [r[4] for r in events.unpack(failed.replay)].count("unused") == 2
    held = _simulate(monkeypatch, mark=0., gap=7.5)
    assert any(r[4] == "value" and "含滑点买价" in r[5] for r in events.unpack(held.replay))
    over = _simulate(monkeypatch, gap=7.51)
    assert over.skipped_signals == 2
    assert any(r[4] == "skip" and "超过上限" in r[5] for r in events.unpack(over.replay))
    log = held.replay
    assert events.unpack(dict(log, events=dict(log["events"], payload=["bad!"]))) is None
    assert events.unpack(dict(log, skipped=1)) is None
    assert events.unpack(dict(log, events=dict(log["events"], count=0))) is None


def test_zero_events_is_recorded():
    log = events.DecisionLog(True)
    trace = dict(version=3, days={}, events=log.pack(), buys=0, skipped=0, open_positions=0, metrics={"trade_count": 0})
    assert events.unpack(trace) == []
    assert events.unpack({"version": 2}) is None


def test_filter_validation():
    assert events.valid_filter("", "") and events.valid_filter("000003", "20240229")
    assert not events.valid_filter("00003", "") and not events.valid_filter("", "20240230")


def test_multiple_blocks_are_read_in_order_or_rejected_together():
    log = events.DecisionLog(True)
    log.day = "20240110"
    items = [dict(code=f"{i:06d}", reason="理由" * 600, signal_date=log.day) for i in range(600)]
    log.shortlist(items)
    log.finish(items, [])
    trace = dict(version=3, events=log.pack(), days={log.day: []}, buys=0, skipped=0, open_positions=0,
                 metrics={"trade_count": 0})
    rows = events.unpack(trace)
    assert len(rows) == 1200 and "理由已截短" in rows[512][-1] and rows[-1][2] == "000599"
    assert len(events.unpack(trace, offset=0)["rows"]) == events.PAGE_SIZE
    assert events.unpack(trace, offset=events.PAGE_SIZE)["rows"][0]["code"] == "000080"
    assert events.unpack(trace, offset=0, code="000006")["total"] == 2
    assert events.unpack(trace, offset=0, day="20240102")["total"] == 0
    trace["events"]["payload"][-1] = "bad!"
    assert events.unpack(trace, offset=0) is None
    assert events.unpack(trace) is None
