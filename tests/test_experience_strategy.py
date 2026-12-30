from dataclasses import replace
import json
from pathlib import Path
import runpy
import sqlite3
from contextlib import closing

import pytest

from src.config import load_local_config
from src.history_store import get_history_connection
from src.strategies import STRATEGY_REGISTRY
from src import experience_strategy as lab
from src.experience_workspace import Workspace, WorkspaceError

MODEL = "relay_main_theme"
PARAMS = dict(STRATEGY_REGISTRY[MODEL].default_params(), min_emotion=0, max_emotion=100)
OPTIONS = dict(start_date="20261009", end_date="20261015", hold_days=1, max_positions=2,
               entry_mode="next_open", exit_mode="close", max_open_gap_pct=7.5, keep_holding_if_zt=True)


@pytest.fixture()
def api(tmp_path, monkeypatch):
    cfg = replace(load_local_config(), data_dir=tmp_path, log_dir=tmp_path / "logs", webhook_url="",
                  market_db_path=tmp_path / "market.db", history_db_path=tmp_path / "history.duckdb")
    api = Workspace(cfg.market_db_path, cfg.history_db_path, cfg)
    initial = api.request("strategies", {})["data"]
    assert not initial["enabled"] and not api.market.exists() and not api.history.exists()
    runpy.run_path(str(Path(__file__).with_name("test_strategy.py")))["_seed_mini_duckdb"](api.history)
    # Tiny fixtures cannot meet the full-market coverage check.
    monkeypatch.setattr(lab, "_limits", lambda api: dict(enabled=True, start="20261009", end="20261015"))
    return api


@pytest.mark.parametrize("failure", ["table", "replay", "encoding"])
def test_failed_report_preserves_previous_result_and_token(api, monkeypatch, failure):
    args = dict(name=MODEL, params=PARAMS, config=OPTIONS)
    if failure == "replay":
        seed = api.request("strategy-backtest", args)["data"]
        saved = api.request("strategy-save", {"token": seed["token"]})["data"]
        args = dict(run_id=saved["run_id"])
    good = api.request("strategy-backtest", args)["data"]
    current = dict(token=good["token"])
    events = api.request("strategy-events", current)

    def fail(*a, **kw):
        raise OSError("history busy")

    with monkeypatch.context() as patch:
        if failure == "encoding":
            patch.setattr(lab.research_runs, "metric_display", lambda _: {"bad": float("nan")})
        else:
            patch.setattr(lab, "load_strategy_tags", fail)
        with pytest.raises(ValueError if failure == "encoding" else OSError):
            api.request("strategy-backtest", args)

    assert api.request("strategy-events", current) == events
    assert api.request("strategy-save", current)["data"]["saved"]
    with pytest.raises(WorkspaceError) as old:
        api.request("strategy-save", current)
    assert old.value.code == "changed"


def test_saved_report_survives_catalog_read_failure(api, monkeypatch):
    args = dict(name=MODEL, params=PARAMS, config=OPTIONS)
    token = api.request("strategy-backtest", args)["data"]["token"]

    def fail(_):
        raise sqlite3.OperationalError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(lab, "_runs", fail)
        receipt = api.request("strategy-save", dict(token=token))["data"]
    assert receipt["saved"] and receipt["runs"] == [] and receipt["catalog_available"] is False
    with pytest.raises(WorkspaceError) as stale:
        api.request("strategy-save", dict(token=token))
    assert stale.value.code == "changed"
    saved, = lab._runs(api.market)
    assert saved["run_id"] == receipt["run_id"]
    assert api.request("strategy-events", dict(run_id=receipt["run_id"]))["data"]["recorded"]


def test_invalid_probe_response_does_not_replace_signals_or_preview(api, monkeypatch):
    args = dict(name=MODEL, params=PARAMS, date="20261012")
    first = api.request("strategy-probe", args)["data"]
    current = api.last_probe
    assert current[0] == first["token"]
    day, market, rows = lab.run_eod_probe(STRATEGY_REGISTRY[MODEL], PARAMS, args["date"],
                                          top_n=15, history_db_path=api.history)
    market["evidence"] = {"bad": float("nan")}
    monkeypatch.setattr(lab, "run_eod_probe", lambda *a, **kw: (day, market, rows))
    monkeypatch.setattr(lab, "store_probe", lambda *a, **kw: pytest.fail("unexpected store"))
    with pytest.raises(ValueError):
        api.request("strategy-probe", args)
    assert api.last_probe == current


def test_backtest_validation_and_saved_result_is_server_bound(api):
    args = dict(name=MODEL, params=PARAMS, config=OPTIONS)
    with pytest.raises(WorkspaceError):
        api.request("strategy-backtest", dict(args, config=dict(OPTIONS, hold_days=True)))
    first = api.request("strategy-backtest", args)["data"]
    assert first["curve"] and first["rows"] and not api.market.exists()
    second = api.request("strategy-backtest", args)["data"]
    with get_history_connection(api.history) as conn:
        conn.execute("DELETE FROM hist_industry_daily")
    with pytest.raises(WorkspaceError):
        api.request("strategy-save", {"token": first["token"]})
    runs = api.request("strategy-save", {"token": second["token"]})["data"]["runs"]
    assert len(runs) == 1 and runs[0]["trade_count"] == len(first["rows"])
    assert runs[0]["metric_display"] == first["metric_display"] == second["metric_display"]
    saved = json.loads(runs[0]["params_json"])
    assert saved["engine_version"] == first["engine_version"] == "eod-v3"
    assert saved["research_basis"] == first["research_basis"] and "待核" in first["research_basis"]
    assert saved["evidence"] == second["evidence"] == first["evidence"]
    assert runs[0]["evidence_label"] == "近似重建"
    assert api.request("strategy-backtest", args)["data"]["evidence"]["grade"] == "insufficient"
    with closing(sqlite3.connect(api.market)) as conn:
        conn.execute("UPDATE strategy_runs SET params_json='{}'")
        conn.commit()
    legacy = api.request("strategies", {})["data"]["runs"][0]
    assert legacy["evidence_label"] == "未分级"
    assert legacy["profit_factor"] == first["metrics"]["profit_factor"]
    assert legacy["metric_display"]["profit_factor"] == "样本待核"
    assert saved["slippage_bps"] == 10 and saved["exit_mode"] == "close"
    with pytest.raises(WorkspaceError):
        api.request("strategy-save", {"token": second["token"]})


def test_compare_and_replay_are_bound_to_saved_records(api, monkeypatch):
    args = dict(name=MODEL, params=PARAMS, config=OPTIONS)
    first = api.request("strategy-backtest", args)["data"]
    with get_history_connection(api.history) as conn:
        conn.execute("UPDATE daily_bars SET open=12.5 WHERE trade_date='20261013' AND code='000001'")
    saved = api.request("strategy-save", dict(token=first["token"]))["data"]["runs"][0]
    assert saved["comparable"] and "期末持仓" in first["execution_note"]
    rerun = api.request("strategy-backtest", dict(run_id=saved["run_id"]))["data"]
    assert rerun["config"] == OPTIONS and rerun["params"] == PARAMS
    assert rerun["comparison"]["first_date"] == "20261013"
    assert rerun["comparison"]["review"]["input_date"] == "20261013"
    with pytest.raises(WorkspaceError):
        api.request("strategy-backtest", dict(args, run_id=saved["run_id"]))
    newer, older = api.request("strategy-save", dict(token=rerun["token"]))["data"]["runs"]
    assert older["run_id"] == saved["run_id"] != newer["run_id"]
    with closing(sqlite3.connect(api.market)) as conn:
        conn.execute("UPDATE strategy_runs SET created_at='2026-10-30 14:00:00'")
        conn.commit()
    assert [r["run_id"] for r in api.request("strategies", {})["data"]["runs"]] == [newer["run_id"], older["run_id"]]
    pair = dict(before=older["run_id"], after=newer["run_id"])
    monkeypatch.setattr(lab, "run_backtest", lambda *a, **k: pytest.fail("unexpected replay"))
    assert "strategy-compare" not in api.writes
    assert api.request("strategy-compare", pair)["data"] == rerun["comparison"]
    for key in ("missing", None, [], pair["before"]):
        with pytest.raises(WorkspaceError):
            api.request("strategy-compare", dict(pair, after=key))
    with closing(sqlite3.connect(api.market)) as conn:
        conn.execute("UPDATE strategy_runs SET equity_curve_json='[]' WHERE run_id=?", [pair["before"]])
        conn.commit()
    for action, body in (("strategy-backtest", dict(run_id=pair["before"])), ("strategy-compare", pair)):
        with pytest.raises(WorkspaceError) as error:
            api.request(action, body)
        assert error.value.status == 409 and error.value.code == "invalid_archive"
    catalog = api.request("strategies", {})["data"]["runs"]
    assert [r["comparable"] for r in catalog] == [True, False]
    for record in catalog:
        params = json.loads(record["params_json"])
        assert "replay" not in params and "equity_curve_json" not in record and "hold_days" in params
    with closing(sqlite3.connect(api.market)) as conn:
        assert all("replay" in json.loads(raw) for raw, in conn.execute("SELECT params_json FROM strategy_runs"))


def test_damaged_parameter_isolation_during_save(api):
    args = dict(name=MODEL, params=PARAMS, config=OPTIONS)

    def save():
        result = api.request("strategy-backtest", args)["data"]
        return api.request("strategy-save", dict(token=result["token"]))["data"]

    first = save()["run_id"]
    with closing(sqlite3.connect(api.market)) as conn:
        raw, = conn.execute("SELECT params_json FROM strategy_runs").fetchone()
        obj = json.loads(raw)
        obj["rep1ay"] = obj.pop("replay")
        obj["evidence"]["days"][0]["extra"] = obj["rep1ay"]["events"]
        conn.execute("UPDATE strategy_runs SET params_json=?", [json.dumps(obj)])
        conn.commit()
        record = api.request("strategies", {})["data"]["runs"][0]
        assert not record["comparable"] and "payload" not in record["params_json"]
        conn.execute("UPDATE strategy_runs SET params_json=?", [json.dumps({"research_basis": chr(0xd800)})])
        conn.commit()
        receipt = save()
        json.dumps(receipt, ensure_ascii=False).encode("utf-8")
        new, damaged = receipt["runs"]
        assert damaged["run_id"] == first and damaged["params_json"] == "{}"
        assert new["comparable"] and new["run_id"] == receipt["run_id"]
        assert conn.execute("SELECT count(*) FROM strategy_runs").fetchone()[0] == 2


def test_events_bound_to_current_result_or_explicit_archive_only(api, monkeypatch):
    args = dict(name=MODEL, params=PARAMS, config=OPTIONS)
    assert "strategy-events" not in api.writes

    def events(**query):
        return api.request("strategy-events", query)["data"]

    current = api.request("strategy-backtest", args)["data"]
    token = current["token"]
    initial = events(token=token)
    assert initial["total"] == current["event_count"] > 0
    assert not api.market.exists()
    assert events(token=token, day="20261010")["rows"] == []
    for extra in ({"offset": False}, {"offset": -80}, {"offset": 1}, {"unexpected": 1},
                  {"code": "ABC"}, {"day": "20261301"}, {"run_id": "stale"}):
        with pytest.raises(WorkspaceError) as error:
            events(token=token, **extra)
        assert error.value.code == "invalid"
    next_run = api.request("strategy-backtest", args)["data"]
    with pytest.raises(WorkspaceError) as error:
        events(token=token)
    assert error.value.code == "changed"
    receipt = api.request("strategy-save", {"token": next_run["token"]})["data"]
    key = receipt["run_id"]
    with pytest.raises(WorkspaceError):
        events(token=next_run["token"])
    monkeypatch.setattr(lab, "_limits", lambda *_: pytest.fail("must not check current coverage"))
    monkeypatch.setattr(lab, "run_backtest", lambda *_: pytest.fail("must not recalculate"))
    original = api.market.read_bytes()
    assert events(run_id=key) == initial
    assert original == api.market.read_bytes()
    with closing(sqlite3.connect(api.market)) as conn:
        raw, = conn.execute("SELECT params_json FROM strategy_runs").fetchone()
        data = json.loads(raw)
        trace = data.pop("replay")
        payload = trace.pop("events")
        trace.pop("id")
        trace["version"] = 2
        legacy = dict(trace, id=lab.research_runs._digest([data, trace]))
        conn.execute("UPDATE strategy_runs SET params_json=?", [json.dumps(dict(data, replay=legacy))])
        conn.commit()
        assert events(run_id=key) == {"recorded": False}
        # Altered payload and original stamp must never show partial records.
        changed = json.loads(raw)
        changed["replay"]["events"]["payload"] = payload["payload"][:-4]
        conn.execute("UPDATE strategy_runs SET params_json=?", [json.dumps(changed)])
        conn.commit()
        with pytest.raises(WorkspaceError) as error:
            events(run_id=key)
        assert error.value.code == "invalid_archive"
        conn.execute("UPDATE strategy_runs SET params_json=?, created_at='2000-01-01'", [raw])
        for i in range(20):
            conn.execute("""INSERT INTO strategy_runs (run_id,strategy_name,start_date,end_date,created_at)
                            VALUES (?, 'test', '20261009', '20261015', '2026-10-30')""", [str(i)])
        conn.commit()
        with pytest.raises(WorkspaceError) as error:
            events(run_id=key)
        assert error.value.code == "changed"


def test_probe_rejects_missing_day_and_stale_notification(api, monkeypatch):
    args = dict(name=MODEL, params=PARAMS, date="20261012")
    result = api.request("strategy-probe",args)["data"]
    assert result["day"] == args["date"] and result["rows"]
    assert result["evidence"]["label"] == "近似重建" and "近似重建" in result["preview"]
    with pytest.raises(WorkspaceError) as exc:
        api.request("strategy-probe", dict(args,date="20261011"))
    assert exc.value.status == 409 and "证据不足" in exc.value.evidence_note
    sent = []
    def fake(*a, **kwargs):
        assert kwargs["markdown_body"] == result["preview"]
        sent.append(1)
        return False, "secret"
    monkeypatch.setattr(lab, "send_webhook_notification", fake)
    notice = dict(token=result["token"], confirm=True, url="https://open.feishu.cn/sample")
    assert api.request("strategy-send", notice)["data"] == dict(sent=False, marked=False)
    with pytest.raises(WorkspaceError):
        api.request("strategy-send", notice)
    assert sent == [1]
    current = api.request("strategy-probe",args)["data"]
    with closing(sqlite3.connect(api.market)) as conn:
        conn.execute("UPDATE strategy_signals SET score=999")
        conn.commit()
    with pytest.raises(WorkspaceError):
        api.request("strategy-send", dict(notice, token=current["token"]))
    assert sent == [1]


@pytest.mark.parametrize("query", ["DELETE FROM hist_industry_daily", "UPDATE hist_industry_daily SET industry='其他'"])
def test_missing_ranks_do_not_replace_signals(api, query):
    args = dict(name=MODEL, params=PARAMS, date="20261012")
    data = api.request("strategy-probe", args)["data"]
    assert data["market"]["zt_count"] == 2 and data["rows"][0]["industry"] == "半导体"
    signals = "SELECT * FROM strategy_signals ORDER BY code"
    with closing(sqlite3.connect(api.market)) as conn:
        before = conn.execute(signals).fetchall()
        assert len(before) == len(data["rows"]) > 0
    with get_history_connection(api.history) as conn:
        conn.execute(query + " WHERE trade_date='20261012'")
    with pytest.raises(WorkspaceError) as exc:
        api.request("strategy-probe", args)
    assert exc.value.status == 409 and "行业排名" in exc.value.evidence_note
    assert "证据不足" in exc.value.evidence_note
    with closing(sqlite3.connect(api.market)) as conn:
        assert conn.execute(signals).fetchall() == before


@pytest.mark.parametrize("sql", [
    "DELETE FROM daily_bars WHERE code='000001' AND trade_date='20261012'",
    "UPDATE daily_bars SET turnover=NULL WHERE trade_date='20261012'",
])
def test_missing_bar_cannot_replace_probed_signals(api, sql):
    args = dict(name=MODEL, params=PARAMS, date="20261012")
    data = api.request("strategy-probe", args)["data"]
    with get_history_connection(api.history) as conn:
        conn.execute(sql)
    with pytest.raises(WorkspaceError) as exc:
        api.request("strategy-probe", args)
    assert exc.value.status == 409 and "证据不足" in exc.value.evidence_note
    assert api.last_probe[0] == data["token"]  # no new notification token
    with closing(sqlite3.connect(api.market)) as conn:
        assert conn.execute("SELECT count(*) FROM strategy_signals").fetchone()[0] == len(data["rows"]) == 2


def test_missing_pullback_bar_preserves_cache_even_if_limit_counts_match(api):
    model = STRATEGY_REGISTRY["first_yin_pullback"]
    params = dict(model.default_params(), min_emotion=0, min_amount_yi=1.5)
    args = dict(name=model.name, params=params, date="20261014")
    assert [r["code"] for r in api.request("strategy-probe", args)["data"]["rows"]] == ["000002"]
    with get_history_connection(api.history) as conn:
        conn.execute("DELETE FROM daily_bars WHERE code='000002' AND trade_date='20261014'")
    with pytest.raises(WorkspaceError):
        api.request("strategy-probe", args)
    with closing(sqlite3.connect(api.market)) as conn:
        assert conn.execute("SELECT code FROM strategy_signals").fetchall() == [("000002",)]


def test_send_does_not_replace_more_recent_evidence(api, monkeypatch):
    result = api.request("strategy-probe", dict(name=MODEL, params=PARAMS, date="20261012"))["data"]
    assert result["research_basis"] in result["preview"] and "待核" in result["preview"]

    def send(*args, **kwargs):
        with closing(sqlite3.connect(api.market)) as conn:
            conn.execute("UPDATE strategy_signals SET score=999")
            conn.commit()
        return True, ""

    monkeypatch.setattr(lab, "send_webhook_notification", send)
    notice = dict(token=result["token"], confirm=True, url="https://open.feishu.cn/sample")
    assert api.request("strategy-send", notice)["data"] == dict(sent=True, marked=False)
    with closing(sqlite3.connect(api.market)) as conn:
        assert conn.execute("SELECT DISTINCT score, notified FROM strategy_signals").fetchall() == [(999, 0)]


def test_robot_rejected_http_success(api, monkeypatch):
    from types import SimpleNamespace
    from src import notifier
    token = api.request("strategy-probe", dict(name=MODEL, params=PARAMS, date="20261012"))["data"]["token"]
    monkeypatch.setattr(notifier.requests, "post", lambda *a, **kw:
                        SimpleNamespace(status_code=200, json=lambda: {"errcode": 40014}))
    args = dict(token=token, confirm=True, url="https://qyapi.weixin.qq.com/sample")
    assert not api.request("strategy-send", args)["data"]["sent"]
    with closing(sqlite3.connect(api.market)) as conn:
        assert not conn.execute("SELECT 1 FROM strategy_signals WHERE notified=1").fetchone()
