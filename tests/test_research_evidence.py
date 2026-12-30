"""Synthetic receipt, reconstruction and missing-input cases, using only temporary stores."""
from datetime import datetime
import json

import pandas as pd
import pytest

from src.history_store import get_history_connection, upsert_daily_bars, upsert_stock_meta
from src.history_sync import annotate_bars_limit_and_lianban, rebuild_historical_emotion
from src.research_evidence import saved_summary
from src.storage import availability
from src.strategies import STRATEGY_REGISTRY
from src.strategy_engine import BacktestConfig, run_backtest, run_eod_probe
from tests.test_research_baseline import DAYS as WAVE_DAYS, seed_wave

DAYS = pd.bdate_range("2024-01-08", periods=8).strftime("%Y%m%d").tolist()
RELAY = STRATEGY_REGISTRY["relay_main_theme"]


def observe(monkeypatch, day):
    at = datetime.strptime(day + "1700", "%Y%m%d%H%M")
    monkeypatch.setattr(availability, "_now", lambda: at)


def seed(db, monkeypatch, *, omit=None):
    codes = ["000001", "000002"]
    meta = pd.DataFrame(dict(code=codes, bs_code=["sz." + c for c in codes], name=codes,
                             industry=["甲", "乙"], board="MAIN", limit_pct=10.0))
    prices = pd.DataFrame(dict(code=codes, close=10.0, preclose=10.0, low=9.9, open=10.0, high=10.0,
                               pct_chg=0.0, amount=3e8, volume=3e7, turnover=8.0, tradestatus=1, is_st=0))
    for day in DAYS:
        observe(monkeypatch, day)
        upsert_stock_meta(meta, db, roster_date=None if day == omit else day)
        upsert_daily_bars(annotate_bars_limit_and_lianban(prices.assign(trade_date=day)), db)
    rebuild_historical_emotion(db)


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = tmp_path / "graded.duckdb"
    seed(path, monkeypatch)
    return path


def probe(db, day, model=RELAY, **kwargs):
    return run_eod_probe(model, dict(model.default_params(), **kwargs), day, history_db_path=db)[1]


def backtest(db, first, last, model=RELAY, **kwargs):
    return run_backtest(model, dict(model.default_params(), **kwargs), BacktestConfig(first, last), db)


def test_supported_empty_and_prefix_stability_for_registered_strategies(db, monkeypatch):
    first_day = probe(db, DAYS[0])
    assert first_day["sample_ready"] and first_day["evidence"]["grade"] == "reconstructed"
    for name in ("relay_main_theme", "first_yin_pullback", "freeze_reversal"):
        model = STRATEGY_REGISTRY[name]
        before = backtest(db, DAYS[0], DAYS[5], model)
        later = backtest(db, DAYS[0], DAYS[-1], model)
        assert later.evidence["days"][:6] == before.evidence["days"]
        single = probe(db, DAYS[5], model)
        assert single["sample_ready"] and single["evidence"]["grade"] == "supported"
        assert before.evidence["days"][-1] == single["evidence"]["days"][0]
        assert before.evidence["grade"] == "reconstructed"
        assert sum(before.evidence["counts"].values()) == 6
    prior = probe(db, DAYS[5])["evidence"]
    observe(monkeypatch, "20240122")
    with get_history_connection(db, read_only=True) as conn:
        prices = conn.execute("SELECT * FROM daily_bars WHERE trade_date=?", [DAYS[-1]]).df()
    upsert_daily_bars(prices.assign(turnover=13), db)
    assert probe(db, DAYS[5])["evidence"] == prior
    late = probe(db, DAYS[-1])
    assert not late["sample_ready"] and late["evidence"]["grade"] == "insufficient"


def test_missing_roster_and_uncertain_prior_window(tmp_path, monkeypatch):
    db = tmp_path / "partial.duckdb"
    seed(db, monkeypatch, omit=DAYS[3])
    missing = probe(db, DAYS[3])
    assert missing["sample_ready"] and missing["roster_size"] == missing["missing_bars"] == 0
    assert missing["evidence"]["grade"] == "reconstructed" and "来源名单" in missing["research_basis"]
    assert probe(db, DAYS[4])["evidence"]["grade"] == "reconstructed"
    assert probe(db, DAYS[5])["evidence"]["grade"] == "supported"
    freeze = STRATEGY_REGISTRY["freeze_reversal"]
    result = probe(db, DAYS[5], freeze, require_rebound=True)
    assert result["evidence"]["grade"] == "reconstructed"
    assert "前五条" in result["research_basis"] and "前一日情绪依据" in result["research_basis"]


@pytest.mark.parametrize("sql,reason", [
    ("UPDATE hist_industry_daily SET rank_by_zt=3-rank_by_zt", "行业排名"),
    ("UPDATE hist_market_daily SET emotion_score=99", "情绪复算"),
    ("UPDATE daily_bars SET lianban_count=1", "判板"),
    ("DELETE FROM hist_market_daily", "有效的当日情绪"),
    ("DELETE FROM daily_bars", "缺少当日日线"),
])
def test_mixed_interval_uses_weakest_date_even_when_counts_match(db, sql, reason):
    with get_history_connection(db) as conn:
        conn.execute(sql + " WHERE trade_date=?", [DAYS[3]])
    single = probe(db, DAYS[3])
    assert not single["sample_ready"] and reason in single["research_basis"]
    result = backtest(db, DAYS[0], DAYS[-1])
    assert result.evidence["grade"] == "insufficient"
    assert result.evidence["days"][3] == single["evidence"]["days"][0]
    assert all(result.evidence["counts"].values())
    assert len(result.evidence["days"]) == 8
    assert saved_summary(json.dumps(result.saved_params())) == "证据不足"
    damaged = json.loads(json.dumps(result.saved_params()))
    damaged["evidence"]["counts"]["insufficient"] = True
    assert saved_summary(json.dumps(damaged)) == "未分级"


def test_grade_cannot_change_selection_or_simulated_capital(tmp_path, monkeypatch):
    db = tmp_path / "untracked.duckdb"
    from tests.test_strategy import _seed_mini_duckdb
    _seed_mini_duckdb(db)
    params = dict(min_emotion=0, max_emotion=100, min_lianban=2)
    before = backtest(db, "20261009", "20261015", **params)
    assert not before.trades.empty and before.evidence["grade"] == "reconstructed"
    with get_history_connection(db) as conn:
        # No change to any actual market input. Only its prior time evidence changes.
        conn.execute("UPDATE observation_batches SET observed_at=TIMESTAMP '2026-10-09 09:00:00'")
    after = backtest(db, "20261009", "20261015", **params)
    assert after.evidence["grade"] == "insufficient"
    pd.testing.assert_frame_equal(before.trades, after.trades)
    pd.testing.assert_frame_equal(before.equity_curve, after.equity_curve)
    assert before.metrics == after.metrics


def test_dragon_cache_and_archive_do_not_claim_unrecorded_evidence(tmp_path):
    db = tmp_path / "wave.duckdb"
    seed_wave(db, "000002", [(11, 10, 11), (12.1, 10, 11)])
    dragon = STRATEGY_REGISTRY["dragon_initiative"]
    approx = probe(db, WAVE_DAYS[1], dragon, require_sustained_3d=False)
    assert approx["evidence"]["grade"] == "reconstructed" and "分钟" in approx["research_basis"]
    missing = probe(db, WAVE_DAYS[1], dragon, require_sustained_3d=False, require_vwap_hold=True)
    assert not missing["sample_ready"] and missing["evidence"]["grade"] == "insufficient"
    assert "均价线" in missing["research_basis"]
    for value in (None, "{", "{}", "[]", '{"evidence":{"version":2,"grade":"supported"}}'):
        assert saved_summary(value) == "未分级"


def test_first_observation_confirms_identical_legacy_directory_once(tmp_path, monkeypatch):
    from src.history_store import init_history_db, load_research_evidence
    db = tmp_path / "baseline.duckdb"
    init_history_db(db)
    with get_history_connection(db) as conn:
        conn.execute("""INSERT INTO stock_meta VALUES ('000001','sz.000001','甲','乙','MAIN',10,'old')""")
    observe(monkeypatch, DAYS[0])
    meta = pd.DataFrame([dict(code="000001", bs_code="sz.000001", name="甲", industry="乙",
                              board="MAIN", limit_pct=10.)])
    for _ in range(2):
        upsert_stock_meta(meta, db, roster_date=DAYS[0])
    at = datetime(2024, 1, 8, 18, tzinfo=availability._SHANGHAI)
    result = load_research_evidence(DAYS[0], at, db)
    assert result["revision"] == 2 and result["stocks"][0]["source"] == "directory"
    assert load_research_evidence(DAYS[0], at, db, through_revision=1)["stocks"][0]["source"] == "local_baseline"


def test_absent_whole_roster_day_is_reported_without_an_extra_auction(db):
    with get_history_connection(db) as conn:
        for table in ("daily_bars", "hist_market_daily", "hist_industry_daily"):
            conn.execute(f"DELETE FROM {table} WHERE trade_date=?", [DAYS[-1]])
    result = backtest(db, DAYS[0], DAYS[-1])
    assert result.equity_curve.trade_date.tolist() == DAYS[:-1]
    assert result.evidence["days"][-1]["date"] == DAYS[-1]
    assert result.evidence["days"][-1]["grade"] == "insufficient"
    assert not probe(db, DAYS[-1])["sample_ready"]


def test_rebound_checks_only_its_required_prior_emotion(db):
    with get_history_connection(db) as conn:
        conn.execute("UPDATE hist_market_daily SET emotion_score=99 WHERE trade_date=?", [DAYS[-2]])
    freeze = STRATEGY_REGISTRY["freeze_reversal"]
    assert probe(db, DAYS[-1], freeze)["evidence"]["grade"] == "supported"
    required = probe(db, DAYS[-1], freeze, require_rebound=True)
    assert not required["sample_ready"] and "前一日情绪复算不符" in required["research_basis"]


@pytest.mark.parametrize("status", [0, 1])
def test_first_yin_checks_the_previous_stored_label_even_on_suspension(db, status):
    model = STRATEGY_REGISTRY["first_yin_pullback"]
    with get_history_connection(db) as conn:
        conn.execute("UPDATE daily_bars SET tradestatus=?, lianban_count=2 WHERE code='000001' AND trade_date=?",
                     [status, DAYS[-2]])
    _, result, candidates = run_eod_probe(model, dict(model.default_params(), min_emotion=0), DAYS[-1], history_db_path=db)
    assert candidates.code.tolist() == ["000001"]  # still replay the model's input
    assert not result["sample_ready"] and "连板" in result["research_basis"]
    if not status:
        assert probe(db, DAYS[-1])["evidence"]["grade"] == "supported"
        with get_history_connection(db) as conn:
            conn.execute("UPDATE daily_bars SET lianban_count=0 WHERE tradestatus=0")
        assert probe(db, DAYS[-1], model)["evidence"]["grade"] == "supported"


@pytest.mark.parametrize("stale_anchor", [False, True])
def test_suspension_anchors_streak_independently_of_a_later_resumption(db, stale_anchor):
    with get_history_connection(db) as conn:
        conn.execute("UPDATE daily_bars SET tradestatus=0 WHERE code='000001' AND trade_date=?", [DAYS[0]])
        for n, day in enumerate(DAYS[1:-1], 1):
            conn.execute("""UPDATE daily_bars SET close=11, high=11, pct_chg=10, is_zt=1, lianban_count=?
                            WHERE code='000001' AND trade_date=?""", [n, day])
            conn.execute("UPDATE daily_bars SET tradestatus=0 WHERE code='000002' AND trade_date=?", [day])
        if stale_anchor:
            conn.execute("UPDATE daily_bars SET is_zt=0 WHERE code='000001' AND trade_date=?", [DAYS[1]])
    rebuild_historical_emotion(db)
    single = probe(db, DAYS[-2])["evidence"]["days"][0]
    short = backtest(db, DAYS[-2], DAYS[-1]).evidence["days"][0]
    full = backtest(db, DAYS[0], DAYS[-2]).evidence["days"]
    if stale_anchor:
        assert full[1]["grade"] == "insufficient"
    assert single == short == full[-1]
    assert single["grade"] == "supported"


def test_rebound_cannot_skip_a_known_roster_only_session(db):
    with get_history_connection(db) as conn:
        for table in ("daily_bars", "hist_market_daily", "hist_industry_daily"):
            conn.execute(f"DELETE FROM {table} WHERE trade_date=?", [DAYS[-2]])
    freeze = STRATEGY_REGISTRY["freeze_reversal"]
    assert probe(db, DAYS[-1], freeze)["sample_ready"]
    required = probe(db, DAYS[-1], freeze, require_rebound=True)
    assert not required["sample_ready"] and "前一日情绪" in required["research_basis"]
    replay = backtest(db, DAYS[0], DAYS[-1], freeze, require_rebound=True)
    assert DAYS[-2] not in replay.equity_curve.trade_date.tolist()
    assert replay.evidence["days"][-1] == required["evidence"]["days"][0]
