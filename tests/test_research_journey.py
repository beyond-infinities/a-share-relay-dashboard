"""Exercise the public research workflow through the real loopback HTTP service.

These invented paths are counterexamples to a universal claim, not a return sample.
"""
from contextlib import closing
from datetime import datetime
import json
import sqlite3

import pandas as pd
import pytest

from scripts.experience_frontend import WORKSPACE, make_handler
from src.config import load_local_config
from src.history_store import upsert_daily_bars, upsert_stock_meta
from src.history_sync import annotate_bars_limit_and_lianban, rebuild_historical_emotion
from src.storage import availability
from tests.test_workbench_extension import serve


DAYS = pd.bdate_range("2024-01-08", periods=12).strftime("%Y%m%d").tolist()
MODEL = "relay_main_theme"
FILTERS = dict(min_emotion=0, max_emotion=100, min_lianban=2, max_lianban=2)
FAVORABLE, BLOCKED, ADVERSE = ("000001", "000002", "000003")
# Index in DAYS -> (open, close). High and low default to the endpoints. No new
# signal is allowed to change the comparison after the original two boards.
RALLY = [(10.1, 11.), (11.2, 12.10), (12.2, 13.31), (13.4, 14.64)]
PATHS = {
    FAVORABLE: dict(enumerate([*RALLY, (14.7, 15.)], start=1)),
    BLOCKED: dict(enumerate([*RALLY[:2], (13.31, 13.)], start=6)),
    ADVERSE: dict(enumerate([*RALLY, (13.18, 13.18), (12., 11.90)], start=6)),
}


def isolated_config(root, monkeypatch):
    config = root / "isolated.toml"
    config.write_text("[paths]\nrepo_root = " + json.dumps(root.as_posix()) + "\n", encoding="utf-8")
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(config))
    monkeypatch.setenv("ASHARE_DATA_DIR", str(root / "data"))
    cfg = load_local_config()
    assert cfg.config_loaded and cfg.config_file == config.resolve() and not cfg.webhook_url
    for path in (cfg.history_db_path, cfg.market_db_path, cfg.log_dir):
        assert path.resolve().is_relative_to(root.resolve()) and not path.exists()
    cfg.data_dir.mkdir()
    return cfg


def append_sessions(db, monkeypatch, sessions, *, highs=None):
    highs = highs or {}
    codes = list(PATHS)
    meta = pd.DataFrame(dict(code=codes, bs_code=["sz." + code for code in codes],
                             name=["样本甲", "样本乙", "样本丙"], industry="演示行业", board="MAIN", limit_pct=10.))
    for index in sessions:
        day = DAYS[index]
        observed = datetime.strptime(day + "1700", "%Y%m%d%H%M")
        monkeypatch.setattr(availability, "_now", lambda t=observed: t)
        upsert_stock_meta(meta, db, roster_date=day)
        rows = []
        # Compute labels on the prefix alone; submit only today's response.
        for code, path in PATHS.items():
            prev = 10.
            for i in range(index + 1):
                opening, close = path.get(i, (prev, prev))
                high = highs.get((code, i), max(opening, close))
                rows.append(dict(trade_date=DAYS[i], code=code, open=opening, high=high,
                                 low=min(opening, close), close=close, preclose=prev,
                                 pct_chg=round((close / prev - 1) * 100, 2), turnover=10.,
                                 amount=3e7 * (opening + close) / 2, volume=3e7, is_st=0, tradestatus=1))
                prev = close
        bars = annotate_bars_limit_and_lianban(pd.DataFrame(rows))
        upsert_daily_bars(bars[bars.trade_date == day], db)
    rebuild_historical_emotion(db)


def request(client, origin, action, args=None):
    url = WORKSPACE + action
    headers = {"X-Relay-Workspace": "1", "Origin": origin, "Content-Type": "application/json"}
    client.request("GET" if args is None else "POST", url, None if args is None else json.dumps(args), headers)
    response = client.getresponse()
    result = json.loads(response.read())
    assert response.status == 200, (action, response.status, result.get("error"))
    assert result["kind"] == action and result["schema_version"] == 1
    return result["data"]


def settings(start, end, keep):
    return dict(start_date=DAYS[start], end_date=DAYS[end], entry_mode="next_open", exit_mode="close",
                hold_days=1, max_positions=1, max_open_gap_pct=15., keep_holding_if_zt=keep)


def test_research_journey(tmp_path, monkeypatch):
    cfg = isolated_config(tmp_path, monkeypatch)
    db = cfg.history_db_path
    # End the first batch at the second signal. Its next auction does not exist yet.
    append_sessions(db, monkeypatch, range(8))
    assets = tmp_path / "empty-assets"
    assets.mkdir()
    handler = make_handler(cfg.market_db_path, db, asset_root=assets)
    with serve(handler) as (client, origin):
        client.timeout = 30

        def call(action, **args):
            return request(client, origin, action, args or None)

        catalog = call("strategies")
        assert catalog["enabled"] and not catalog["runs"] and not catalog["configured"]
        assert (catalog["days"], catalog["bars"], catalog["end"]) == (8, 24, DAYS[7])
        model = next(m for m in catalog["models"] if m["name"] == MODEL)
        params = {spec["name"]: spec["default"] for spec in model["specs"]}
        params.update(FILTERS)

        def probe(index):
            p = call("strategy-probe", name=MODEL, params=params, date=DAYS[index])
            assert p["day"] == DAYS[index] and p["evidence"]["grade"] == "supported"
            return p["rows"]

        def backtest(start, end, keep):
            config = settings(start, end, keep)
            r = call("strategy-backtest", name=MODEL, params=params, config=config)
            assert r["config"] == config and r["params"] == params
            assert r["evidence"]["counts"]["supported"] == end - start + 1
            assert "收盘退出按日终结果模拟，未验证收盘价成交" in r["research_basis"]
            return r

        def save(result):
            live = call("strategy-events", token=result["token"])
            assert live["total"] == result["event_count"] and live["recorded"]
            receipt = call("strategy-save", token=result["token"])
            row = receipt["runs"][0]
            assert receipt["run_id"] == row["run_id"] and row["event_count"] == live["total"]
            assert call("strategy-events", run_id=row["run_id"]) == live
            assert "payload" not in json.dumps(receipt)
            assert row["comparable"] and row["start_date"] == result["config"]["start_date"]
            return row["run_id"]

        def contrast(start, end, code, exit_day, held_pnl, held_return, skipped):
            base = backtest(start, end, False)
            base_id = save(base)
            held = backtest(start, end, True)
            held_id = save(held)
            assert base["evidence"] == held["evidence"]
            assert base["metrics"]["profit_factor"] == 99.0
            assert base["metric_display"]["profit_factor"] == "无亏损样本，无法计算"
            assert base["metric_display"]["win_rate"] == "100.0%（1/1）"
            assert base["metric_display"]["days"] == end - start + 1
            assert base["rows"][0]["exit_reference"] == 14.64
            assert base["rows"][0]["exit_slippage"] == 118.58
            assert base["skipped"] == held["skipped"] == skipped
            for result, day, pnl, ret in ((base, start + 2, 19422.15, 19.42), (held, exit_day, held_pnl, held_return)):
                trade, = result["rows"]
                assert (trade["code"], trade["signal_date"], trade["entry_date"]) == (code, DAYS[start], DAYS[start + 1])
                assert (trade["entry_price"], trade["shares"]) == (12.212, 8100)
                assert (trade["entry_reference"], trade["entry_slippage"]) == (12.20, 98.82)
                assert (trade["exit_date"], trade["net_pnl"]) == (DAYS[day], pnl)
                assert result["metrics"]["total_return_pct"] == ret
            diff = call("strategy-compare", before=base_id, after=held_id)
            assert not diff["same"] and diff["first_date"] == DAYS[start + 2]
            review = diff["review"]
            assert review["input_date"] is review["candidate_date"] is None
            first = review["decision"]
            assert (first["date"], first["phase"], first["code"], first["signal_date"]) == (
                DAYS[start + 2], "收盘模拟", code, DAYS[start])
            assert first["before"]["action"] == "sell" and not first["before"]["later"]
            assert first["after"]["action"] == "keep" and first["count"] == 1
            assert first["after"]["later"][-1]["date"] == DAYS[exit_day]
            assert first["after"]["later"][-1]["action"] == "sell"
            assert review["questions"] and "长期" in "".join(review["limits"])
            reverse = call("strategy-compare", before=held_id, after=base_id)["review"]
            assert reverse["decision"]["before"] == first["after"] and reverse["finding"] == review["finding"]
            if held_pnl < 0:
                blocked, _ = first["after"]["later"]
                assert blocked["date"] == DAYS[10] and "一字跌停" in blocked["detail"]
                assert "-22.15 个百分点" in review["account"] and "+22.15 个百分点" in reverse["account"]
                assert "单笔模拟反例" in review["finding"]
                assert "-22,154.07 元" in review["finding"]
            else:
                assert "+2.91 个百分点" in review["account"] and "一笔不能证明" in review["finding"]
            assert {g["label"] for g in diff["groups"]} == {"模拟买卖与跳过", "资金与持仓估值"}
            assert any(c["label"] == "涨停续持" for c in diff["changes"])
            assert any(c.get("derived") and "年化" in c["label"] for c in diff["changes"])
            if held_pnl < 0:
                assert held["metric_display"]["profit_factor"] == "0.00"
                assert any(c["label"] == "盈利因子" and c["before"] == "无亏损样本，无法计算"
                           and c["after"] == "0.00" for c in diff["changes"])
            return held, held_id

        assert [r["code"] for r in probe(2)] == [FAVORABLE]
        positive, old_id = contrast(2, 5, FAVORABLE, 5, 22332.90, 22.33, 0)
        initial = probe(7)
        assert [r["code"] for r in initial] == [BLOCKED, ADVERSE]
        signal_only = backtest(7, 7, True)
        assert signal_only["skipped"] == 0 and not signal_only["rows"]
        first_log = call("strategy-events", token=signal_only["token"])
        assert [r["action"] for r in first_log["rows"]] == ["进入候选"] * 2 + ["等待开盘"] * 2

        # Add the eligible buy, first possible exit and a locked limit-down day.
        append_sessions(db, monkeypatch, range(8, 11))
        assert probe(7) == initial
        pending = backtest(7, 10, True)
        assert pending["skipped"] == 1 and pending["metrics"]["trade_count"] == 0
        assert pending["metrics"]["total_return_pct"] == 7.81 and not pending["rows"]
        assert pending["metric_display"]["win_rate"] == pending["metric_display"]["profit_factor"] == "暂无平仓样本"
        assert "期末持仓 1 只" in pending["execution_note"]
        pending_id = save(pending)
        blocked = call("strategy-events", run_id=pending_id, code=BLOCKED, day=DAYS[8])
        assert blocked["total"] == 1 and blocked["rows"][0]["action"] == "计入跳过"
        assert "涨停开盘" in blocked["rows"][0]["detail"] and "13.31" in blocked["rows"][0]["detail"]
        still_open = call("strategy-events", run_id=pending_id, code=ADVERSE, day=DAYS[10])
        assert [r["action"] for r in still_open["rows"]] == ["退出受阻", "持仓估值", "期末持仓"]

        append_sessions(db, monkeypatch, [11])
        assert probe(7) == initial
        negative, last_id = contrast(7, 11, ADVERSE, 11, -2731.92, -2.73, 1)
        assert call("strategy-events", run_id=pending_id, code=ADVERSE, day=DAYS[10]) == still_open
        journey = call("strategy-events", run_id=last_id, code=ADVERSE)
        assert [r["action"] for r in journey["rows"]] == [
            "进入候选", "模拟买入", "未到期", "持仓估值", "涨停续持", "持仓估值", "退出受阻", "持仓估值", "模拟卖出"]
        assert all(r["signal_date"] == DAYS[7] for r in journey["rows"])
        assert "一字跌停" in journey["rows"][6]["detail"]
        assert negative["curve"][:-1] == pending["curve"]
        assert negative["rows"][0]["holding_days"] == 3
        # Both successes and failures must survive saving and replaying. No implied save.
        for run_id, original in ((old_id, positive), (pending_id, pending), (last_id, negative)):
            replay = call("strategy-backtest", run_id=run_id)
            assert call("strategy-events", token=replay["token"]) == call("strategy-events", run_id=run_id)
            comparison = replay["comparison"]
            assert comparison["same"] and not comparison["changes"] and not comparison["groups"]
            assert comparison["first_date"] is None
            assert comparison["review"]["decision"] is None and "未发现操作" in comparison["review"]["status"]
            for field in ("rows", "curve", "metrics", "params", "config", "evidence", "skipped",
                          "research_basis", "execution_note", "metric_display"):
                assert replay[field] == original[field]
        records = call("strategies")["runs"]
        assert len(records) == len({r["run_id"] for r in records}) == 5
        assert next(r for r in records if r["run_id"] == pending_id)["open_positions"] == 1
        for key, original in ((old_id, positive), (pending_id, pending), (last_id, negative)):
            assert next(r for r in records if r["run_id"] == key)["metric_display"] == original["metric_display"]
    with closing(sqlite3.connect(cfg.market_db_path.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT count(*), sum(notified) FROM strategy_signals").fetchone() == (3, 0)


@pytest.mark.parametrize("code, index, opening, high", [
    (BLOCKED, 8, 13.30, 13.30),
    (BLOCKED, 8, 13.30, 13.31),
    (ADVERSE, 10, 13.20, 13.20),
])
def test_failure_mechanism(tmp_path, monkeypatch, code, index, opening, high):
    # Separate stores, never edit the original runs. With the same opening,
    # touching the upper limit later must not invalidate the opening buy.
    cfg = isolated_config(tmp_path, monkeypatch)
    monkeypatch.setitem(PATHS[code], index, (opening, PATHS[code][index][1]))
    append_sessions(cfg.history_db_path, monkeypatch, range(12), highs={(code, index): high})
    assets = tmp_path / "empty-assets"
    assets.mkdir()
    with serve(make_handler(cfg.market_db_path, cfg.history_db_path, asset_root=assets)) as (client, origin):
        client.timeout = 30
        catalog = request(client, origin, "strategies")
        model = next(m for m in catalog["models"] if m["name"] == MODEL)
        params = {spec["name"]: spec["default"] for spec in model["specs"]}
        params.update(FILTERS)
        body = dict(name=MODEL, params=params)
        p = request(client, origin, "strategy-probe", dict(body, date=DAYS[7]))
        assert [r["code"] for r in p["rows"]] == [BLOCKED, ADVERSE]
        result = request(client, origin, "strategy-backtest", dict(body, config=settings(7, 11, True)))
        trade, = result["rows"]
        assert trade["code"] == code and trade["entry_date"] == DAYS[8]
        if code == BLOCKED:
            assert result["skipped"] == 0 and trade["exit_date"] == DAYS[9]
            assert (trade["entry_price"], trade["shares"]) == (13.313, 7500)
            assert (trade["entry_reference"], trade["entry_slippage"]) == (13.30, 99.75)
        else:
            assert result["skipped"] == 1 and trade["exit_date"] == DAYS[10]
            assert trade["net_pnl"] == 7617.43 and result["metrics"]["total_return_pct"] == 7.62
            assert (trade["exit_reference"], trade["exit_slippage"]) == (13.18, 106.76)
