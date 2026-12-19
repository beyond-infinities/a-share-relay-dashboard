from datetime import date, timedelta

import duckdb
import pytest

from src.anomaly_projection import project_space
from src.experience_readonly import load_anomaly_space_readonly


DAYS = [(date(2026, 1, 1) + timedelta(days=i)).strftime("%Y%m%d") for i in range(31)]
END = DAYS[-1]
INDEX = [(day, 3000) for day in DAYS]


def _bars(changes=None, price=10):
    closes = [(changes or {}).get(i, price) for i in range(31)]
    return [(day, c, c + 1, closes[i - 1] if i else None, None, 1)
            for i, (day, c) in enumerate(zip(DAYS, closes))]


def test_each_start_rolls_both_lines_and_equality_is_not_below():
    # Base at T-8 still binds on day two. Exactly 12.10 touches the line.
    data = project_space(_bars({22: 6.05}), INDEX, END, 10)
    one, two, *_, last = data["paths"]
    assert one["first"]["below"] and one["second"]["preclose"] == 11
    assert one["second"]["limit_price"] == one["second"]["line_10"] == 12.1
    assert not one["both_below"] and two["both_below"]
    assert two["first"]["preclose"] == 10
    assert last["second"] is last["both_below"] is None
    assert last["release_pp"] > 0
    assert data["close_pullback_pct"] == pytest.approx(9.0909)
    assert "intraday_distance_pct" not in data


def test_thirty_day_base_blocks_after_short_window_rolls_and_rounding():
    data = project_space(_bars({20: 3.5}), INDEX, END, 10)
    first = data["paths"][0]["first"]
    assert first["line_10"] == 20 and first["line_30"] == 10.5
    assert data["close_distance_pct"] == -30 and first["headroom_pct"] == 5
    assert not first["below"]
    assert project_space(_bars(price=10.05), INDEX, END, 10)["paths"][0]["first"]["limit_price"] == 11.06
    assert project_space(_bars(), INDEX, END, 20)["paths"][0]["second"]["limit_price"] == 14.4


def test_gaps_and_unknown_limit_do_not_invent_paths():
    bars = _bars()
    for idx, rate in [(INDEX[:-2] + INDEX[-1:], 10), (INDEX[:-1], 10), (INDEX, None)]:
        assert "paths" not in project_space(bars, idx, END, rate)
    bars[-3] = (*bars[-3][:-1], 0)
    assert "paths" not in project_space(bars, INDEX, END, 10)


def test_readonly_projection_groups_use_future_paths_not_current_height(tmp_path):
    path = tmp_path / "history.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE daily_bars (code VARCHAR, trade_date VARCHAR, close DOUBLE, high DOUBLE, "
                   "preclose DOUBLE, pct_chg DOUBLE, tradestatus INTEGER, is_st INTEGER)")
        db.execute("CREATE TABLE index_daily_bars (index_code VARCHAR, trade_date VARCHAR, close DOUBLE)")
        db.executemany("INSERT INTO daily_bars VALUES ('600001',?,?,?,?,?,?,0)", _bars({22: 6.05}))
        db.executemany("INSERT INTO index_daily_bars VALUES ('sh000002',?,?)", INDEX)
    payload = load_anomaly_space_readonly(END, [{"code": "600001", "lianban_count": 7}], path)
    row = payload["rows"][0]
    assert row["first_start"] == 1 and row["pair_start"] == 2
    assert row["distance"]["intraday_pct"] is row["pullback"]["intraday_pct"] is None
    assert all(group == [{"code": "600001"}] for group in payload["groups"].values())


    with duckdb.connect(str(path)) as db:
        db.execute("UPDATE daily_bars SET is_st=1 WHERE trade_date=?", [END])
    sample = [{"code": "600001", "limit_pct": 10}]
    assert not load_anomaly_space_readonly(END, sample, path)["rows"][0]["paths"]
    with duckdb.connect(str(path)) as db:
        db.execute("UPDATE daily_bars SET is_st=(trade_date=?)", [DAYS[-4]])
    assert not load_anomaly_space_readonly(END, sample, path)["rows"][0]["paths"]
    with duckdb.connect(str(path)) as db:
        db.execute("UPDATE daily_bars SET is_st=0")
        db.execute("INSERT INTO index_daily_bars VALUES ('sz399107',?,3000)", [DAYS[-4]])
        db.execute("DELETE FROM daily_bars WHERE trade_date=?", [DAYS[-4]])
        db.execute("DELETE FROM index_daily_bars WHERE index_code='sh000002' AND trade_date=?", [DAYS[-4]])
        db.execute("INSERT INTO daily_bars VALUES ('600001','20251231',10,11,10,0,1,0)")
        db.execute("INSERT INTO index_daily_bars VALUES ('sh000002','20251231',3000)")
    assert not load_anomaly_space_readonly(END, sample, path)["rows"][0]["paths"]


def test_five_minute_drawdown_and_distance_require_different_evidence(tmp_path):
    from src.anomaly_projection import _ENDS
    from src.history_store import init_history_db
    from src.experience_readonly import load_cycle_observation_readonly
    path = tmp_path / "history.duckdb"
    init_history_db(path)
    with duckdb.connect(str(path)) as db:
        db.executemany("INSERT INTO daily_bars (code,trade_date,close,high,preclose,pct_chg,tradestatus) "
                       "VALUES ('600001',?,?,?,?,?,?)", _bars())
        db.executemany("INSERT INTO index_daily_bars (index_code,trade_date,close) VALUES ('sh000002',?,?)", INDEX)
        db.executemany("INSERT INTO bars_5m (code,trade_date,bar_time,high,close) "
                       "VALUES ('600001',?,?,11,10)", [(END, end) for end in _ENDS])
        db.execute("INSERT INTO hist_market_daily (trade_date,emotion_phase) VALUES (?, '冰点期')", [END])
    assert load_cycle_observation_readonly(END, path)["cycles"]["market"]["small_phase"] == "冰点"
    sample = [{"code": "600001"}]
    row = load_anomaly_space_readonly(END, sample, path)["rows"][0]
    assert row["pullback"]["intraday_pct"] == pytest.approx(9.0909)
    assert row["distance"]["intraday_pct"] is None
    with duckdb.connect(str(path)) as db:
        db.executemany("INSERT INTO bars_5m (code,trade_date,bar_time,high,close) "
                       "VALUES ('sh000002',?,?,3000,3000)", [(END, end) for end in _ENDS])
    assert load_anomaly_space_readonly(END, sample, path)["rows"][0]["distance"]["intraday_pct"] == 100

    with duckdb.connect(str(path)) as db:
        db.execute("DELETE FROM index_daily_bars WHERE trade_date=?", [END])
    row = load_anomaly_space_readonly(END, sample, path)["rows"][0]
    assert row["status"] == "pending" and row["paths"] == []
    assert row["distance"] == {"close_pct": None, "intraday_pct": None}
    assert row["pullback"] == {"intraday_pct": 9.0909, "close_pct": 9.0909}
