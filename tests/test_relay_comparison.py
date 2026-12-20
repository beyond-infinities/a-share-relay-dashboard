"""Offline checks for the two independent sources of yesterday's relay evidence."""

from contextlib import closing
import json
import sqlite3

import pytest

from src.relay_comparison import build_comparison_payload, read_legacy


_DAY = "20261218"
_PREVIOUS = "20261217"
_OLD = {"count": 2, "avg_pct": 1.25, "win_rate": 50.0, "promo_rate": 0.0}
_NULL = {"avg_pct": None, "win_rate": None, "promo_rate": None}
_NEW = {
    "previous_date": _PREVIOUS, "source": "snapshot", "status": "ready",
    "raw_count": 2, "comparable": 1, "suspended": 1, "missing": 0, "resumed": 0,
    "avg_pct": -0.123, "win_rate": 0.0, "promo_rate": 0.0,
}


@pytest.fixture
def market(tmp_path):
    path = tmp_path / "market #1.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE daily_summary (
                trade_date TEXT PRIMARY KEY, zt_count INTEGER, lianban_count INTEGER,
                prev_lb_count INTEGER, prev_lb_avg_pct REAL, prev_lb_win_rate REAL,
                promo_lb_rate REAL, promo_1_to_2_rate REAL, notes TEXT
            );
            CREATE TABLE zt_pool (trade_date TEXT, code TEXT, lianban_count INTEGER);
            CREATE TABLE prev_zt_pool (
                trade_date TEXT, code TEXT, yesterday_lianban INTEGER, pct_chg REAL, today_promoted INTEGER
            );
            INSERT INTO daily_summary(trade_date, zt_count, lianban_count) VALUES
                ('20261216',1,1), ('20261217',3,2), ('20261217x',1,1), ('20261221',1,1);
            INSERT INTO daily_summary VALUES ('20261218',0,0,2,1.25,50,0,88,'private');
            INSERT INTO zt_pool VALUES
                ('20261216','000004',8), ('20261217','600001',3), ('20261217','000002',2),
                ('20261217','000003',1), ('20261221','000004',9);
            INSERT INTO prev_zt_pool VALUES
                ('20261217','000004',8,2.0,1), ('20261218','000001',3,1.0,0),
                ('20261218','000002',2,-2.0,0), ('20261218','000003',1,10.0,1);
        """)
    return path


def _change(path, statement):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(statement)


def test_one_readonly_snapshot_with_distinct_dates_and_no_recomputation(market, monkeypatch):
    connect = sqlite3.connect
    statements = []

    def trace(database, **kwargs):
        assert database.endswith("?mode=ro") and kwargs["uri"]
        conn = connect(database, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", trace)
    before = market.stat().st_mtime_ns
    assert read_legacy(_DAY, market) == {
        "previous_hint": _PREVIOUS, "previous_codes": ["000002", "600001"], "legacy": _OLD,
    }
    assert statements[0] == "BEGIN" and statements.count("BEGIN") == 1
    assert all("notes" not in statement for statement in statements)
    assert market.stat().st_mtime_ns == before


@pytest.mark.parametrize("change", [
    "UPDATE daily_summary SET zt_count=2 WHERE trade_date='20261217'",
    "UPDATE daily_summary SET lianban_count=1 WHERE trade_date='20261217'",
    "UPDATE zt_pool SET code='000002' WHERE code='600001'",
    "UPDATE zt_pool SET code='bad' WHERE code='000003'",
    "UPDATE zt_pool SET lianban_count=2.5 WHERE code='600001'",
    "UPDATE zt_pool SET lianban_count=0 WHERE code='000003'",
    "DROP TABLE zt_pool",
])
def test_incomplete_snapshot_never_falls_back_to_an_older_pool(market, change):
    _change(market, change)
    assert read_legacy(_DAY, market) == {
        "previous_hint": _PREVIOUS, "previous_codes": None, "legacy": _OLD,
    }


def test_verified_no_relay_codes_is_distinct_from_missing_evidence(market):
    _change(market, "UPDATE zt_pool SET lianban_count=1 WHERE trade_date='20261217'")
    _change(market, "UPDATE daily_summary SET lianban_count=0 WHERE trade_date='20261217'")
    assert read_legacy(_DAY, market)["previous_codes"] == []


@pytest.mark.parametrize(("change", "count"), [
    ("UPDATE prev_zt_pool SET yesterday_lianban=1 WHERE trade_date='20261218'", 0),
    ("DELETE FROM prev_zt_pool WHERE trade_date='20261218'", 0),
    ("UPDATE daily_summary SET prev_lb_count=1", None),
    ("UPDATE prev_zt_pool SET pct_chg=NULL WHERE code='000001'", None),
    ("UPDATE prev_zt_pool SET today_promoted=2 WHERE code='000002'", None),
    ("DROP TABLE prev_zt_pool", None),
])
def test_legacy_metrics_require_selected_day_sample(market, change, count):
    _change(market, change)
    result = read_legacy(_DAY, market)
    assert result["legacy"] == {"count": count, **_NULL}
    assert result["previous_codes"] == ["000002", "600001"]


def test_legacy_missing_metrics_are_independent_and_never_use_other_rates(market):
    _change(market, "UPDATE daily_summary SET prev_lb_win_rate=1e999, promo_lb_rate=NULL")
    assert read_legacy(_DAY, market)["legacy"] == dict(_OLD, win_rate=None, promo_rate=None)


def test_missing_or_unreadable_database_stays_untouched(tmp_path):
    path = tmp_path / "missing.db"
    empty = {"previous_hint": None, "previous_codes": None, "legacy": {"count": None, **_NULL}}
    assert read_legacy(_DAY, path) == empty
    assert not path.exists()
    path.write_bytes(b"private")
    assert read_legacy(_DAY, path) == empty
    assert path.read_bytes() == b"private"
    with pytest.raises(ValueError):
        read_legacy("20260230", path)


def test_payload_is_aggregate_only_and_preserves_zero_and_delta_direction():
    legacy = dict(_OLD, notes="private")
    sample = dict(_NEW, codes=["000001"])
    result = build_comparison_payload(_DAY, legacy, sample)
    assert json.loads(json.dumps(result, allow_nan=False)) == {
        "schema_version": 1, "kind": "relay_comparison", "read_only": True,
        "trade_date": _DAY, "legacy": _OLD, "sample": _NEW,
        "delta": {"avg_pct": -1.37, "win_rate": -50.0, "promo_rate": 0.0},
    }
    assert "notes" in legacy and "codes" in sample


@pytest.mark.parametrize("overrides", [
    {"status": "empty"}, {"status": "pending"}, {"comparable": 0}, {"comparable": None},
    {"previous_date": _DAY}, {"previous_date": None}, {"source": "unknown"},
])
def test_unverified_sample_does_not_change_legacy_or_yield_a_delta(overrides):
    result = build_comparison_payload(_DAY, _OLD, {**_NEW, **overrides})
    assert result["legacy"] == _OLD and result["delta"] == _NULL
    assert all(result["sample"][key] is None for key in _NULL)


def test_partial_evidence_uses_only_finite_matched_metrics():
    sample = dict(_NEW, source="daily_bars", win_rate=float("inf"), promo_rate=100)
    result = build_comparison_payload(_DAY, dict(_OLD, avg_pct=float("nan")), sample)
    assert result["delta"] == dict(_NULL, promo_rate=100)
    json.dumps(result, allow_nan=False)
    result = build_comparison_payload(_DAY, dict(_OLD, count=0), _NEW)
    assert result["sample"] == _NEW and result["delta"] == _NULL
