import json
import sqlite3

import pytest

from src.experience_study import load_study
from src.topic_study import exposures

DAY, NEXT = "20240105", "20240108"
AT = "2024-01-05 15:38:00"
LATE = "2024-01-08 08:00:00"


def evidence(code, topic, **kwargs):
    return {**dict(code=code, topic=topic, trade_date=DAY, evidence_time=AT, updated_at=AT,
                   source_name="样例", source_status="available", correction_history_json="[]"), **kwargs}


def test_exclude_self_equal_peer_sets_and_late_changes():
    pool = [dict(code=str(i), lianban_count=1, float_mv=1) for i in range(1, 5)]
    records = [evidence(i, t) for i in "12" for t in ("甲", "甲", "乙")]
    records += [evidence("1", "独有"), evidence("3", "独有", updated_at=LATE),
                evidence("3", "甲", source_time=LATE), evidence("3", "乙", corrected_at=AT),
                evidence("3", "乙", evidence_time=LATE), evidence("4", "无同伴")]
    rows = exposures(DAY, pool, records)
    assert [r["count"] for r in rows] == [1, 1, None, 0]
    assert rows[0]["support"] == [{"labels": ["乙", "甲"], "peers": ["2"]}]


@pytest.fixture
def market(tmp_path):
    path = tmp_path / "market.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
        create table daily_summary(trade_date, zt_count, prev_zt_count, synced_at, notes);
        insert into daily_summary values ('20240105',4,0,'2024-01-05 15:40:00','private'),
                                         ('20240108',2,4,'2024-01-08 15:40:00','');
        create table zt_pool(trade_date,code,lianban_count,float_mv);
        insert into zt_pool values ('20240105','600001',2,100),('20240105','600002',2,114),
                                   ('20240105','600003',2,110),('20240105','600004',3,101);
        insert into zt_pool values ('20240108','600001',3,100), ('20240108','600005',1,200);
        create table zt_daily_attributions(trade_date,code,topic,source_name,source_status,source_time,
                         evidence_time,updated_at,corrected_at,correction_history_json,user_correction);
        create table prev_zt_pool(trade_date,code,yesterday_lianban,amount,today_promoted,today_lianban,turnover_rate);
        insert into prev_zt_pool values ('20240108','600001',2,1000,1,3,16),('20240108','600002',2,0,0,0,0),
                                        ('20240108','600003',2,1000,0,0,8),('20240108','600004',4,1000,0,0,3);
        """)
        db.executemany("insert into zt_daily_attributions values (?,?,?,?,?,?,?,?,?,?,?)",
                       [(DAY, "60000" + i, topic, "样例", "post_close", "20240105 盘后", AT, AT, "", "[]", "")
                        for i, topic in zip("11234", "甲乙甲乙甲")])
    return path


def test_matched_pairs_are_selected_before_next_session(market):
    prior = load_study(DAY, "paired", "", market)
    assert prior["pairs"] == [["600001", "600003"]] and prior["next"] == NEXT
    assert all(r["promoted"] is None for r in prior["rows"])
    after = load_study(DAY, "paired", NEXT, market)
    assert after["pairs"] == prior["pairs"]
    assert [(r["known"], r["promoted"], r["turnover"]) for r in after["groups"]] == [(1, 1, 16), (1, 0, 8)]
    assert "private" not in json.dumps(after)
    plain = load_study(DAY, "groups", NEXT, market)
    assert [r["promoted"] for r in plain["rows"]] == [1, None, 0, None]
    assert not plain["pairs"] and "turnover" not in json.dumps(plain)


@pytest.mark.parametrize("time", ["20240108 盘后", "20240105 盘前", "20240105 未知"])
def test_source_marker_requires_same_day(market, time):
    with sqlite3.connect(market) as db:
        db.execute("update zt_daily_attributions set source_time=?", (time,))
    assert load_study(DAY, "groups", "", market)["missing"] == 4


def test_missing_or_contradictory_limit_up_pool_does_not_remove_turnover(market):
    with sqlite3.connect(market) as db:
        db.execute("delete from zt_pool where trade_date=?", (NEXT,))
    groups = load_study(DAY, "paired", NEXT, market)["groups"]
    assert all(g["known"] == 0 and g["measured"] == 1 for g in groups)
    with sqlite3.connect(market) as db:
        db.execute("insert into zt_pool values ('20240108','600001',3,100),('20240108','600003',3,110)")
    rows = load_study(DAY, "groups", NEXT, market)["rows"]
    assert rows[0]["promoted"] == 1 and rows[2]["promoted"] is None and "turnover" not in rows[2]


def test_missing_outcome_does_not_become_failure(market):
    with sqlite3.connect(market) as db:
        db.execute("update prev_zt_pool set amount=null where code='600003'")
    paired = load_study(DAY, "paired", NEXT, market)
    assert all(g["known"] == g["measured"] == 0 and g["turnover"] is None for g in paired["groups"])
    assert load_study(DAY, "groups", "20240109", market)["status"] == "changed"
    with pytest.raises(ValueError):
        load_study(DAY, "groups", DAY, market)
    with pytest.raises(ValueError):
        load_study(DAY, "", "", market)


def test_unauditable_snapshots_and_missing_table(market):
    with sqlite3.connect(market) as db:
        db.execute("update daily_summary set synced_at=? where trade_date=?", (LATE, DAY))
    assert load_study(DAY, "groups", "", market)["status"] == "unverified"
    with sqlite3.connect(market) as db:
        db.execute("update daily_summary set synced_at=?, zt_count=5 where trade_date=?", (AT, DAY))
    assert load_study(DAY, "groups", "", market)["status"] == "unverified"
    assert load_study(DAY, "groups", "", market.parent / "absent")["status"] == "unavailable"
