from dataclasses import replace
from pathlib import Path
import runpy
import sqlite3
from contextlib import closing

import pytest

from src.config import load_local_config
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


def test_backtest_validation_and_saved_result_is_server_bound(api):
    args = dict(name=MODEL, params=PARAMS, config=OPTIONS)
    with pytest.raises(WorkspaceError):
        api.request("strategy-backtest", dict(args, config=dict(OPTIONS, hold_days=True)))
    first = api.request("strategy-backtest", args)["data"]
    assert first["curve"] and first["rows"] and not api.market.exists()
    second = api.request("strategy-backtest", args)["data"]
    with pytest.raises(WorkspaceError):
        api.request("strategy-save", {"token": first["token"]})
    runs = api.request("strategy-save", {"token": second["token"]})["data"]["runs"]
    assert len(runs) == 1 and runs[0]["trade_count"] == len(first["rows"])
    with pytest.raises(WorkspaceError):
        api.request("strategy-save", {"token": second["token"]})


def test_probe_rejects_missing_day_and_stale_notification(api, monkeypatch):
    args = dict(name=MODEL, params=PARAMS, date="20261012")
    result = api.request("strategy-probe",args)["data"]
    assert result["day"] == args["date"] and result["rows"]
    with pytest.raises(WorkspaceError):
        api.request("strategy-probe", dict(args,date="20261011"))
    sent = []
    def fake(*a, **kwargs):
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
    with lab.get_history_connection(api.history) as conn:
        conn.execute(query + " WHERE trade_date='20261012'")
    with pytest.raises(WorkspaceError):
        api.request("strategy-probe", args)
    with closing(sqlite3.connect(api.market)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM strategy_signals").fetchone()[0] == len(data["rows"])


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
