"""Dated pool recovery with synthetic receipts, day bars and isolated stores."""
from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from src import db, fetcher, historical_pools, sync
from src.history_store import get_history_connection, init_history_db
from tests.test_fetcher import _raw_zt_pool

FIRST, SECOND, TODAY = "20240305", "20240306", "20240307"


@pytest.fixture
def replay(tmp_path, monkeypatch):
    market, history = tmp_path / "market.db", tmp_path / "daily.duckdb"
    state = SimpleNamespace(case="", calls=0, stamp=TODAY, market=market, history=history)
    db.init_db(market)
    init_history_db(history)
    with get_history_connection(history) as con:
        con.executemany("INSERT INTO daily_bars(trade_date,code,close,tradestatus) VALUES(?,?,?,?)", [
            (day, f"60000{i}", 8 if i == 5 else 10 + offset + i, int(i != 5 or day != FIRST))
            for offset, day in enumerate(("20240304", FIRST, SECOND, TODAY))
            for i in (1, 3, 4, 5)
        ])
    monkeypatch.setattr(historical_pools, "shanghai_today", lambda: TODAY)
    monkeypatch.setattr(fetcher, "time", SimpleNamespace(sleep=lambda t: None))
    monkeypatch.setattr(sync, "fetch_index_series", lambda **kw:
                        {day: {"sh_index_close": 1000, "previous_trade_date": prev}
                         for day, prev in ((FIRST, "20240304"), (SECOND, FIRST), (TODAY, SECOND))})

    def get(session, url, **kw):
        assert not session.trust_env
        if "getTopicZTPool" in url:
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": {"qdate": state.stamp}})
        assert url.endswith(".html")
        day = url[-13:-5]
        card = """<div class="stock"><div class="stock-h"><span class="scode">600001</span>
            <span class="sname">甲公司</span></div><div class="sreason">样例</div>
            <div class="smeta">首封 09:35:00</div></div>"""
        meta = ('<script type="application/ld+json">{"@type":"Dataset","datePublished":"2024-03-'
                + day[-2:] + '","url":"https://zhiguwang.cn/review/' + day + '"}</script>')
        if state.case == "wrong_page":
            meta = meta.replace(day, TODAY)
        if state.case == "wrong_seal":
            card = card.replace("09:35", "09:36")
        cards = card * (2 if state.case == "duplicate_card" else 1)
        if day == FIRST:
            cards += card.replace("600001", "600005").replace("09:35:00", "-")
        return SimpleNamespace(status_code=200, content=(meta + cards).encode())

    def reader(fn, *, bypass_proxy, observe, date):
        state.calls += 1
        assert bypass_proxy and observe is not None
        i = {fetcher.ak.stock_zt_pool_em: 1, fetcher.ak.stock_zt_pool_previous_em: 1,
             fetcher.ak.stock_zt_pool_zbgc_em: 3, fetcher.ak.stock_zt_pool_dtgc_em: 4}[fn]
        offset = 1 if date == FIRST else 2
        if state.case == "wrong_day" or (state.case == "mixed" and i == 4):
            offset = 3
        raw = _raw_zt_pool(with_reason=False).assign(
            代码=f"60000{i}", 最新价=10 + offset + i, 涨停价=13, 涨速=0, 振幅=1, 昨日封板时间=93500,
            昨日连板数=2, 动态市盈率=10, 封单资金=10, 板上成交额=10, 连续跌停=1, 开板次数=1,
        )
        if date == FIRST and fn is fetcher.ak.stock_zt_pool_em:
            raw = pd.concat([raw, raw.assign(代码="600005", 最新价=8, 首次封板时间=0, 涨停原因="停牌不采纳")],
                            ignore_index=True)
        rows = [{"c": r.代码, "p": r.最新价 * 1000} for r in raw.itertuples()]
        if state.case == "duplicate" and i == 3:
            rows += rows
        if state.case == "empty" and i == 4:
            rows = []
        observe({"rc": 0, "data": {"qdate": "20240304" if state.case == "conflict" and i == 3 else TODAY,
                                    "pool": rows, "tc": len(rows) + int(state.case == "partial" and i == 3)}})
        return raw

    monkeypatch.setattr(requests.Session, "get", get)
    monkeypatch.setattr(fetcher, "read_ak", reader)
    state.run = lambda dates, force=False: sync.sync_trade_dates(
        dates, db_path=market, history_db_path=history, bypass_proxy=True, refresh_trades=False, force=force)
    return state


def test_missing_only_and_previous_suspension(replay):
    result = replay.run([SECOND, FIRST])
    assert result.synced_dates == [FIRST, SECOND] and not result.failed_dates
    assert replay.calls == 8
    with db.get_connection(replay.market) as con:
        con.execute("UPDATE daily_summary SET notes='保留', synced_at='old' WHERE trade_date=?", (FIRST,))
        assert con.execute("SELECT daily_attribution FROM zt_pool WHERE code='600005'").fetchone()[0] == ""
        assert not con.execute("SELECT 1 FROM zt_daily_attributions WHERE code='600005' AND source_status='post_close'").fetchall()
    assert replay.run([FIRST, SECOND]).skipped_dates == [FIRST, SECOND]
    assert replay.run([FIRST], force=True).failed_dates == [FIRST]
    assert replay.calls == 8
    with db.get_connection(replay.market) as con:
        assert tuple(con.execute("SELECT notes, synced_at FROM daily_summary WHERE trade_date=?", (FIRST,)).fetchone()) == ("保留", "old")


@pytest.mark.parametrize("case", ["wrong_page", "wrong_seal", "duplicate_card", "wrong_day", "mixed",
                                  "partial", "empty", "duplicate", "conflict", "missing_bar", "ambiguous",
                                  "orphan", "unproved_suspension"])
def test_unverified_or_partly_saved_days_do_not_write(replay, case):
    replay.case = case
    if case in ("missing_bar", "ambiguous"):
        with get_history_connection(replay.history) as con:
            if case == "missing_bar":
                con.execute("DELETE FROM daily_bars WHERE trade_date=? AND code='600004'", [FIRST])
            else:
                con.execute("UPDATE daily_bars SET close=15 WHERE trade_date=? AND code='600004'", [TODAY])
    if case in ("orphan", "unproved_suspension"):
        with db.get_connection(replay.market) as con:
            day = FIRST if case == "orphan" else "20240304"
            con.execute("INSERT INTO zt_pool(trade_date, code, name) VALUES(?, '600009', '原记录')", (day,))
    result = replay.run([FIRST])
    assert result.failed_dates == [FIRST] and not result.synced_dates
    assert not db.list_synced_dates(replay.market)
    with db.get_connection(replay.market) as con:
        assert not con.execute("SELECT 1 FROM prev_zt_pool").fetchall()
        if case == "orphan":
            assert con.execute("SELECT name FROM zt_pool").fetchone()[0] == "原记录"


@pytest.mark.parametrize("day,stamp", [(TODAY, FIRST), (FIRST, SECOND), (FIRST, ""), (FIRST, "bad")])
def test_only_the_current_stamp_on_past_days_can_enter_recovery(replay, day, stamp):
    replay.stamp = stamp
    assert replay.run([day]).failed_dates == [day]
    assert not replay.calls


def test_correct_probe_does_not_authorize_wrong_or_short_detail():
    data = {"tc": 1, "qdate": TODAY, "pool": [{"c": "600001"}]}
    fetcher._check_receipt(TODAY, "zt_pool", {"data": data})
    fetcher._check_receipt(TODAY, "dt_pool", {"rc": 0, "data": None})
    for wrong in (None, dict(data, qdate=FIRST), dict(data, tc=2), dict(data, tc=2, pool=data["pool"] * 2)):
        with pytest.raises(historical_pools.EvidenceGap):
            fetcher._check_receipt(TODAY, "zt_pool", {"data": wrong})


def test_beijing_only_accepts_unadjusted_positive_volume_session(monkeypatch):
    def quote(session, url, params, **kwargs):
        assert params["param"].startswith("bj920001,day,") and params["param"].endswith(",")
        data = {"bj920001": dict(day=[["2024-03-05", "8", "9", "10", "8", "6"],
                                      ["2024-03-06", "9", "9", "9", "9", "0"]],
                                 qfqday=[["2024-03-06", "8", "8", "8", "8", "1"]])}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": data})
    monkeypatch.setattr(requests.Session, "get", quote)
    bars = historical_pools._beijing_closes("920001", pd.Timestamp(FIRST).date(), pd.Timestamp(SECOND).date(), True)
    assert list(bars) == [(FIRST, "920001", 9.0, 1)]


def test_missing_previous_market_day_cannot_jump_back_to_an_older_roster(replay):
    with get_history_connection(replay.history) as con:
        con.execute("DELETE FROM daily_bars WHERE trade_date=?", [FIRST])
    with db.get_connection(replay.market) as con:
        con.execute("INSERT INTO zt_pool(trade_date,code,name) VALUES(?, '600009', '原记录')", (FIRST,))
    assert replay.run([SECOND]).failed_dates == [SECOND]
    assert not db.list_synced_dates(replay.market)


def test_prior_index_day_survives_requested_window_filter(monkeypatch):
    bars = pd.DataFrame({"date": ["2024-03-01", "2024-03-04"], "close": [100, 101]})
    monkeypatch.setattr(fetcher, "_retry_call", lambda *a, **kw: (bars, None, False))
    quotes = fetcher.fetch_index_series("20240304", "20240304")
    assert list(quotes) == ["20240304"] and quotes["20240304"]["previous_trade_date"] == "20240301"


def test_auto_attribution_keeps_the_explicit_pair(replay, monkeypatch):
    calls = []
    monkeypatch.setattr(sync, "refresh_trade_round_trips", lambda **kw: calls.append(kw))
    monkeypatch.setattr(sync, "get_recent_trade_dates", lambda **kw: [FIRST])
    result = sync.sync_latest_n_days(db_path=replay.market, history_db_path=replay.history, bypass_proxy=True)
    assert result.synced_dates == [FIRST]
    assert calls == [dict(db_path=replay.market, history_db_path=replay.history)]
