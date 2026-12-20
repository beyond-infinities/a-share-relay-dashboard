"""Synthetic market-day pairs for the read-only D04 comparison."""

import pytest

from src import relay_market_sample
from src.history_store import get_history_connection
from src.relay_market_sample import load_market_sample


FRIDAY = "20260109"
MONDAY = "20260112"


def _history(tmp_path, sql):
    path = tmp_path / "history.duckdb"
    with get_history_connection(path) as conn:
        conn.execute("""
            CREATE TABLE daily_bars (
                trade_date VARCHAR, code VARCHAR, tradestatus INT DEFAULT 1,
                is_zt INT DEFAULT 0, lianban_count INT DEFAULT 0,
                close DOUBLE DEFAULT 10, preclose DOUBLE DEFAULT 10, pct_chg DOUBLE DEFAULT 0,
                PRIMARY KEY (trade_date, code)
            )
        """)
        conn.execute(sql)
    return path


def test_market_friday_to_monday_uses_one_read_only_connection(tmp_path, monkeypatch):
    path = _history(tmp_path, """
        INSERT INTO daily_bars (trade_date, code, tradestatus, is_zt, lianban_count, pct_chg) VALUES
        ('20260108', '000009', 1, 1, 3, 10),
        ('20260109', '000001', 1, 1, 2, 10), ('20260109', '000002', 1, 1, 3, 10),
        ('20260109', '000003', 1, 1, 2, 10), ('20260109', '000004', 1, 1, 2, 10),
        ('20260109', '000005', 1, 1, 2, 10), ('20260109', '000006', 0, 1, 2, 0),
        ('20260109', '000007', 1, 1, 1, 10), ('20260109', '000008', 1, 0, 3, 2),
        ('20260112', '000001', 1, 1, 3, 10), ('20260112', '000002', 1, 0, 0, -3.15),
        ('20260112', '000003', 1, 0, 0, 0), ('20260112', '000004', 0, 0, 0, NULL),
        ('20260112', '000006', 1, 1, 1, 10), ('20260112', '000009', 1, 1, 4, 10),
        ('20260113', '000005', 1, 1, 3, 10)
    """)
    calls = []

    def counted(db_path, *, read_only):
        calls.append((db_path, read_only))
        return get_history_connection(db_path, read_only=read_only)

    monkeypatch.setattr(relay_market_sample, "get_history_connection", counted)
    result = load_market_sample(MONDAY, path, "20260108", ["000009"])
    assert calls == [(path, True)]
    assert result == {
        "previous_date": FRIDAY, "source": "daily_bars", "status": "ready",
        "raw_count": 5, "comparable": 3, "suspended": 1, "missing": 1, "resumed": 1,
        "avg_pct": 2.28, "win_rate": 33.3, "promo_rate": 33.3,
    }
    assert load_market_sample(MONDAY, path, FRIDAY, None) == result
    assert load_market_sample(MONDAY, path, "20260113", ["000005"]) == result


def test_snapshot_pool_excludes_resumptions_and_keeps_real_zeros(tmp_path):
    path = _history(tmp_path, """
        INSERT INTO daily_bars (trade_date, code, tradestatus, is_zt, lianban_count, pct_chg) VALUES
        ('20260109', '000001', 0, 0, 0, 0), ('20260109', '000002', 0, 0, 0, 0),
        ('20260109', '000003', 1, 1, 2, 10),
        ('20260112', '000001', 1, 1, 1, 10), ('20260112', '000002', 1, 0, 0, 4),
        ('20260112', '000003', 1, 1, 3, 10), ('20260112', '000004', 1, 0, 0, 0)
    """)
    assert load_market_sample(MONDAY, path, FRIDAY, ["000001", "000004", "000004"]) == {
        "previous_date": FRIDAY, "source": "snapshot", "status": "ready",
        "raw_count": 2, "comparable": 1, "suspended": 0, "missing": 1, "resumed": 2,
        "avg_pct": 0.0, "win_rate": 0.0, "promo_rate": 0.0,
    }
    empty = load_market_sample(MONDAY, path, FRIDAY, [])
    assert empty["status"] == "empty" and empty["source"] == "snapshot"
    assert empty["raw_count"] == empty["comparable"] == 0 and empty["resumed"] == 2
    assert empty["avg_pct"] is empty["win_rate"] is empty["promo_rate"] is None


def test_observed_first_board_is_not_a_consecutive_sample(tmp_path):
    path = _history(tmp_path, """
        INSERT INTO daily_bars (trade_date, code, is_zt, lianban_count) VALUES
        ('20260109', '000001', 1, 1), ('20260112', '000001', 1, 2)
    """)
    result = load_market_sample(MONDAY, path)
    assert result["status"] == "empty" and result["source"] == "daily_bars"
    assert result["raw_count"] == result["resumed"] == 0
    assert result["avg_pct"] is result["win_rate"] is result["promo_rate"] is None


def test_invalid_quotes_or_flags_never_enter_any_metric(tmp_path):
    path = _history(tmp_path, """
        INSERT INTO daily_bars (trade_date, code, tradestatus, close, preclose, pct_chg, is_zt) VALUES
        ('20260112', '000001', 1, 10, 10, NULL, 0), ('20260112', '000002', 1, 10, 10, 'nan', 0),
        ('20260112', '000003', 1, 10, 10, 'inf', 1), ('20260112', '000004', 1, 10, 10, 2, NULL),
        ('20260112', '000005', 1, 10, 10, 1, 2), ('20260112', '000006', 2, 10, 10, 2, 0),
        ('20260112', '000007', 1, 0, 10, 2, 0), ('20260112', '000008', 1, 10, 'inf', 3, 0),
        ('20260112', '000009', 0, NULL, NULL, NULL, NULL)
    """)
    codes = [f"{i:06d}" for i in range(1, 11)]
    result = load_market_sample(MONDAY, path, FRIDAY, codes)
    assert result["status"] == "pending" and result["resumed"] is None
    assert (result["raw_count"], result["comparable"], result["suspended"], result["missing"]) == (10, 0, 1, 9)
    assert result["avg_pct"] is result["win_rate"] is result["promo_rate"] is None
    paused = load_market_sample(MONDAY, path, FRIDAY, ["000009"])
    assert paused["status"] == "empty" and paused["suspended"] == 1 and paused["missing"] == 0
    assert paused["avg_pct"] is paused["win_rate"] is paused["promo_rate"] is None


@pytest.mark.parametrize("calendar", ["index_daily_bars", "hist_market_daily"])
def test_missing_weekday_blocks_older_stock_or_snapshot(calendar, tmp_path):
    path = _history(tmp_path, """
        INSERT INTO daily_bars (trade_date, code, is_zt, lianban_count) VALUES
        ('20260109', '000001', 1, 2), ('20260113', '000001', 1, 3)
    """)
    gap = load_market_sample("20260113", path, FRIDAY, ["000001"])
    assert gap["status"] == "pending" and gap["previous_date"] is None
    with get_history_connection(path) as conn:
        conn.execute(f"CREATE TABLE {calendar} AS SELECT '20260112' AS trade_date")
    known = load_market_sample("20260113", path, FRIDAY, ["000001"])
    assert known["previous_date"] == MONDAY
    assert known["source"] == "unknown" and known["status"] == "pending"
    assert known["raw_count"] is known["resumed"] is None


def test_missing_store_and_incomplete_rows_cannot_prove_zero(tmp_path):
    path = tmp_path / "absent" / "history.duckdb"
    unknown = load_market_sample(MONDAY, path)
    assert unknown["status"] == "pending" and unknown["raw_count"] is unknown["resumed"] is None
    partial = load_market_sample(MONDAY, path, FRIDAY, ["000001"])
    assert partial["missing"] == 1 and partial["suspended"] == 0 and partial["resumed"] is None
    assert not path.parent.exists()

    with get_history_connection(path) as conn:
        conn.execute("""
            CREATE TABLE daily_bars (trade_date VARCHAR, code VARCHAR, tradestatus INT);
            INSERT INTO daily_bars VALUES ('20260109', '000001', 1), ('20260112', '000001', 1)
        """)
    unknown = load_market_sample(MONDAY, path)
    assert unknown["status"] == "pending" and unknown["raw_count"] is None
    assert unknown["resumed"] == 0
    partial = load_market_sample(MONDAY, path, FRIDAY, ["000001"])
    assert partial["missing"] == 1 and partial["status"] == "pending"


def test_weekday_closure_requires_matching_benchmark_sessions_without_intervening_data(tmp_path):
    path = _history(tmp_path, """
        INSERT INTO daily_bars (trade_date, code, is_zt, lianban_count)
        VALUES ('20260109','000001',1,2), ('20260113','000001',1,3);
        CREATE TABLE index_daily_bars (trade_date VARCHAR, index_code VARCHAR, close DOUBLE);
        INSERT INTO index_daily_bars VALUES
        ('20260109','sh000002',2000), ('20260113','sh000002',2020), ('20260114','sh000002',2040)
    """)
    selected = "20260113"
    result = load_market_sample(selected, path, FRIDAY, ["000001"])
    assert result["previous_date"] == FRIDAY and result["comparable"] == 1
    # A later SQLite snapshot or an intervening market row overrides a sparse index.
    assert load_market_sample(selected, path, MONDAY, [])["previous_date"] == MONDAY
    with get_history_connection(path) as conn:
        conn.execute("INSERT INTO daily_bars(trade_date,code) VALUES ('20260112','000002')")
    after = load_market_sample(selected, path, FRIDAY, ["000001"])
    assert after["previous_date"] == MONDAY and after["source"] == "daily_bars"
    assert after["comparable"] == 0
