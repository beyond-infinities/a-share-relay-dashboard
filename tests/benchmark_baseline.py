"""Optional offline measurements. Run with python -m tests.benchmark_baseline."""

from collections import Counter
from contextlib import ExitStack, nullcontext
import json
from math import ceil
from pathlib import Path
import platform
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
import tracemalloc
from unittest.mock import patch

import duckdb
import pandas as pd

from scripts import experience_frontend
from scripts.experience_frontend import build_api_payload
from src.db import save_day_snapshot
from src.experience_anomaly import load_anomaly_readonly
from src.history_store import get_history_connection, init_history_db
from src.strategy_engine import load_backtest_panel


def scenarios(root, *, stocks=120):
    """Only called with an empty, disposable directory. No production input paths."""
    if any(root.iterdir()):
        raise ValueError("Expected a fresh sample directory")
    if not 120 <= stocks <= 5000:
        raise ValueError("Expected 120 to 5000 synthetic stocks")
    market, history = root / "market.db", root / "history.duckdb"
    days = pd.bdate_range("2024-03-04", periods=45).strftime("%Y%m%d").tolist()
    last = days[-1]
    empty = pd.DataFrame()
    pool = pd.DataFrame([dict(code="600001", name="样本", lianban_count=2, industry="示例",
                              close_price=12.1, pct_chg=10, amount=1e8)])
    save_day_snapshot(last, dict(zt_count=1, lianban_count=1, max_height=2, emotion_score=50),
                      pool, empty, empty, empty, empty, db_path=market)
    init_history_db(history)
    with get_history_connection(history) as conn:
        conn.execute("""INSERT INTO stock_meta(code,bs_code,name,industry,board,limit_pct,updated_at)
                        SELECT c, 'sh.'||c, c, '示例', 'MAIN', 10, 't'
                        FROM (SELECT (600001+i)::VARCHAR c FROM range(120) t(i))""")
        conn.execute("""INSERT INTO hist_market_daily(trade_date,emotion_score)
                        SELECT d,50 FROM unnest(?) t(d)""", [days])
        conn.execute("""INSERT INTO index_daily_bars SELECT trade_date,'sh000002',100,0
                        FROM hist_market_daily""")
        conn.execute("""
            INSERT INTO daily_bars(trade_date,code,close,preclose,low,high,open,pct_chg,
                                   amount,is_zt,lianban_count)
            WITH calendar AS (
                SELECT trade_date, row_number() OVER (ORDER BY trade_date) AS n FROM hist_market_daily
            ), prices AS (
                SELECT trade_date,code,n,
                   CASE WHEN code='600001' THEN 10*pow(1.1,greatest(n-43,0))
                        WHEN code BETWEEN '600002' AND '600013' THEN 10*pow(1.06,greatest(n-35,0))
                        ELSE 10 END AS price
                FROM calendar CROSS JOIN stock_meta
            ), bars AS (
                SELECT *, lag(price,1,10) OVER (PARTITION BY code ORDER BY trade_date) AS pre FROM prices
            )
            SELECT trade_date,code,price,pre,pre,price,pre,(price/pre-1)*100,1e8,
                   (code='600001' AND n>=44)::INT, CASE WHEN code='600001' THEN greatest(n-43,0) ELSE 0 END
            FROM bars
        """)

        if stocks > 120:
            # Keep the same twelve hits. Only add flat series, without
            # metadata, to measure the cost of examining the full universe.
            conn.execute("""
                INSERT INTO daily_bars(trade_date,code,close,preclose,pct_chg)
                SELECT trade_date, CAST(600000+i AS VARCHAR), 10, 10, 0
                FROM hist_market_daily CROSS JOIN range(121, ?) r(i)
            """, [stocks + 1])

    def home():
        result = build_api_payload("date=" + last, market, history)
        assert result["trade_date"] == last and result["status"] == "ready"

    def scan():
        result = load_anomaly_readonly(last, market, history)
        assert result["status"] == "ready" and result["totals"]["scanned"] == stocks
        assert result["totals"]["near10"] == 12 and result["totals"]["hit10"] == 0

    def panel():
        bars, daily = load_backtest_panel(days[0], last, history)
        assert (len(bars), len(daily)) == (stocks * 45, 45)

    return {"home": home, "scan": scan, "panel": panel}


def profile_once(action):
    """Keep counters and Python allocation tracking out of the timing samples."""
    counts = Counter()

    def count(key, fn):
        def wrapped(*args, **kwargs):
            counts[key] += 1
            result = fn(*args, **kwargs)
            if key == "sqlite_connect":
                result.set_trace_callback(lambda _: counts.update(["sqlite_statement"]))
            return result
        return wrapped

    with ExitStack() as stack:
        for obj, attr, key in [(sqlite3, "connect", "sqlite_connect"),
                               (duckdb, "connect", "duck_connect"),
                               (duckdb.DuckDBPyConnection, "execute", "duck_execute")]:
            stack.enter_context(patch.object(obj, attr, count(key, getattr(obj, attr))))
        tracemalloc.start()
        try:
            action()
            counts["python_peak_kib"] = round(tracemalloc.get_traced_memory()[1] / 1024)
        finally:
            tracemalloc.stop()
    return counts


def measure(action, repeat=20):
    samples = []
    for _ in range(repeat + 1):
        start = perf_counter()
        action()
        samples.append((perf_counter() - start) * 1000)
    warm = sorted(samples[1:])
    return dict(first_ms=round(samples[0], 2), median_ms=round(median(warm), 2),
                p95_ms=round(warm[ceil(.95 * repeat) - 1], 2), **profile_once(action))


if __name__ == "__main__":
    with TemporaryDirectory() as directory, patch("socket.socket.connect", side_effect=AssertionError("offline")):
        print(json.dumps(dict(python=platform.python_version(), pandas=pd.__version__, duckdb=duckdb.__version__,
                              sqlite=sqlite3.sqlite_version)))
        actions = scenarios(Path(directory))
        with patch.object(experience_frontend, "history_read_request", lambda path: nullcontext()):
            print("home_separate", json.dumps(measure(actions["home"])))
        for name, action in actions.items():
            print(name, json.dumps(measure(action)))
