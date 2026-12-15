"""Offline coverage checks for the selected day's raw distribution."""

from src import market_breadth
from src.history_store import get_history_connection, init_history_db
from src.history_sync import rebuild_historical_emotion
from src.market_breadth import load_market_breadth


def test_missing_store_and_partial_tables_are_read_only(tmp_path):
    path = tmp_path / "absent" / "history.duckdb"
    day = "20260105"
    assert load_market_breadth(day, db_path=path).row_count == 0
    assert not path.parent.exists()

    with get_history_connection(path) as conn:
        conn.execute("CREATE TABLE daily_bars(trade_date VARCHAR, code VARCHAR, tradestatus INT, pct_chg DOUBLE)")
        conn.execute("INSERT INTO daily_bars VALUES (?, '000001', 1, -0.001)", [day])
    before = path.stat()
    result = load_market_breadth(day, db_path=path)
    assert result.declines == (("000001", -0.001),)
    assert result.rebuilt_counts is result.summary_matches is None
    assert (path.stat().st_mtime_ns, path.stat().st_size) == (before.st_mtime_ns, before.st_size)
    with get_history_connection(path, read_only=True) as conn:
        assert conn.execute("SHOW TABLES").fetchall() == [("daily_bars",)]


def test_disjoint_exclusions_and_unrounded_distribution(tmp_path, monkeypatch):
    path = tmp_path / "history.duckdb"
    init_history_db(path)
    with get_history_connection(path) as conn:
        conn.execute("""
            INSERT INTO daily_bars (trade_date, code, tradestatus, pct_chg) VALUES
            ('20260105', '000001', 1, 0.0001), ('20260105', '000002', 1, 0),
            ('20260105', '000003', 1, -0.0001), ('20260105', '000004', 1, -3),
            ('20260105', '000005', 1, -3), ('20260105', '000006', 0, 12),
            ('20260105', '000007', 0, NULL), ('20260105', '000008', 1, NULL),
            ('20260105', '000009', 1, 'nan'), ('20260105', '000010', 1, 'inf'),
            ('20260105', '000011', 1, '-inf'), ('20260106', '000002', 1, 5)
        """)
        conn.execute("INSERT INTO hist_market_daily (trade_date, up_count, down_count) VALUES ('20260105', 3, 1)")

    connections = []

    def counted_connection(db_path, *, read_only):
        assert db_path == path and read_only
        connections.append(db_path)
        return get_history_connection(db_path, read_only=True)

    monkeypatch.setattr(market_breadth, "get_history_connection", counted_connection)
    day = load_market_breadth("20260105", db_path=path)
    assert connections == [path]
    assert (day.row_count, day.sample_count, day.excluded_status_count, day.invalid_pct_count) == (11, 5, 2, 4)
    assert day.declines == (("000004", -3), ("000005", -3), ("000003", -0.0001))
    assert day.zeros == (("000002", 0),)
    assert day.advances == (("000001", 0.0001),)
    assert day.rebuilt_counts == (3, 1) and day.summary_matches is False


def test_rebuilt_counts_match_and_never_replace_detail(tmp_path):
    path = tmp_path / "history.duckdb"
    init_history_db(path)
    assert load_market_breadth("20260105", db_path=path).sample_count == 0
    with get_history_connection(path) as conn:
        conn.execute("""
            INSERT INTO daily_bars (trade_date, code, tradestatus, pct_chg, amount) VALUES
            ('20260105', '000001', 1, 1.21, 100), ('20260105', '000002', 1, 0, 200),
            ('20260105', '000003', 0, -3.2, 0), ('20260106', '000001', 1, -2.4, 300)
        """)
    assert rebuild_historical_emotion(db_path=path) == 2
    day = load_market_breadth("20260105", db_path=path)
    assert day.rebuilt_counts == (1, 0) and day.summary_matches is True
    assert day.sample_count == 2 and day.excluded_status_count == 1

    with get_history_connection(path) as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date = '20260106'")
    missing = load_market_breadth("20260106", db_path=path)
    assert missing.rebuilt_counts == (0, 1) and missing.summary_matches is None
    assert missing.sample_count == missing.row_count == 0
