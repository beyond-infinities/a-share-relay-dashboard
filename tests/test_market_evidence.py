"""Same-source cycle history, dated post-close evidence and missing benchmark sessions."""

from contextlib import closing
import sqlite3

import duckdb
import pandas as pd
import pytest
import requests

from scripts.experience_frontend import build_api_payload
from src import anomaly_monitor, fetcher
from src.db import save_day_snapshot
from src.experience_readonly import build_home_relay_payload, load_day_data_readonly, payload_json
from src.history_store import init_history_db
from src.limit_reasons import parse_review
from src.storage.sqlite_market import record_daily_attribution_correction, save_daily_attributions
from tests.test_experience_frontend import _seed_db
from tests.test_fetcher import _raw_zt_pool


DAY = "20261219"
META = """<script type="application/ld+json">{"@type":"Dataset","datePublished":"2026-12-19",
"url":"https://zhiguwang.cn/review/20261219"}</script>"""
CARD = """<div class="stock"><div class="stock-h"><span class="scode">600001</span>
<span class="sname">甲公司</span></div><div class="sreason">算力+液冷+算力</div>
<div class="smeta">首封 09:35:00 · 换手 1%</div></div>"""


def test_cycle_uses_snapshot_for_current_score_and_continuity(tmp_path):
    db, history = tmp_path / "market.db", tmp_path / "daily.duckdb"
    _seed_db(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany("INSERT INTO daily_summary(trade_date,emotion_score,emotion_phase,synced_at,notes)"
                         " VALUES (?,?,'主升发酵期','','hidden')",
                         [("20261218", 61), ("2026-12-23", 10), ("20261220", 90)])
    init_history_db(history)
    with duckdb.connect(str(history)) as conn:
        conn.execute("INSERT INTO hist_market_daily(trade_date, emotion_score, emotion_phase, max_height,"
                     "lianban_count,dt_count) VALUES ('20261219',10,'冰点期',9,30,40),"
                     " ('20261218',12,'冰点期',8,20,42)")
    for path in (history, tmp_path / "missing"):
        result = build_api_payload("date=" + DAY, db, path)
        assert "hidden" not in payload_json(result)
        cycle = result["cycle_observation"]
        assert cycle["source"] == "daily_summary"
        assert [r["trade_date"] for r in cycle["rows"]] == ["20261218", DAY]
        row = cycle["rows"][-1]
        assert row["score_delta"] == 1 and row["continuity_days"] == 2
        for key in ("emotion_score", "emotion_phase", "max_height", "lianban_count", "dt_count"):
            assert row[key] == result["home"][key]
        assert "最高板 3" in row["support"] and "跌停家数 1" in row["counter_evidence"]


def test_dated_stock_card_rejects_wrong_name_code_day_duplicate_and_late_news():
    zt = fetcher.normalize_zt_pool(_raw_zt_pool(with_reason=False))
    assert parse_review(META + CARD + "<p>晚间消息</p>", DAY, zt) == {"600001": "算力+液冷+算力"}
    for bad in (CARD, META + CARD + CARD, META.replace("12-19", "12-18") + CARD,
                META + CARD.replace("甲公司", "乙公司"), META + CARD.replace("600001", "600002"),
                META + CARD.replace("09:35:00", "09:35:01")):
        assert parse_review(bad, DAY, zt) == {}
    raw = _raw_zt_pool(with_reason=False)
    raw["涨停原因"], raw["原因"] = "", "原始题材"
    priority = fetcher.normalize_zt_pool(raw)
    assert priority.iloc[0]["daily_attribution"] == "原始题材"
    assert not parse_review(META + CARD, DAY, priority)


def test_optional_reason_failure_preserves_snapshot_and_corrections(monkeypatch, tmp_path):
    monkeypatch.setattr(fetcher, "_verify_eastmoney_qdate", lambda *a, **kw: "")
    monkeypatch.setattr(fetcher.time, "sleep", lambda *_: None)

    def pools(fetch):
        raw = iter([_raw_zt_pool(with_reason=False)] + [pd.DataFrame()] * 3)
        monkeypatch.setattr(fetcher, "_retry_call", lambda *a, **kw: (next(raw), "", False))
        monkeypatch.setattr(fetcher, "fetch_review", fetch)
        frames, warnings, failed = fetcher.fetch_day_pools(DAY)
        assert not failed
        return frames["zt_pool"], warnings

    def offline(*args, **kwargs):
        raise requests.Timeout()

    assert pools(offline)[1]
    zt, warnings = pools(lambda day, pool, **kw: parse_review(META + CARD, day, pool))
    assert not warnings
    db = tmp_path / "market.db"

    def save():
        save_day_snapshot(DAY, {"zt_count": 1, "synced_at": ""}, zt, pd.DataFrame(), pd.DataFrame(),
                          pd.DataFrame(), pd.DataFrame(), db_path=db)
        return build_home_relay_payload(load_day_data_readonly(DAY, db), DAY)["relay"]["ladder"][0]

    row = save()
    assert row["post_close_topics"] == ["算力", "液冷"] and not row["daily_attribution"]
    assert any(item["source_status"] == "post_close" and DAY in item["source_ref"]
               for item in row["daily_attribution_evidence"])
    record_daily_attribution_correction(DAY, "600001", "液冷", "散热", db_path=db)
    assert save()["post_close_topics"] == ["算力", "散热"]


def test_per_stock_fallback_distinguishes_cross_day_and_late_second(tmp_path):
    db = tmp_path / "market.db"
    _seed_db(db)
    data = load_day_data_readonly(DAY, db)
    data["daily_attributions"] = pd.DataFrame([
        {"code": "000002", "topic": "其他", "trade_date": DAY, "source_status": "available"},
        {"code": "600001", "topic": "异日", "trade_date": "20261218", "source_status": "available"},
    ])
    row = build_home_relay_payload(data, DAY)["relay"]["ladder"][0]
    assert row["daily_attribution"] == ["算力扩散", "液冷服务器"]
    save_daily_attributions([dict(trade_date=DAY, code="600001", topic="晚到", source_status="available",
                                  source_time="09:35:01", limit_up_time="09:35:00")], db)
    row = build_home_relay_payload(load_day_data_readonly(DAY, db), DAY)["relay"]["ladder"][0]
    assert "晚到" not in row["daily_attribution"]


def test_legacy_evidence_checked_by_day_second_and_topic(tmp_path):
    db = tmp_path / "market.db"
    _seed_db(db)
    data = load_day_data_readonly(DAY, db)
    base = dict(trade_date=DAY, code="600001", source_status="available", limit_up_time="09:35:00")
    data["daily_attributions"] = pd.DataFrame([
        dict(base, topic="算力扩散", user_correction="算力", source_time="09:31"),
        dict(base, topic="跨日", user_correction="", source_time="2026-12-20 08:00"),
        dict(base, topic="晚到", user_correction="", source_time="20261219 09:35:01"),
    ])
    row = build_home_relay_payload(data, DAY)["relay"]["ladder"][0]
    assert row["daily_attribution"] == ["算力", "液冷服务器"]
    assert [e["source_status"] for e in row["daily_attribution_evidence"]] == ["available", "late", "late"]
    data["daily_attributions"] = data["daily_attributions"].iloc[1:]
    assert build_home_relay_payload(data, DAY)["relay"]["ladder"][0]["daily_attribution"] == ["算力扩散", "液冷服务器"]
    data["zt_pool"].loc[data["zt_pool"].code.eq("600001"), "daily_attribution"] = "算力/液冷|测试"
    data["daily_attributions"] = pd.DataFrame([
        dict(base, topic="算力", source_time="2026-12-18 18:00"),
        dict(base, topic="液冷", source_time="2026-12-19 09:35:01"),
        dict(base, topic="测试", source_time="2026-12-20 08:00"),
    ])
    assert build_home_relay_payload(data, DAY)["relay"]["ladder"][0]["daily_attribution"] == ["算力"]


def test_sparse_evidence_does_not_display_missing_correction_as_nan(tmp_path):
    db = tmp_path / "market.db"
    _seed_db(db)
    data = load_day_data_readonly(DAY, db)
    data["daily_attributions"] = pd.DataFrame([
        dict(code="600001", topic="算力扩散", user_correction="算力"),
        dict(code="600001", topic="液冷服务器"),
    ])
    row = build_home_relay_payload(data, DAY)["relay"]["ladder"][0]
    assert row["daily_attribution"] == ["算力", "液冷服务器"]
    assert row["daily_attribution_evidence"][1]["user_correction"] == ""


@pytest.mark.parametrize("primary,backup,expected", [
    ([100., 0., 0.], [99., 105., 110.], (110, 4.762)),
    ([100., 0., 110.], [99., 105., 111.], (110, 4.762)),
    ([100., 0., 110.], [99., 0., 111.], (110, None)),
])
def test_targeted_benchmark_sync_recovers_only_missing_session(monkeypatch, tmp_path, primary, backup, expected):
    monkeypatch.setattr(anomaly_monitor, "BENCHMARK_INDICES", {"sz399102": "创业板综"})
    days = ["2026-12-17", "2026-12-18", "2026-12-19"]
    sources = iter([pd.DataFrame({"date": days, "close": primary}),
                    pd.DataFrame({"date": days, "close": backup})])
    monkeypatch.setattr(anomaly_monitor, "_retry_call", lambda *a, **kw: (next(sources), "", False))
    history = tmp_path / "history.duckdb"
    count, warnings = anomaly_monitor.sync_benchmark_indices(end_date=DAY, db_path=history)
    assert count in (2, 3) and not warnings
    with duckdb.connect(str(history), read_only=True) as conn:
        rows = conn.execute("SELECT close,pct_chg FROM index_daily_bars ORDER BY trade_date").fetchall()
        assert rows[-1] == expected
        if count == 3:
            assert rows[1] == (105, 5)


@pytest.mark.parametrize("invalid_day,expected", [("2026-01-09", None), ("2026-01-08", 5.)])
def test_invalid_lead_in_checks_only_immediate_predecessor(monkeypatch, tmp_path, invalid_day, expected):
    history = tmp_path / "index.duckdb"
    init_history_db(history)
    with duckdb.connect(str(history)) as conn:
        conn.execute("""INSERT INTO index_daily_bars (trade_date,index_code,close,pct_chg)
                        VALUES ('20260109','sh000002',100,1),('20260112','sh000002',105,5)""")
    monkeypatch.setattr(anomaly_monitor, "BENCHMARK_INDICES", {"sh000002": "上证A指"})
    df = pd.DataFrame({"date": [invalid_day, "2026-01-12", "2026-03-13"], "close": [0, 105, 110]})
    monkeypatch.setattr(anomaly_monitor, "_retry_call", lambda *a, **kw: (df, "", False))
    _, warnings = anomaly_monitor.sync_benchmark_indices(days=30, end_date="20260313", db_path=history)
    assert any("前收" in msg for msg in warnings) == (expected is None)
    with duckdb.connect(str(history), read_only=True) as conn:
        assert conn.execute("SELECT pct_chg FROM index_daily_bars WHERE trade_date='20260112'").fetchone() == (expected,)


@pytest.mark.parametrize("lead,first,expected", [
    (True, 105., 5.),    # Friday warms Monday without being written.
    (False, 105., 5.),   # Truncated source, same close.
    (False, 110., None), # Revised price, old return is invalid.
    (True, 110., 10.),
])
def test_benchmark_window_preserves_or_recomputes_first_return(monkeypatch, tmp_path, lead, first, expected):
    history = tmp_path / "index.duckdb"
    init_history_db(history)
    with duckdb.connect(str(history)) as conn:
        conn.execute("""INSERT INTO index_daily_bars (trade_date,index_code,close,pct_chg) VALUES
                     ('20260112','sh000002',105,5), ('20260113','sh000002',108,2.857),
                     ('20260114','sh000002',110,1.852)""")
    monkeypatch.setattr(anomaly_monitor, "BENCHMARK_INDICES", {"sh000002": "上证A指"})

    def quotes(*args, **kw):
        assert kw["start_date"] <= "20260109" and kw["end_date"] == "20260313"
        days = [("2026-01-09", 100.)] if lead else []
        # Tuesday was completely omitted by the vendor. Do not attribute two days to Wednesday.
        days.extend([("2026-01-12", first), ("2026-01-14", 110.), ("2026-03-13", 112.)])
        return pd.DataFrame(days, columns=["date", "close"]), "", False

    monkeypatch.setattr(anomaly_monitor, "_retry_call", quotes)
    for attempt in range(2):
        count, warnings = anomaly_monitor.sync_benchmark_indices(days=30, end_date="20260313", db_path=history)
        assert count == (4 if first == 110 and not attempt else 3)
        assert bool(warnings) == (expected is None)
        with duckdb.connect(str(history), read_only=True) as conn:
            assert conn.execute("SELECT trade_date,close,pct_chg FROM index_daily_bars ORDER BY 1 LIMIT 3").fetchall() == [
                ("20260112", first, expected), ("20260113", 108., 2.857 if first == 105 else -1.818),
                ("20260114", 110., None)
            ]
