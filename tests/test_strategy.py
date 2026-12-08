"""Unit and integration tests for Phase 2C strategy engine, EOD probe, and webhook payloads."""

import pandas as pd

from src import db
from src.history_store import upsert_daily_bars, upsert_stock_meta
from src.history_sync import annotate_bars_limit_and_lianban, rebuild_historical_emotion
from src.notifier import build_webhook_payload, format_probe_markdown
from src.strategies import STRATEGY_REGISTRY, RelayMainThemeStrategy
from src.strategy_engine import BacktestConfig, run_backtest, run_eod_probe


def _seed_mini_duckdb(duck_path):
    meta = pd.DataFrame(
        [
            {"code": "000001", "bs_code": "sz.000001", "name": "接力龙一", "industry": "半导体", "board": "MAIN", "limit_pct": 10.0},
            {"code": "000002", "bs_code": "sz.000002", "name": "一字龙二", "industry": "半导体", "board": "MAIN", "limit_pct": 10.0},
        ]
    )
    upsert_stock_meta(meta, db_path=duck_path)

    bars = pd.DataFrame(
        [
            # Day 1: both 1st ZT
            {"trade_date": "20261009", "code": "000001", "open": 10.1, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 2e7, "amount": 3e8, "turnover": 8.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20261009", "code": "000002", "open": 10.1, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 2e7, "amount": 3e8, "turnover": 8.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            # Day 2: both 2nd ZT (triggers relay signal at Day 2 close)
            {"trade_date": "20261012", "code": "000001", "open": 11.2, "high": 12.1, "low": 11.1, "close": 12.1, "preclose": 11.0, "volume": 2e7, "amount": 4e8, "turnover": 10.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20261012", "code": "000002", "open": 11.2, "high": 12.1, "low": 11.1, "close": 12.1, "preclose": 11.0, "volume": 2e7, "amount": 4e8, "turnover": 10.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            # Day 3: 000001 opens +2.5% (buyable -> closes ZT again -> keep_holding_if_zt holds!), 000002 opens at limit-up 13.31 (unbuyable -> skipped!)
            {"trade_date": "20261013", "code": "000001", "open": 12.4, "high": 13.31, "low": 12.3, "close": 13.31, "preclose": 12.1, "volume": 3e7, "amount": 5e8, "turnover": 12.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20261013", "code": "000002", "open": 13.31, "high": 13.31, "low": 13.31, "close": 13.31, "preclose": 12.1, "volume": 1e6, "amount": 5e7, "turnover": 0.5, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            # Day 4: 000001 closes ZT again (13.31 -> 14.64), keep_holding_if_zt keeps holding
            {"trade_date": "20261014", "code": "000001", "open": 13.5, "high": 14.64, "low": 13.4, "close": 14.64, "preclose": 13.31, "volume": 3e7, "amount": 5e8, "turnover": 12.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20261014", "code": "000002", "open": 13.5, "high": 14.0, "low": 13.0, "close": 13.2, "preclose": 13.31, "volume": 2e7, "amount": 3e8, "turnover": 10.0, "pct_chg": -0.83, "is_st": 0, "tradestatus": 1},
            # Day 5: 000001 breaks board (closes 15.0) -> exits at close!
            {"trade_date": "20261015", "code": "000001", "open": 15.1, "high": 15.5, "low": 14.8, "close": 15.0, "preclose": 14.64, "volume": 3e7, "amount": 5e8, "turnover": 15.0, "pct_chg": 2.46, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20261015", "code": "000002", "open": 13.2, "high": 13.3, "low": 12.8, "close": 12.9, "preclose": 13.2, "volume": 2e7, "amount": 2e8, "turnover": 8.0, "pct_chg": -2.27, "is_st": 0, "tradestatus": 1},
        ]
    )
    upsert_daily_bars(annotate_bars_limit_and_lianban(bars), db_path=duck_path)
    rebuild_historical_emotion(db_path=duck_path)


def test_backtest_next_open_zt_hold_and_skip_one_word(tmp_path):
    duck_file = tmp_path / "mini.duckdb"
    sqlite_file = tmp_path / "market.db"
    _seed_mini_duckdb(duck_file)

    strat = RelayMainThemeStrategy()
    params = strat.default_params()
    params["min_emotion"] = 0
    params["max_emotion"] = 100
    params["min_lianban"] = 2

    cfg = BacktestConfig(
        start_date="20261009",
        end_date="20261015",
        initial_capital=100_000.0,
        max_positions=2,
        entry_mode="next_open",
        exit_mode="close",
        hold_days=1,
        keep_holding_if_zt=True,
    )
    res = run_backtest(strat, params, cfg, history_db_path=duck_file)
    assert res.metrics["trade_count"] >= 1
    assert res.skipped_signals >= 1  # 000002 opened at one-word limit-up on Day 3
    first_trade = res.trades.iloc[0]
    assert first_trade["code"] == "000001"
    assert first_trade["entry_date"] == "20261013"
    assert first_trade["exit_date"] == "20261015"  # held through Day 4 ZT and exited on Day 5 board break
    assert first_trade["net_pnl"] > 0

    # Persistence check
    db.save_strategy_run(
        run_id="run_test_1",
        strategy_name=strat.name,
        params=params,
        start_date=cfg.start_date,
        end_date=cfg.end_date,
        metrics=res.metrics,
        equity_curve=res.equity_curve,
        db_path=sqlite_file,
    )
    runs_df = db.load_strategy_runs(db_path=sqlite_file)
    assert len(runs_df) == 1
    assert runs_df.iloc[0]["run_id"] == "run_test_1"


def test_eod_probe_and_webhook_payloads(tmp_path):
    duck_file = tmp_path / "mini_probe.duckdb"
    sqlite_file = tmp_path / "market_probe.db"
    _seed_mini_duckdb(duck_file)

    strat = STRATEGY_REGISTRY["relay_main_theme"]
    params = strat.default_params()
    params["min_emotion"] = 0
    params["max_emotion"] = 100
    params["min_lianban"] = 2

    td, mkt, sigs = run_eod_probe(strat, params, trade_date="20261012", history_db_path=duck_file)
    assert td == "20261012"
    assert len(sigs) == 2

    saved_cnt = db.save_strategy_signals(td, strat.name, sigs, db_path=sqlite_file)
    assert saved_cnt == 2
    loaded = db.load_strategy_signals(trade_date=td, db_path=sqlite_file)
    assert len(loaded) == 2

    md = format_probe_markdown(td, strat.title, mkt, sigs)
    assert "000001" in md
    assert build_webhook_payload("https://open.feishu.cn/open-apis/bot/v2/hook/abc", "T", md)["msg_type"] == "interactive"
    assert build_webhook_payload("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x", "T", md)["msgtype"] == "markdown"
    assert build_webhook_payload("https://oapi.dingtalk.com/robot/send?access_token=x", "T", md)["msgtype"] == "markdown"
