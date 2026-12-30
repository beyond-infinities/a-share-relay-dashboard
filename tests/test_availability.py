"""Synthetic local observations. No live stores, clock, network or external accounts."""

from datetime import datetime, timezone

import duckdb
import pandas as pd
import pytest

from src import history_sync
from src.concept_sync import rebuild_concept_daily
from src.history_store import (
    delete_custom_theme, get_history_connection, init_history_db, load_research_evidence,
    upsert_concept_members, upsert_daily_bars, upsert_f10_stock_concepts, upsert_stock_meta,
)
from src.migrations import DUCKDB_MIGRATIONS, run_duckdb_migrations
from src.storage import availability
from src.strategies import STRATEGY_REGISTRY
from src.strategy_engine import load_backtest_panel, load_strategy_tags, run_eod_probe
from src.theme_engine import build_theme_waves_and_dragons
from tests.test_research_baseline import DAYS, seed_wave
from tests.test_sync_integrity import Source


def clock(monkeypatch, day=8, hour=17):
    value = datetime(2024, 1, day, hour)
    monkeypatch.setattr(availability, "_now", lambda: value)
    return value.replace(tzinfo=availability._SHANGHAI)


def stocks(industry="原行业", codes=("000001",)):
    return pd.DataFrame([dict(code=c, bs_code="sz." + c, name="名称", industry=industry,
                              board="MAIN", limit_pct=10.0, updated_at="2000-01-01") for c in codes])


def test_cutoff_tied_revisions_and_legacy_read_only(tmp_path, monkeypatch):
    db = tmp_path / "old.duckdb"
    day = DAYS[0]
    at = clock(monkeypatch)
    assert load_research_evidence(day, at, db)["revision"] == 0
    assert not db.exists()
    with duckdb.connect(str(db)) as conn:
        run_duckdb_migrations(conn, migrations=DUCKDB_MIGRATIONS[:4])
    assert load_research_evidence(day, at, db)["revision"] == 0
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone() == (4,)
    init_history_db(db)
    with get_history_connection(db) as conn:
        conn.execute("INSERT INTO stock_meta(code,bs_code,name,updated_at) VALUES ('000009','sz.000009','旧','t')")
    assert load_research_evidence(day, at, db)["stocks"] == []
    upsert_stock_meta(stocks(), db, roster_date=day)
    snap = load_research_evidence(day, at.astimezone(timezone.utc), db)
    assert snap["roster"]["codes"] == ["000001"]
    assert snap["stocks"][1]["source"] == "local_baseline"
    assert snap["stocks"][0]["observed_at"] == at.isoformat()
    upsert_stock_meta(stocks(), db, roster_date=day)
    assert load_research_evidence(day, at, db) == snap
    upsert_stock_meta(stocks(""), db)
    blank = load_research_evidence(day, at, db)
    assert blank["stocks"][0]["industry"] == ""
    assert blank["roster"] == snap["roster"]
    upsert_stock_meta(stocks(), db)
    assert load_research_evidence(day, at, db)["revision"] == snap["revision"] + 2
    assert load_research_evidence(day, at, db, through_revision=snap["revision"]) == snap
    assert load_research_evidence(day, at.replace(hour=16), db)["stocks"] == []
    with pytest.raises(ValueError):
        load_research_evidence(day, at.replace(tzinfo=None), db)
    with pytest.raises(ValueError):
        load_research_evidence(day, at.replace(day=9), db)
    clock(monkeypatch, hour=16)
    with pytest.raises(ValueError, match="本机时间"):
        upsert_stock_meta(stocks("不应落库"), db)
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT industry FROM stock_meta WHERE code='000001'").fetchone() == ("原行业",)


def test_source_day_cannot_be_forged_by_targeted_refresh_or_backfill(tmp_path, monkeypatch):
    db = tmp_path / "source.duckdb"
    at = clock(monkeypatch)
    client = Source()
    client.days = ["2024-01-08"]
    original = client.query_all_stock

    def roster(day):
        result = original(day)
        result.day = day
        return result

    def sync(**kwargs):
        history_sync.sync_stock_meta(end_date=DAYS[0], db_path=db, bs_client=client, **kwargs)

    sync()
    assert load_research_evidence(DAYS[0], at, db)["roster"] is None
    client.query_all_stock = roster
    sync(codes=["000001"])
    assert load_research_evidence(DAYS[0], at, db)["roster"] is None
    sync()
    snap = load_research_evidence(DAYS[0], at, db)
    assert snap["roster"]["codes"] == ["000001", "000002"]
    later = clock(monkeypatch, 9)
    client.codes.pop()
    sync()
    assert load_research_evidence(DAYS[0], at, db) == snap
    assert load_research_evidence(DAYS[1], later, db)["roster"] is None


def test_custom_and_f10_versions_delete_recreate_and_atomic_failure(tmp_path, monkeypatch):
    db = tmp_path / "tags.duckdb"
    first = clock(monkeypatch)
    code = "000001"
    upsert_concept_members("CUSTOM_X", "主题", [code, "000002"], db_path=db)
    upsert_f10_stock_concepts({code: [("X", "重叠")]}, db)
    snap = load_research_evidence(DAYS[0], first, db)
    upsert_f10_stock_concepts({code: [("X", "重叠")]}, db)
    assert load_research_evidence(DAYS[0], first, db) == snap
    second = clock(monkeypatch, 9)
    upsert_f10_stock_concepts({code: []}, db)
    upsert_concept_members("CUSTOM_X", "主题", [], db_path=db)
    assert load_research_evidence(DAYS[1], second, db)["themes"][0]["members"] == []
    delete_custom_theme("CUSTOM_X", db)
    assert load_research_evidence(DAYS[1], second, db)["themes"] == []
    third = clock(monkeypatch, 10)
    upsert_concept_members("CUSTOM_X", "新主题", [code, "000003"], db_path=db)
    assert load_research_evidence(DAYS[0], first, db) == snap
    trades = pd.DataFrame({"code": [code] * 3, "signal_date": DAYS[:3]})
    assert load_strategy_tags(trades, history_db_path=db) == [["主题", "重叠"], [], ["新主题"]]
    with monkeypatch.context() as patch:
        original = availability.record_themes

        def fail(*args):
            original(*args)
            raise RuntimeError("故障")

        patch.setattr(availability, "record_themes", fail)
        with pytest.raises(RuntimeError, match="故障"):
            delete_custom_theme("CUSTOM_X", db)
    assert load_research_evidence(DAYS[2], third, db)["themes"][0]["concept_name"] == "新主题"
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM stock_concepts").fetchone() == (2,)


def test_repeated_price_after_close_and_failed_checkpoint(tmp_path, monkeypatch):
    db = tmp_path / "provisional.duckdb"
    day = DAYS[0]
    before = clock(monkeypatch, hour=14)
    bars = pd.DataFrame([dict(trade_date=day, code="000001", close=10.0, tradestatus=1)])
    upsert_daily_bars(bars, db)
    at = clock(monkeypatch)
    assert not load_research_evidence(day, at, db)["bars"]
    upsert_daily_bars(bars, db)
    snap = load_research_evidence(day, at, db)
    assert len(snap["bars"]) == 1 and not load_research_evidence(day, before, db)["bars"]
    with pytest.raises(ValueError):
        upsert_daily_bars(bars.assign(close=11), db, checkpoints=[("000001", day, "invalid")])
    assert load_research_evidence(day, at, db) == snap
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT close FROM daily_bars").fetchone() == (10,)


def test_corrected_and_late_values_not_available_at_old_cutoff(tmp_path, monkeypatch):
    db = tmp_path / "bars.duckdb"
    day = DAYS[0]
    at = clock(monkeypatch)
    upsert_stock_meta(stocks(codes=("000001", "000002")), db, roster_date=day)

    def write(code, value):
        upsert_daily_bars(pd.DataFrame([dict(trade_date=day, code=code, close=value, tradestatus=1)]), db)

    write("000001", 10.0)
    snap = load_research_evidence(day, at, db)
    write("000001", 10.0)
    assert load_research_evidence(day, at, db) == snap
    assert [r["code"] for r in snap["bars"]] == ["000001"]
    assert load_research_evidence(day, at.replace(hour=14), db)["bars"] == []
    clock(monkeypatch, 9)
    write("000001", 11.0)
    write("000003", 10.0)
    historical = load_research_evidence(day, at, db)
    assert historical["bars"] == [] and historical["superseded"] == ["000001"]
    history_sync.rebuild_historical_emotion(db)
    _, market = load_backtest_panel(day, day, db)
    assert market.loc[0, ["roster_size", "missing_bars", "outside_roster", "unverified_bars"]].tolist() == [2, 1, 1, 2]
    model = STRATEGY_REGISTRY["relay_main_theme"]
    _, row, _ = run_eod_probe(model, model.default_params(), trade_date=day, history_db_path=db)
    assert not row["sample_ready"] and "缺行 1" in row["research_basis"]


def test_later_dimensions_do_not_change_earlier_panels_or_wave_candidates(tmp_path, monkeypatch):
    db = tmp_path / "prefix.duckdb"
    clock(monkeypatch)
    seed_wave(db, "000002", [(11, 10, 11), (12.1, 10, 11), (12.1, 10, 12.1)], ranked=True)
    history_sync.rebuild_historical_emotion(db)
    build_theme_waves_and_dragons(db_path=db)

    def snapshot():
        panel, days = load_backtest_panel(DAYS[0], DAYS[2], db)
        with get_history_connection(db, read_only=True) as conn:
            tables = [conn.execute(f"SELECT * FROM {t} ORDER BY ALL").df() for t in (
                "hist_industry_daily", "concept_daily", "dragon_candidates")]
        assert all(not df.empty for df in tables)
        return [panel, days, *tables]

    before = snapshot()
    clock(monkeypatch, 11)
    upsert_stock_meta(stocks("未来行业", ("000001", "000004")), db, roster_date=DAYS[3])
    upsert_concept_members("X", "改名", ["000002", "000003", "000004"], db_path=db)
    upsert_concept_members("Y", "新主题", ["000001", "000002", "000003"], db_path=db)
    for span in (2, None):
        history_sync.rebuild_historical_emotion(db, incremental_days=span)
        rebuild_concept_daily(min_members=3, max_members=250, db_path=db, incremental_days=span)
        build_theme_waves_and_dragons(db_path=db, incremental_days=span)
        for original, rebuilt in zip(before, snapshot(), strict=True):
            pd.testing.assert_frame_equal(original, rebuilt)


def _limit(day):
    return pd.DataFrame([dict(trade_date=day, code="000001", open=10, high=11, low=10,
                              close=11, preclose=10, amount=100, volume=10, turnover=1,
                              pct_chg=10, tradestatus=1, is_st=0)])


def test_relabel_does_not_certify_a_provisional_price(tmp_path, monkeypatch):
    db = tmp_path / "labels.duckdb"
    day = DAYS[0]
    clock(monkeypatch, hour=14)
    bars = _limit(day)
    upsert_daily_bars(bars, db)
    at = clock(monkeypatch)
    history_sync.rebuild_historical_emotion(db, reconcile_from=day)
    assert load_research_evidence(day, at, db)["bars"] == []
    _, days = load_backtest_panel(day, day, db)
    assert days.loc[0, "unverified_bars"] == 1
    upsert_daily_bars(history_sync.annotate_bars_limit_and_lianban(bars), db)
    assert len(load_research_evidence(day, at, db)["bars"]) == 1


def test_reannotating_cached_tail_is_not_a_new_price_observation(tmp_path, monkeypatch):
    db = tmp_path / "tail.duckdb"
    init_history_db(db)
    at = clock(monkeypatch, 9)
    with get_history_connection(db) as conn:
        conn.execute("""INSERT INTO daily_bars(trade_date,code,open,high,low,close,preclose,
                     amount,volume,turnover,pct_chg,is_zt,lianban_count)
                     VALUES ('20240109','000001',11,12.1,11,12.1,11,100,10,1,10,1,1)""")
    count = history_sync._flush_baostock_batch(
        [_limit(DAYS[0])], [("000001", DAYS[0], DAYS[0])], [], end_ymd=DAYS[1],
        report=history_sync.HistorySyncReport(), db_path=db,
    )
    assert count == 2
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT lianban_count FROM daily_bars ORDER BY trade_date").fetchall() == [(1,), (2,)]
    assert not load_research_evidence(DAYS[1], at, db)["bars"]


def test_single_kline_checkpoint_failure_rolls_back_the_entire_batch(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from src import kline_engine
    from src.storage import duckdb_bars

    db = tmp_path / "single.duckdb"
    at = clock(monkeypatch)
    client = SimpleNamespace(query_history_k_data_plus=lambda *a, **k: SimpleNamespace(error_code="0"))
    raw = _limit(DAYS[0]).rename(columns={"turnover": "turn", "pct_chg": "pctChg", "is_st": "isST"})
    monkeypatch.setattr(kline_engine, "baostock_session", lambda **kwargs: nullcontext(client))
    monkeypatch.setattr(kline_engine, "fetch_bs_table", lambda _: raw.assign(date="2024-01-08", code="sz.000001"))

    def fail(*args):
        raise RuntimeError("断点中断")

    monkeypatch.setattr(duckdb_bars, "_write_checkpoints", fail)
    with pytest.raises(RuntimeError, match="断点中断"):
        kline_engine.sync_single_stock_recent_bars("000001", db_path=db, full_years_if_empty=30)
    assert load_research_evidence(DAYS[0], at, db)["revision"] == 0
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT * FROM daily_bars").fetchall() == []
        assert conn.execute("SELECT * FROM sync_checkpoint").fetchall() == []


def test_open_uses_prior_limit_and_coverage_includes_missing_emotion_day(tmp_path, monkeypatch):
    from src.strategy_engine import BacktestConfig, run_backtest
    from tests.test_strategy import _seed_mini_duckdb

    db = tmp_path / "auction.duckdb"
    monkeypatch.setattr(availability, "_now", lambda: datetime(2026, 10, 9, 17))
    _seed_mini_duckdb(db)
    model = STRATEGY_REGISTRY["relay_main_theme"]
    params = dict(model.default_params(), min_emotion=0, max_emotion=100, min_lianban=2)
    cfg = BacktestConfig("20261009", "20261015", max_positions=2, exit_mode="open")
    with get_history_connection(db) as conn:
        conn.execute("DELETE FROM hist_market_daily WHERE trade_date='20261013'")
        conn.execute("UPDATE daily_bars SET open=9, preclose=10 WHERE code='000001' AND trade_date='20261014'")
    before = run_backtest(model, params, cfg, db)
    monkeypatch.setattr(availability, "_now", lambda: datetime(2026, 10, 14, 17))
    upsert_stock_meta(stocks("半导体").assign(name="接力龙一", limit_pct=20.0), db)
    after = run_backtest(model, params, cfg, db)
    assert before.trades.exit_date.tolist() == ["20261015"]
    pd.testing.assert_frame_equal(before.trades, after.trades)
    pd.testing.assert_frame_equal(before.equity_curve, after.equity_curve)
    assert "本段 5 日" in after.saved_params()["research_basis"]
    assert "8 股日无法核实" in after.research_basis


def test_conflicting_ledger_name_fails_reads_and_writes(tmp_path, monkeypatch):
    db = tmp_path / "ledger.duckdb"
    at = clock(monkeypatch)
    upsert_stock_meta(stocks(), db)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE schema_migrations SET name='other' WHERE version=5")
    with pytest.raises(ValueError, match="迁移记录"):
        load_research_evidence(DAYS[0], at, db)
    with pytest.raises(ValueError, match="迁移记录"):
        upsert_stock_meta(stocks("拒绝"), db)


@pytest.mark.parametrize("fault", [
    "wrong_code", "no_code", "empty_close", "broken_cursor", "bad_date", "duplicate", "empty_st",
])
def test_single_kline_rejects_bad_evidence(tmp_path, monkeypatch, fault):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from src import kline_engine

    db = tmp_path / "bad_kline.duckdb"
    at = clock(monkeypatch)
    bars = _limit(DAYS[0]).assign(close=10.50, high=10.50, is_st=1, is_zt=1)
    upsert_daily_bars(bars, db, checkpoints=[("000001", DAYS[0], 1)])
    original = load_research_evidence(DAYS[0], at, db)
    clock(monkeypatch, 9)
    response = SimpleNamespace(error_code="0")
    client = SimpleNamespace(query_history_k_data_plus=lambda *a, **k: response)
    raw = bars.rename(columns={"turnover": "turn", "pct_chg": "pctChg", "is_st": "isST"})
    raw = raw.assign(date="2024-01-09", code="sz.000001")
    if fault == "wrong_code":
        raw["code"] = "sz.000002"
    elif fault == "no_code":
        raw = raw.drop(columns=["code"])
    elif fault == "empty_close":
        raw["close"] = ""
    elif fault == "empty_st":
        raw = raw.assign(date="2024-01-08", isST="")
    elif fault == "bad_date":
        raw["date"] = "2024-02-31"
    elif fault == "duplicate":
        raw = pd.concat([raw, raw], ignore_index=True)

    def drain(cursor):
        if fault == "broken_cursor":
            cursor.error_code = "1"
        return raw

    monkeypatch.setattr(kline_engine, "baostock_session", lambda **kwargs: nullcontext(client))
    monkeypatch.setattr(kline_engine, "fetch_bs_table", drain)
    with pytest.raises((ValueError, RuntimeError)):
        kline_engine.sync_single_stock_recent_bars("000001", db_path=db)
    assert load_research_evidence(DAYS[0], at, db) == original
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT trade_date,close,is_st,is_zt FROM daily_bars").fetchall() == [
            (DAYS[0], 10.50, 1, 1)]
        assert conn.execute("SELECT last_synced_date FROM sync_checkpoint").fetchone() == (DAYS[0],)
        assert conn.execute("SELECT max(revision) FROM observation_batches").fetchone() == (original["revision"],)


def test_invalid_previous_emotion_cannot_confirm_rebound(tmp_path):
    from src.strategy_engine import BacktestConfig, run_backtest

    db = tmp_path / "invalid_previous.duckdb"
    seed_wave(db, "000002", [(11, 10, 11), (12.1, 10, 11), (12.1, 10, 12.1)], ranked=True)
    model = STRATEGY_REGISTRY["freeze_reversal"]
    params = dict(model.default_params(), require_rebound=True)
    assert not run_eod_probe(model, params, DAYS[1], history_db_path=db)[2].empty
    with get_history_connection(db) as conn:
        conn.execute("UPDATE hist_market_daily SET emotion_score=-1 WHERE trade_date=?", [DAYS[0]])
    _, market, signals = run_eod_probe(model, params, DAYS[1], history_db_path=db)
    assert not market["sample_ready"] and signals.empty
    result = run_backtest(model, params, BacktestConfig(DAYS[0], DAYS[2]), db)
    assert not result.equity_curve.open_positions.any()


def test_st_evidence_cannot_be_bypassed_by_cache(tmp_path):
    from src import anomaly_monitor, experience_anomaly
    from tests.test_research_baseline import seed_anomaly

    db = tmp_path / "st.duckdb"
    market = tmp_path / "missing.db"
    day = seed_anomaly(db, False)
    with get_history_connection(db) as conn:
        conn.execute("""INSERT INTO stock_meta(code,bs_code,name,updated_at)
                        VALUES ('600003','sh.600003','A','t'),('600004','sh.600004','B','t')""")
        conn.execute("""INSERT INTO recent_qfq_bars SELECT trade_date,m.code,b.close
                        FROM daily_bars b CROSS JOIN stock_meta m WHERE b.code='600003'""")
    legacy = anomaly_monitor.scan_market_severe_anomalies(as_of_date=day, db_path=market, history_db_path=db)
    readonly = experience_anomaly.load_anomaly_readonly(day, market, db)
    assert set(legacy.alerts_df.code) == {"600001", "600002", "600004"}
    assert {row["code"] for row in readonly["rows"]} == {"600001", "600002"}
