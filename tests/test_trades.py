"""Unit and integration tests for trade execution import, FIFO matching, and emotion attribution."""

import pandas as pd
import pytest

from src import db
from src.trade_analytics import (
    compute_attribution_breakdown,
    match_round_trips,
    refresh_trade_round_trips,
    summarize_round_trips,
)
from src.trade_importer import (
    CSVExcelTradeAdapter,
    build_execution_record,
    generate_sample_csv_bytes,
)


def test_csv_and_ths_tab_xls_import(tmp_path):
    # 1) Sample UTF-8 CSV
    sample_bytes = generate_sample_csv_bytes()
    parsed = CSVExcelTradeAdapter().load_executions(
        file_bytes=sample_bytes,
        filename="sample.csv",
    )
    assert len(parsed.records) == 2
    assert parsed.records[0]["code"] == "000158"
    assert parsed.records[0]["side"] == "BUY"
    assert parsed.records[1]["side"] == "SELL"

    # 2) Tonghuashun-style GBK tab-separated '.xls' text export with cash row + suffix code
    ths_text = (
        "成交日期\t成交时间\t证券代码\t证券名称\t操作\t成交均价\t成交数量\t成交金额\t手续费\t印花税\t过户费\t成交编号\n"
        "2026-11-26\t09:31:00\t000766.SZ\t通化金马\t证券买入\t10.00\t1000\t10000\t5\t0\t0.1\tT1\n"
        "2026-11-26\t15:00:00\t000000\t利息\t利息归本\t0\t0\t12.34\t0\t0\t0\tT2\n"
        "2026-11-27\t10:00:00\t000766.SZ\t通化金马\t证券卖出\t11.00\t-1000\t11000\t5\t5.5\t0.11\tT3\n"
    )
    ths_res = CSVExcelTradeAdapter().load_executions(
        file_bytes=ths_text.encode("gb18030"),
        filename="ths_export.xls",
    )
    assert len(ths_res.records) == 2
    assert ths_res.skipped_rows == 1
    assert ths_res.records[0]["code"] == "000766"
    assert ths_res.records[1]["quantity"] == 1000

    # 3) DB deduplication check
    db_file = tmp_path / "trades.db"
    ins1, dup1 = db.insert_trade_executions(ths_res.records, db_path=db_file)
    ins2, dup2 = db.insert_trade_executions(ths_res.records, db_path=db_file)
    assert (ins1, dup1) == (2, 0)
    assert (ins2, dup2) == (0, 2)


def test_same_day_exits_share_high_but_use_each_round_trips_price(tmp_path):
    from src.storage.duckdb_core import get_history_connection, init_history_db

    market, history = tmp_path / "market.db", tmp_path / "history.duckdb"
    init_history_db(history)
    with get_history_connection(history) as conn:
        # Exclude the exit day and fourth following bar.
        conn.execute("INSERT INTO daily_bars(trade_date,code,high) VALUES "
                     "('20240109','600001',50),('20240110','600001',11),('20240111','600001',12),"
                     "('20240112','600001',11),('20240115','600001',14)")
    rows = [build_execution_record(trade_date="20240109", trade_time=f"09:3{i}:00",
                                   code="600001", name="样本", side=side, quantity=100, price=price)
            for i, (side, price) in enumerate([("BUY", 9), ("SELL", 10), ("BUY", 11), ("SELL", 12)])]
    assert db.insert_trade_executions(rows, db_path=market) == (4, 0)
    assert refresh_trade_round_trips(market, history) == 2
    trips = db.load_round_trips(market).set_index("avg_sell_price")
    assert trips["post_exit_3d_max_pct"].to_dict() == {10: 20, 12: 0}


@pytest.mark.parametrize("legacy", [False, True])
def test_refresh_initializes_empty_ledger_but_stale_command_cannot(tmp_path, legacy):
    import sqlite3
    from src.trade_ledger import LedgerConflict, read_ledger, write_ledger
    market, history = tmp_path / "empty.db", tmp_path / "history.duckdb"
    with pytest.raises(LedgerConflict):
        write_ledger("trade-clear", "old", db_path=market, history_db_path=history, confirm="清空全部交割单")
    assert not market.exists()
    if legacy:
        with sqlite3.connect(market) as conn:
            conn.execute("CREATE TABLE legacy_note(note TEXT)")
            conn.execute("INSERT INTO legacy_note VALUES ('保留')")
    assert refresh_trade_round_trips(market, history) == 0
    if legacy:
        with sqlite3.connect(market) as conn:
            assert conn.execute("SELECT note FROM legacy_note").fetchone()[0] == "保留"
    records, trips, rev = read_ledger(market)
    assert records.empty and trips.empty and rev != "empty" and not history.exists()


@pytest.mark.parametrize("backfill", ["earlier_trip", "earlier_buy"])
def test_ledger_rejects_changed_key_or_membership(tmp_path, backfill):
    from src.trade_ledger import LedgerConflict, read_ledger, write_ledger
    market, history = tmp_path / "market.db", tmp_path / "history.duckdb"
    fields = ["strategy_tag", "mistake_tag", "review_note"]
    tags = ["策略甲", "偏差乙", "只属于原始成交"]

    def execution(day, side, time="10:00:00"):
        return build_execution_record(trade_date=day, trade_time=time, code="600001", name="样本",
                                      side=side, quantity=100, price=10 if side == "BUY" else 11)

    def state():
        members = {}
        match_round_trips(db.load_trade_executions(market), memberships=members)
        trips = db.load_round_trips(market).set_index("trip_key")
        assert set(members) == set(trips.index)
        return members, trips

    original = [execution("20240108", "BUY"), execution("20240109", "SELL")]
    assert db.insert_trade_executions(original, db_path=market) == (2, 0)
    assert refresh_trade_round_trips(market, history) == 1
    before, trips = state()
    key, = before
    db.update_round_trip_tags(int(trips.loc[key, "id"]), *tags, db_path=market)

    # Control: an unchanged ledger must keep all three personal fields.
    assert refresh_trade_round_trips(market, history) == 1
    unchanged, trips = state()
    assert unchanged == before and trips.loc[key, fields].tolist() == tags

    extra = ([execution("20240104", "BUY"), execution("20240105", "SELL")]
             if backfill == "earlier_trip" else [execution("20240108", "BUY", "09:40:00")])
    version = read_ledger(market)[2]
    with pytest.raises(LedgerConflict, match="tag_conflict"):
        write_ledger("trade-import", version, db_path=market, history_db_path=history, records=extra)
    assert read_ledger(market)[2] == version
    assert state()[0] == before

    # Simulate an older tool that already committed its executions separately.
    assert db.insert_trade_executions(extra, db_path=market) == (len(extra), 0)
    stale = read_ledger(market)[2]
    with pytest.raises(LedgerConflict, match="tag_conflict"):
        refresh_trade_round_trips(market, history)
    assert read_ledger(market)[2] == stale
    assert db.load_round_trips(market).set_index("trip_key").loc[key, fields].tolist() == tags


def test_fifo_matching_attribution_and_tag_preservation(tmp_path):
    db_file = tmp_path / "market_trades.db"

    # Seed market context for 20261126 (buy day) and 20261127 (sell day)
    zt_df = pd.DataFrame(
        [
            {
                "code": "000158",
                "name": "常山北明",
                "pct_chg": 10.0,
                "close_price": 15.2,
                "amount": 5e8,
                "float_mv": 50e8,
                "total_mv": 60e8,
                "turnover_rate": 8.0,
                "seal_amount": 1e8,
                "first_seal_time": "09:35:00",
                "last_seal_time": "09:35:00",
                "bomb_count": 0,
                "limit_stat": "2/2",
                "lianban_count": 2,
                "industry": "IT服务Ⅱ",
            }
        ]
    )
    empty_df = pd.DataFrame()
    db.save_day_snapshot(
        trade_date="20261126",
        summary={
            "zt_count": 60,
            "lianban_count": 15,
            "dt_count": 2,
            "zb_count": 10,
            "zb_rate": 14.3,
            "max_height": 5,
            "emotion_score": 70.9,
            "emotion_phase": "主升发酵期",
        },
        zt_df=zt_df,
        prev_zt_df=empty_df,
        zb_df=empty_df,
        dt_df=empty_df,
        promotions_df=empty_df,
        db_path=db_file,
    )
    db.save_day_snapshot(
        trade_date="20261127",
        summary={
            "zt_count": 85,
            "lianban_count": 22,
            "dt_count": 1,
            "zb_count": 8,
            "zb_rate": 8.6,
            "max_height": 6,
            "emotion_score": 88.1,
            "emotion_phase": "高潮过热期",
        },
        zt_df=empty_df,
        prev_zt_df=empty_df,
        zb_df=empty_df,
        dt_df=empty_df,
        promotions_df=empty_df,
        db_path=db_file,
    )

    records = [
        # Closed round trip with 2 buys + 1 sell on 000158
        build_execution_record(
            trade_date="20261126",
            trade_time="09:35:10",
            code="000158",
            name="常山北明",
            side="BUY",
            price=15.0,
            quantity=1000,
            commission=5.0,
            order_id="O1",
        ),
        build_execution_record(
            trade_date="20261126",
            trade_time="10:10:00",
            code="000158",
            name="常山北明",
            side="BUY",
            price=15.4,
            quantity=1000,
            commission=5.0,
            order_id="O2",
        ),
        build_execution_record(
            trade_date="20261127",
            trade_time="10:00:00",
            code="000158",
            name="常山北明",
            side="SELL",
            price=16.5,
            quantity=2000,
            commission=10.0,
            stamp_duty=16.5,
            order_id="O3",
        ),
        # Open position on 000766
        build_execution_record(
            trade_date="20261127",
            trade_time="14:00:00",
            code="000766",
            name="通化金马",
            side="BUY",
            price=12.0,
            quantity=500,
            commission=5.0,
            order_id="O4",
        ),
    ]
    db.insert_trade_executions(records, db_path=db_file)
    history = tmp_path / "history.duckdb"
    trip_cnt = refresh_trade_round_trips(db_path=db_file, history_db_path=history)
    assert trip_cnt == 2

    trips_df = db.load_round_trips(db_path=db_file)
    closed = trips_df[trips_df["status"] == "CLOSED"].iloc[0]
    assert closed["code"] == "000158"
    assert closed["entry_emotion_phase"] == "主升发酵期"
    assert closed["exit_emotion_phase"] == "高潮过热期"
    assert closed["entry_is_zt"] == 1
    assert closed["entry_lianban"] == 2
    assert closed["entry_tier_label"] == "2板"
    # Buy = 15000 + 15400 = 30400, Sell = 33000, Fees = 5+5+10+16.5 = 36.5 => Net PnL = 2563.5
    assert closed["net_pnl"] == 2563.5
    assert closed["holding_days"] == 1

    # Tag the round trip and verify refresh_trade_round_trips preserves tags!
    db.update_round_trip_tags(int(closed["id"]), "2进3接力", "无明显失误", "主升期排板成功", db_path=db_file)
    refresh_trade_round_trips(db_path=db_file, history_db_path=history)
    reloaded = db.load_round_trips(db_path=db_file)
    reloaded_closed = reloaded[reloaded["status"] == "CLOSED"].iloc[0]
    assert reloaded_closed["strategy_tag"] == "2进3接力"
    assert reloaded_closed["review_note"] == "主升期排板成功"

    kpi = summarize_round_trips(reloaded)
    assert kpi["closed_count"] == 1
    assert kpi["open_count"] == 1
    assert kpi["total_pnl"] == 2563.5
    assert kpi["win_rate"] == 100.0

    attr = compute_attribution_breakdown(reloaded, "entry_emotion_phase")
    assert attr.iloc[0]["entry_emotion_phase"] == "主升发酵期"
    assert attr.iloc[0]["胜率"] == 100.0
