"""Headless UI smoke tests rendering ALL 11 workspace sub-views + KPI header + K-line viewer.

Runs every real `ui/tab_*.py` render function against BOTH:
1. A brand-new empty temporary SQLite + DuckDB (verifies new-user cold start never crashes).
2. A fully populated temporary SQLite + DuckDB (verifies every chart, table, and column mapping executes cleanly).

Bypasses Windows sandbox `AppTest` socketpair hangs (PITFALL #16) while strictly guaranteeing
zero writes or reads against the user's real `data/market.db` or `data/history.duckdb`.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import functools
import inspect
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from src.config import LocalConfig
from src.db import DEFAULT_DB_PATH, init_db, load_daily_summaries, load_day_data, record_usage_event
from src.history_store import DEFAULT_HISTORY_DB_PATH, init_history_db
from src.job_logger import JobLogRecord, capture_db_state_snapshot, persist_job_log, record_standalone_job_log
from src.pipeline import PipelineReport
from src.sync_jobs import SyncJobManager
from tests.test_golden_regression import _seed_golden_market
import ui.common as ui_common
import ui.components.readiness_banner as ui_comp_readiness
import ui.components.sync_actions as ui_comp_sync
import ui.components.tables as ui_comp_tables
import ui.stock_viewer as ui_stock_viewer
import ui.tab_anomaly as ui_tab_anomaly
import ui.tab_dragon as ui_tab_dragon
import ui.tab_emotion as ui_tab_emotion
import ui.tab_journal as ui_tab_journal
import ui.tab_market as ui_tab_market
import ui.tab_relay as ui_tab_relay
import ui.tab_strategy as ui_tab_strategy
import ui.tab_sync as ui_tab_sync
import ui.tab_theme as ui_tab_theme
import ui.tab_trades as ui_tab_trades


class _DummyColumnConfig:
    def __getattr__(self, name: str):
        return lambda *args, **kwargs: {"type": name, "args": args, "kwargs": kwargs}


class _DummyStreamlit:
    """Minimal faithful Streamlit stub recording rendered charts, dataframes, and notices."""

    def __init__(self) -> None:
        self.session_state: dict[str, Any] = {}
        self.column_config = _DummyColumnConfig()
        self.sidebar = self
        self.figures: list[Any] = []
        self.dataframes: list[Any] = []
        self.messages: list[tuple[str, str]] = []
        self.expanders: list[tuple[str, bool]] = []
        self.buttons: list[dict[str, Any]] = []
        self.button_callbacks: dict[str, functools.partial] = {}
        self.text_callbacks: dict[str, functools.partial] = {}
        self.selectboxes: list[dict[str, Any]] = []
        self.metrics: list[tuple[str, str, str]] = []
        self.clicked_keys: set[str] = set()
        self.toasts: list[str] = []
        self.reruns: list[str] = []

    def set_page_config(self, *args, **kwargs):
        return None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def columns(self, spec, **kwargs):
        count = spec if isinstance(spec, int) else len(spec)
        return [self for _ in range(count)]

    def tabs(self, labels, **kwargs):
        return [self for _ in range(len(labels))]

    def expander(self, label="", expanded=False, *args, **kwargs):
        self.expanders.append((str(label), bool(expanded)))
        return self

    def container(self, *args, **kwargs):
        return self

    def popover(self, *args, **kwargs):
        return self

    def form(self, *args, **kwargs):
        return self

    def spinner(self, *args, **kwargs):
        return self

    def selectbox(self, label, options, index=0, key=None, disabled=False, **kwargs):
        opts = list(options)
        if key and key in self.session_state and self.session_state[key] in opts:
            val = self.session_state[key]
        elif not opts or index is None:
            val = None
        else:
            val = opts[min(max(0, int(index)), len(opts) - 1)]
        if key:
            self.session_state[key] = val
        self.selectboxes.append(
            {
                "label": str(label),
                "key": key,
                "value": val,
                "options": opts,
                "disabled": bool(disabled),
            }
        )
        return val

    def radio(self, label, options, index=0, key=None, **kwargs):
        return self.selectbox(label, options, index=index, key=key, **kwargs)

    def multiselect(self, label, options, default=None, key=None, **kwargs):
        if key and key in self.session_state:
            return list(self.session_state[key])
        if default is None:
            val: list[Any] = []
        elif isinstance(default, (list, tuple, set)):
            val = list(default)
        else:
            val = [default]
        if key:
            self.session_state[key] = val
        return val

    def checkbox(self, label, value=False, key=None, **kwargs):
        if key and key in self.session_state:
            return bool(self.session_state[key])
        val = bool(value)
        if key:
            self.session_state[key] = val
        return val

    def slider(self, label, min_value=0, max_value=100, value=None, key=None, **kwargs):
        if key and key in self.session_state:
            return self.session_state[key]
        val = min_value if value is None else value
        if key:
            self.session_state[key] = val
        return val

    def number_input(self, label, min_value=None, max_value=None, value=None, key=None, **kwargs):
        if key and key in self.session_state:
            return self.session_state[key]
        val = value if value is not None else (min_value if min_value is not None else 0)
        if key:
            self.session_state[key] = val
        return val

    def text_input(self, label, value="", key=None, **kwargs):
        if key and key in self.session_state:
            return str(self.session_state[key])
        val = str(value or "")
        if key:
            self.session_state[key] = val
        return val

    def text_area(self, label, value="", key=None, **kwargs):
        if callable(kwargs.get("on_change")):
            self.text_callbacks[key] = functools.partial(kwargs["on_change"], *kwargs.get("args", ()))
        return self.text_input(label, value=value, key=key, **kwargs)

    def date_input(self, label, value=None, min_value=None, max_value=None, key=None, **kwargs):
        if key and key in self.session_state:
            return self.session_state[key]
        val = value or min_value or date.today()
        if key:
            self.session_state[key] = val
        return val

    def button(self, label="", *args, key=None, disabled=False, **kwargs):
        self.buttons.append(
            {
                "label": str(label),
                "key": key,
                "disabled": bool(disabled),
            }
        )
        if bool(disabled):
            return False
        if kwargs.get("on_click"):
            self.button_callbacks[key or label] = functools.partial(kwargs["on_click"], *kwargs.get("args", ()))
        return (key or label) in self.clicked_keys

    def form_submit_button(self, *args, **kwargs):
        return False

    def download_button(self, *args, **kwargs):
        return False

    def file_uploader(self, *args, **kwargs):
        return None

    def dataframe(self, data, *args, **kwargs):
        self.dataframes.append(data)
        return {"selection": {"rows": []}}

    def plotly_chart(self, fig, *args, **kwargs):
        self.figures.append(fig)

    def metric(self, label="", value="", delta=None, *args, **kwargs):
        self.metrics.append((str(label), str(value), "" if delta is None else str(delta)))
        return None

    def markdown(self, body, *args, **kwargs):
        self.messages.append(("markdown", str(body)))

    def text(self, body, *args, **kwargs):
        self.messages.append(("text", str(body)))

    def title(self, body, *args, **kwargs):
        self.messages.append(("title", str(body)))

    def subheader(self, body, *args, **kwargs):
        self.messages.append(("subheader", str(body)))

    def caption(self, body, *args, **kwargs):
        self.messages.append(("caption", str(body)))

    def info(self, body, *args, **kwargs):
        self.messages.append(("info", str(body)))

    def warning(self, body, *args, **kwargs):
        self.messages.append(("warning", str(body)))

    def error(self, body, *args, **kwargs):
        self.messages.append(("error", str(body)))

    def success(self, body, *args, **kwargs):
        self.messages.append(("success", str(body)))

    def code(self, *args, **kwargs):
        return None

    def write(self, *args, **kwargs):
        return None

    def divider(self, *args, **kwargs):
        return None

    def progress(self, *args, **kwargs):
        return None

    def toast(self, body="", *args, **kwargs):
        self.toasts.append(str(body))
        return None

    def rerun(self, scope: str = "app", *args, **kwargs):
        self.reruns.append(str(scope))
        return None


def _wrap_db_path(fn, *, sql_db: Path, duck_db: Path, db_is_duck: bool):
    """Wrap a DB function so omitted db_path/history_db_path defaults point strictly to tmp_path."""
    sig = inspect.signature(fn)
    params = sig.parameters

    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        if "history_db_path" in params and "history_db_path" not in kwargs:
            kwargs["history_db_path"] = duck_db
        if "db_path" in params and "db_path" not in kwargs:
            # Respect positional argument if already passed
            p_names = list(params.keys())
            if len(args) <= p_names.index("db_path"):
                kwargs["db_path"] = duck_db if db_is_duck else sql_db
        return fn(*args, **kwargs)

    return _wrapped


def _wire_ui_to_temp_dbs(monkeypatch: pytest.MonkeyPatch, dummy_st: _DummyStreamlit, sql_db: Path, duck_db: Path, log_dir: Path) -> None:
    """Redirect ALL UI modules, Streamlit calls, caches, and DB calls strictly to tmp_path."""
    ui_modules = (
        ui_common,
        ui_comp_tables,
        ui_comp_sync,
        ui_comp_readiness,
        ui_stock_viewer,
        ui_tab_market,
        ui_tab_relay,
        ui_tab_anomaly,
        ui_tab_emotion,
        ui_tab_theme,
        ui_tab_journal,
        ui_tab_dragon,
        ui_tab_trades,
        ui_tab_strategy,
        ui_tab_sync,
    )
    for mod in ui_modules:
        if hasattr(mod, "st"):
            monkeypatch.setattr(mod, "st", dummy_st)

    # Unwrap @st.fragment on _render_live_job_history and @st.dialog on _show_stock_kline_dialog
    raw_live_fn = getattr(ui_tab_sync._render_live_job_history, "__wrapped__", ui_tab_sync._render_live_job_history)
    monkeypatch.setattr(ui_tab_sync, "_render_live_job_history", raw_live_fn)
    raw_dlg_fn = getattr(ui_stock_viewer._show_stock_kline_dialog, "__wrapped__", ui_stock_viewer._show_stock_kline_dialog)
    monkeypatch.setattr(ui_stock_viewer, "_show_stock_kline_dialog", raw_dlg_fn)

    # Redirect SyncJobManager singleton to temp DBs
    tmp_mgr = SyncJobManager(max_history=5, db_path=sql_db, history_db_path=duck_db, log_dir=log_dir, persist=True)
    for mod in (ui_common, ui_comp_sync, ui_comp_readiness, ui_tab_dragon, ui_tab_sync):
        monkeypatch.setattr(mod, "get_sync_job_manager", lambda: tmp_mgr)

    # Redirect local config overview strictly to tmp_path
    tmp_cfg = LocalConfig(
        repo_root=sql_db.parent,
        venv_python=sql_db.parent / ".venv" / "python.exe",
        data_dir=sql_db.parent,
        market_db_path=sql_db,
        history_db_path=duck_db,
        log_dir=log_dir,
        forbidden_legacy_paths=(),
        bypass_proxy=True,
        git_push_proxy="",
        git_safe_directory="",
        git_remote_name="origin",
        git_default_branch="main",
        webhook_url="",
    )
    monkeypatch.setattr(ui_tab_sync, "load_local_config", lambda: tmp_cfg)
    monkeypatch.setattr("src.review_draft.load_local_config", lambda: tmp_cfg)
    monkeypatch.setattr("src.review_intraday.load_local_config", lambda: tmp_cfg)
    monkeypatch.setattr(
        ui_tab_journal, "load_review_report",
        functools.partial(ui_tab_journal.load_review_report, data_dir=tmp_cfg.data_dir),
    )
    monkeypatch.setattr(
        ui_tab_journal, "load_review_discussion",
        functools.partial(ui_tab_journal.load_review_discussion, data_dir=tmp_cfg.data_dir),
    )
    monkeypatch.setattr(ui_tab_journal, "_render_review_report", inspect.unwrap(ui_tab_journal._render_review_report))
    monkeypatch.setattr(ui_tab_journal, "render_review_home", inspect.unwrap(ui_tab_journal.render_review_home))

    # Redirect ui.common fingerprint & cached_* helpers directly to tmp DBs (bypassing Streamlit's cache_data)
    from src.anomaly_monitor import scan_market_severe_anomalies
    from src.data_readiness import evaluate_data_readiness
    from src.history_store import (
        get_dragon_stats,
        get_history_stats,
        load_f10_stats,
        load_stock_concept_tags_map,
    )
    from src.history_sync import detect_daily_bars_gap
    from src.kline_engine import load_stock_kline_bundle

    monkeypatch.setattr(ui_common, "DEFAULT_DB_PATH", sql_db)
    monkeypatch.setattr(ui_common, "DEFAULT_HISTORY_DB_PATH", duck_db)
    monkeypatch.setattr(ui_common, "cached_history_stats", lambda _fp: get_history_stats(db_path=duck_db))
    monkeypatch.setattr(ui_common, "cached_f10_stats", lambda _fp: load_f10_stats(db_path=duck_db))
    monkeypatch.setattr(ui_common, "cached_dragon_stats", lambda _fp: get_dragon_stats(db_path=duck_db))
    monkeypatch.setattr(
        ui_common,
        "cached_daily_bars_gap",
        lambda _fp, max_auto_gap_days=7, default_backfill_days=30: detect_daily_bars_gap(
            max_auto_gap_days=max_auto_gap_days,
            default_backfill_days=default_backfill_days,
            db_path=duck_db,
            market_db_path=sql_db,
            allow_network_calendar=False,
        ),
    )
    monkeypatch.setattr(
        ui_common,
        "cached_data_readiness",
        lambda _fp, max_auto_gap_days=7, default_backfill_days=30: evaluate_data_readiness(
            db_path=sql_db,
            history_db_path=duck_db,
            max_auto_gap_days=max_auto_gap_days,
            default_backfill_days=default_backfill_days,
        ),
    )
    monkeypatch.setattr(
        ui_common,
        "cached_stock_concept_tags_map",
        lambda codes_key, _fp: load_stock_concept_tags_map(list(codes_key), db_path=duck_db),
    )
    monkeypatch.setattr(
        ui_common,
        "cached_scan_severe_anomalies",
        lambda as_of, m10, m30, _fp: scan_market_severe_anomalies(
            as_of_date=as_of,
            min_10d_dev=m10,
            min_30d_dev=m30,
            db_path=sql_db,
            history_db_path=duck_db,
        ),
    )
    monkeypatch.setattr(
        ui_common,
        "cached_stock_kline_bundle",
        lambda code, as_of, bp, _fp: load_stock_kline_bundle(
            code,
            as_of_date=as_of,
            auto_fetch_live=False,
            bypass_proxy=bp,
            db_path=sql_db,
            history_db_path=duck_db,
        ),
    )

    # Redirect re-imported cached_* references inside tab modules
    monkeypatch.setattr(ui_tab_relay, "cached_scan_severe_anomalies", ui_common.cached_scan_severe_anomalies)
    monkeypatch.setattr(ui_tab_anomaly, "cached_scan_severe_anomalies", ui_common.cached_scan_severe_anomalies)
    monkeypatch.setattr(ui_tab_dragon, "cached_dragon_stats", ui_common.cached_dragon_stats)
    monkeypatch.setattr(ui_tab_trades, "cached_history_stats", ui_common.cached_history_stats)
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", ui_common.cached_data_readiness)
    monkeypatch.setattr(ui_tab_sync, "cached_data_readiness", ui_common.cached_data_readiness)
    monkeypatch.setattr(ui_stock_viewer, "cached_daily_bars_gap", ui_common.cached_daily_bars_gap)
    monkeypatch.setattr(ui_stock_viewer, "cached_stock_kline_bundle", ui_common.cached_stock_kline_bundle)
    monkeypatch.setattr(
        ui_stock_viewer,
        "capture_db_state_snapshot",
        lambda: capture_db_state_snapshot(db_path=sql_db, history_db_path=duck_db),
    )
    monkeypatch.setattr(
        ui_stock_viewer,
        "record_standalone_job_log",
        functools.partial(record_standalone_job_log, db_path=sql_db, log_dir=log_dir),
    )
    monkeypatch.setattr(
        ui_tab_anomaly,
        "_cached_target_anomaly_coverage",
        lambda as_of, _fp: ui_tab_anomaly._probe_target_date_anomaly_coverage(as_of, history_db_path=duck_db),
    )

    # Redirect direct DB helper imports inside each UI module
    sql_fn_names = (
        "list_synced_dates",
        "load_daily_summaries",
        "load_day_data",
        "load_recent_zt_industries",
        "load_round_trips",
        "load_trade_executions",
        "load_strategy_runs",
        "save_strategy_run",
        "save_strategy_signals",
        "load_usage_summary",
        "record_usage_event",
        "update_daily_note",
        "load_persisted_job_logs",
    )
    duck_fn_names = (
        "get_history_stats",
        "run_backtest",
        "run_eod_probe",
        "get_dragon_stats",
        "load_f10_stats",
        "load_custom_themes",
        "load_theme_waves",
        "load_dragon_candidates_for_waves",
        "load_stocks_preclose_on_date",
        "load_bars_5m",
        "load_recent_concept_heat",
        "load_sync_checkpoints",
    )
    for mod in ui_modules:
        for fn_name in sql_fn_names:
            if hasattr(mod, fn_name):
                monkeypatch.setattr(mod, fn_name, _wrap_db_path(getattr(mod, fn_name), sql_db=sql_db, duck_db=duck_db, db_is_duck=False))
        for fn_name in duck_fn_names:
            if hasattr(mod, fn_name):
                monkeypatch.setattr(mod, fn_name, _wrap_db_path(getattr(mod, fn_name), sql_db=sql_db, duck_db=duck_db, db_is_duck=True))


def _file_stat_sig(path: Path) -> tuple[int, int] | None:
    if not path.exists():
        return None
    s = path.stat()
    return (s.st_mtime_ns, s.st_size)


@pytest.mark.parametrize("action", ["ref", "cls"])
@pytest.mark.parametrize("failed", [False, True])
def test_sync_banner_once_across_sessions(monkeypatch, action, failed, tmp_path):
    mgr = SyncJobManager(db_path=tmp_path / "a.db", history_db_path=tmp_path / "b.duckdb", persist=False)
    monkeypatch.setattr(ui_common, "get_sync_job_manager", lambda: mgr)
    render = inspect.unwrap(ui_common.render_async_sync_banner)

    def finish_job():
        def runner(cb):
            if failed:
                raise RuntimeError("测试异常")
            return PipelineReport()

        ok, job = mgr.submit_task("同名任务", runner)
        assert ok
        deadline = time.monotonic() + 3
        while mgr.is_running() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not mgr.is_running()
        return job.job_id

    ui = _DummyStreamlit()
    monkeypatch.setattr(ui_common, "st", ui)
    job_id = finish_job()
    render()
    render()
    assert len(ui.toasts) == 1 and "同名任务" in ui.toasts[0]
    assert ("异常" in ui.toasts[0]) == failed
    kind, message = ui.messages[-1]
    assert kind == ("warning" if failed else "success")
    assert ("测试异常" in message) == failed
    assert not ui.reruns

    # A second tab can still act on the banner without another toast.
    other = _DummyStreamlit()
    monkeypatch.setattr(ui_common, "st", other)
    render()
    assert other.messages == [(kind, message)] and not other.toasts
    # Streamlit invokes the callback from the previous render before redrawing the fragment.
    other.button_callbacks[f"banner_{action}_{job_id}"]()
    render()
    assert other.reruns == (["app"] if action == "ref" else [])
    assert other.session_state.get("_data_cache_ver", 0) == int(action == "ref")

    reopened = _DummyStreamlit()
    monkeypatch.setattr(ui_common, "st", reopened)
    render()
    assert not (reopened.messages or reopened.toasts or reopened.buttons or reopened.reruns)
    assert mgr.get_latest_snapshot().job_id == job_id
    assert mgr.get_history()[0].status == ("failed" if failed else "completed")

    # The original tab clicks its still-visible refresh button after the other tab's
    # dismissal, either while idle or after the next job has already completed.
    next_id = finish_job() if action == "ref" else None
    monkeypatch.setattr(ui_common, "st", ui)
    ui.button_callbacks[f"banner_ref_{job_id}"]()
    render()
    assert ui.reruns == ["app"] and ui.session_state["_data_cache_ver"] == 1
    assert "_sync_refresh_job_id" not in ui.session_state
    next_id = next_id or finish_job()
    monkeypatch.setattr(ui_common, "st", reopened)
    render()
    assert len(reopened.toasts) == 1
    assert [b["key"] for b in reopened.buttons] == [f"banner_ref_{next_id}", f"banner_cls_{next_id}"]
    monkeypatch.setattr(ui_common, "st", ui)
    render()
    assert ui.reruns == ["app"] and ui.session_state["_data_cache_ver"] == 1
    assert len(ui.toasts) == 1


@pytest.mark.parametrize(
    "previous, expected_value, expected_delta",
    [
        ([(1, 6.25)], "无可用样本", ""),
        ([], "无可用样本", ""),
        ([(1, -5.0), (2, 2.5)], "+2.50%", "红盘率 100%"),
        ([(2, -4.0), (3, 1.5)], "-1.25%", "红盘率 50%"),
        ([(2, 0.0)], "+0.00%", "红盘率 0%"),
    ],
)
def test_kpi_header_previous_boards(monkeypatch, previous, expected_value, expected_delta):
    from src.analytics import build_daily_summary

    ui = _DummyStreamlit()
    monkeypatch.setattr(ui_tab_relay, "st", ui)
    today = pd.DataFrame({"name": ["高标", "首板"], "lianban_count": [3, 1]})
    prev = pd.DataFrame(previous, columns=["yesterday_lianban", "pct_chg"])
    prev["today_promoted"] = 0
    summary = build_daily_summary(today, prev, pd.DataFrame(index=[0]), pd.DataFrame(), pd.DataFrame())
    if previous and all(tier == 1 for tier, _ in previous):
        # 首板回填仍供汇总使用，但不能作为昨日连板的反馈展示。
        assert summary["prev_lb_count"] == 0
        assert (summary["prev_lb_avg_pct"], summary["prev_lb_win_rate"]) == (6.25, 100.0)
    earlier = {"zt_count": 1, "zb_rate": 40.0, "dt_count": 2}
    ui_tab_market.render_kpi_header("20261210", summary, earlier, today)
    expected_promo = ("待核", "总连板晋级 待核") if summary.get("prev_lb_count") == 0 else ("--", "总连板晋级 0.0%")
    assert ui.metrics == [
        ("空间高度 (最高板)", "3 板", "高标"),
        ("涨停 / 连板家数", "2 / 1", "+1.0 家"),
        ("炸板率 (炸板数)", "33.3% (1)", "-6.7%"),
        ("昨日连板均幅", expected_value, expected_delta),
        ("1进2 / 2进3 晋级", expected_promo[0], expected_promo[1]),
        ("跌停家数", "0 家", "-2.0 家"),
    ]


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"prev_lb_count": None},
        {"prev_lb_count": pd.NA},
        {"prev_lb_count": float("nan")},
        {"prev_lb_count": float("inf")},
        {"prev_lb_count": -1},
        {"prev_lb_count": 1.5},
        {"prev_lb_count": True},
        {"prev_lb_count": "2"},
        {"prev_lb_count": "未知"},
    ],
)
def test_kpi_header_unverified_previous_board_count(monkeypatch, fields):
    ui = _DummyStreamlit()
    monkeypatch.setattr(ui_tab_relay, "st", ui)
    summary = {"prev_lb_avg_pct": 6.25, "prev_lb_win_rate": 100.0, **fields}
    ui_tab_market.render_kpi_header("20261210", summary, None, pd.DataFrame())
    assert ui.metrics[3] == ("昨日连板均幅", "样本数待核", "")


def test_kpi_header_preserves_pending_sample_status(monkeypatch):
    ui = _DummyStreamlit()
    monkeypatch.setattr(ui_tab_relay, "st", ui)
    summary = {
        "prev_lb_count": 2,
        "prev_lb_sample_status": "pending",
        "prev_lb_sample_count": 2,
        "prev_lb_avg_pct": 6.25,
        "prev_lb_win_rate": 100.0,
    }
    ui_tab_market.render_kpi_header("20261210", summary, None, pd.DataFrame())
    assert ui.metrics[3] == ("昨日连板均幅", "样本数待核", "")


def test_emotion_selected_date_uses_current_previous_board_source(monkeypatch):
    ui = _DummyStreamlit()
    monkeypatch.setattr(ui_tab_emotion, "st", ui)
    monkeypatch.setattr(ui_tab_emotion, "render_readiness_banner", lambda *args, **kwargs: False)
    history = pd.DataFrame(
        [
            {
                "trade_date": "20261210",
                "emotion_score": 50.0,
                "emotion_phase": "震荡分歧期",
                "max_height": 3,
                "zt_count": 10,
                "lianban_count": 4,
                "dt_count": 1,
                "zb_rate": 20.0,
                "prev_lb_count": 2,
                "prev_lb_avg_pct": 4.0,
                "prev_lb_win_rate": 100.0,
                "promo_1_to_2_rate": 50.0,
                "promo_2_to_3_rate": 50.0,
                "promo_lb_rate": 50.0,
                "sh_index_close": 3000.0,
                "sh_index_pct": 0.5,
            }
        ]
    )
    history.attrs["_prev_zt_df"] = pd.DataFrame(
        {"yesterday_lianban": [2], "pct_chg": [None]}
    )
    ui_tab_emotion.render_emotion_tab(history, trade_date="20261210")
    table = ui.dataframes[-1]
    assert table.loc[0, "昨连板样本"] == "待核"
    assert table.loc[0, "昨连板均幅%"] == "待核"


def test_all_11_subviews_render_cleanly_on_empty_databases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Cold-start empty-DB smoke test: every single UI sub-view must render gracefully with zero crashes."""
    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    sql_db = tmp_path / "empty_market.db"
    duck_db = tmp_path / "empty_history.duckdb"
    log_dir = tmp_path / "logs"
    init_db(sql_db)
    init_history_db(duck_db)

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    empty_day = {
        "summary": {
            "zt_count": 0,
            "lianban_count": 0,
            "dt_count": 0,
            "zb_count": 0,
            "zb_rate": 0.0,
            "max_height": 0,
            "prev_lb_avg_pct": 0.0,
            "prev_zt_avg_pct": 0.0,
            "prev_zt_win_rate": 0.0,
            "promo_1_to_2_rate": None,
            "promo_2_to_3_rate": None,
            "promo_lb_rate": None,
            "sh_index_close": None,
            "sh_index_pct": None,
            "total_amount": None,
            "emotion_score": 50.0,
            "emotion_phase": "震荡分歧期",
            "notes": "",
        },
        "zt_pool": pd.DataFrame(),
        "prev_zt_pool": pd.DataFrame(),
        "zb_pool": pd.DataFrame(),
        "dt_pool": pd.DataFrame(),
        "tier_promotions": pd.DataFrame(),
    }

    # Execute all 12 UI render entrypoints + embedded K-line panel on empty DB
    ui_tab_market.render_kpi_header("20261210", empty_day["summary"], None, empty_day["zt_pool"])
    ui_tab_market.render_relay_tab(empty_day, trade_date="20261210")
    ui_tab_market.render_anomaly_tab(empty_day, trade_date="20261210", bypass_proxy=True)
    ui_tab_market.render_emotion_tab(pd.DataFrame())
    ui_tab_market.render_journal_tab("20261210", empty_day)
    ui_tab_market.render_theme_tab("20261210", empty_day)
    ui_tab_dragon.render_dragon_radar_tab()
    ui_tab_dragon.render_custom_themes_tab()
    ui_tab_trades.render_trades_tab()
    ui_tab_strategy.render_strategy_tab()
    ui_tab_sync.render_sync_center_tab(None, bypass_proxy=True)
    ui_tab_sync.render_usage_and_settings_tab(bypass_proxy=True)
    ui_stock_viewer.render_stock_kline_panel("600410", as_of_date="20261210", bypass_proxy=True)

    # Confirm real user databases were never modified
    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_all_11_subviews_and_kline_render_cleanly_on_populated_databases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Full-data smoke test: every single UI sub-view renders real tables and Plotly charts cleanly."""
    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    sql_db = tmp_path / "pop_market.db"
    duck_db = tmp_path / "pop_history.duckdb"
    log_dir = tmp_path / "logs"

    trade_dates = _seed_golden_market(sql_db, duck_db)
    latest_td = trade_dates[-1]

    # Add a usage event and a persisted job log so Tab 8 & Usage charts also render real data
    record_usage_event("🔥 连板梯队", "page_view", db_path=sql_db)
    persist_job_log(
        JobLogRecord(
            job_id="smoke12345",
            title="⚡ 每日盘后快同步",
            status="completed",
            started_at="2026-12-10 15:36:00",
            finished_at="2026-12-10 15:36:08",
            elapsed_sec=8.0,
            updates_summary="盘后库更新 1 天",
        ),
        db_path=sql_db,
        log_dir=log_dir,
    )

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    # A hydrated audit record must stay visible in history without becoming a new alert.
    assert ui_common.get_sync_job_manager().get_history()[0].job_id == "smoke12345"
    inspect.unwrap(ui_common.render_async_sync_banner)()
    assert not (dummy_st.toasts or dummy_st.messages or dummy_st.buttons)

    day_data = load_day_data(latest_td, db_path=sql_db)
    history_df = load_daily_summaries(limit=30, db_path=sql_db)

    ui_tab_market.render_kpi_header(latest_td, day_data["summary"], None, day_data["zt_pool"])
    ui_tab_market.render_relay_tab(day_data, trade_date=latest_td)
    ui_tab_market.render_anomaly_tab(day_data, trade_date=latest_td, bypass_proxy=True)
    ui_tab_market.render_emotion_tab(history_df)
    ui_tab_market.render_journal_tab(latest_td, day_data)
    ui_tab_market.render_theme_tab(latest_td, day_data)
    ui_tab_dragon.render_dragon_radar_tab()
    ui_tab_dragon.render_custom_themes_tab()
    ui_tab_trades.render_trades_tab()
    ui_tab_strategy.render_strategy_tab()
    ui_tab_sync.render_sync_center_tab(latest_td, bypass_proxy=True)
    ui_tab_sync.render_usage_and_settings_tab(bypass_proxy=True)
    ui_stock_viewer.render_stock_kline_panel("600410", as_of_date=latest_td, bypass_proxy=True)

    # Verify real Plotly charts and DataFrames were genuinely constructed across views
    assert len(dummy_st.figures) >= 5, f"Expected >= 5 Plotly charts rendered, got {len(dummy_st.figures)}"
    assert len(dummy_st.dataframes) >= 6, f"Expected >= 6 DataFrames rendered, got {len(dummy_st.dataframes)}"

    # Confirm real user databases were never touched
    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_render_daily_bars_gap_banner_visibility_and_submission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Top >7d gap yellow banner stays quiet for <=7d/empty workspaces and submits N-day backfill on click."""
    from src.history_sync import DailyBarsGapStatus

    sql_db = tmp_path / "gap_market.db"
    duck_db = tmp_path / "gap_history.duckdb"
    log_dir = tmp_path / "logs"

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    # 1. Suppressed when gap <= 7 (handled automatically by fast sync)
    short_gap = DailyBarsGapStatus(
        target_date="20261210",
        bulk_max_date="20261207",
        gap_trading_days=3,
        daily_bar_stock_count=5200,
        needs_manual_backfill=False,
        suggested_backfill_days=30,
        strategy_tier="tx_plus_active_bs",
    )
    assert ui_comp_sync.render_daily_bars_gap_banner(short_gap, bypass_proxy=True, has_market_data=True) is False

    # 2. Suppressed on completely empty brand-new workspace
    empty_status = DailyBarsGapStatus(
        target_date="20261210",
        bulk_max_date="",
        gap_trading_days=1,
        daily_bar_stock_count=0,
        needs_manual_backfill=True,
        suggested_backfill_days=30,
        strategy_tier="empty_init",
    )
    assert ui_comp_sync.render_daily_bars_gap_banner(empty_status, bypass_proxy=True, has_market_data=False) is False

    # 3. Rendered on >7d gap and submits recent_n_days(30) when submit button clicked
    long_gap = DailyBarsGapStatus(
        target_date="20261210",
        bulk_max_date="20261120",
        gap_trading_days=14,
        daily_bar_stock_count=5200,
        needs_manual_backfill=True,
        suggested_backfill_days=30,
        strategy_tier="tx_only_warn_backfill",
    )
    submitted: list[tuple[str, Any, dict]] = []

    class _FakeMgr:
        def is_running(self) -> bool:
            return False

        def submit_pipeline(self, title, options, **kwargs):
            submitted.append((title, options, kwargs))
            return True, type("Snap", (), {"title": title})()

    monkeypatch.setattr(ui_comp_sync, "get_sync_job_manager", lambda: _FakeMgr())

    click_target = {"key": "top_gap_submit"}
    monkeypatch.setattr(dummy_st, "button", lambda *a, key=None, **kw: key == click_target["key"])

    rendered = ui_comp_sync.render_daily_bars_gap_banner(long_gap, bypass_proxy=True, has_market_data=True)
    assert rendered is True
    assert any(kind == "warning" and "断档 14 个交易日" in msg for kind, msg in dummy_st.messages)
    assert len(submitted) == 1
    title, opts, kwargs = submitted[0]
    assert "近30天" in title
    assert opts.history_mode == "recent_n_days"
    assert opts.history_lookback_days == 30
    assert opts.history_repair_gaps is False
    assert opts.sync_eod is False
    assert kwargs["bypass_proxy"] is True

    # 4. Dismiss hides banner for same gap signature, re-shows when gap signature changes
    click_target["key"] = "top_gap_dismiss"
    assert ui_comp_sync.render_daily_bars_gap_banner(long_gap, bypass_proxy=True, has_market_data=True) is True
    click_target["key"] = ""
    assert ui_comp_sync.render_daily_bars_gap_banner(long_gap, bypass_proxy=True, has_market_data=True) is False
    newer_gap = DailyBarsGapStatus(
        target_date="20261211",
        bulk_max_date="20261120",
        gap_trading_days=15,
        daily_bar_stock_count=5200,
        needs_manual_backfill=True,
        suggested_backfill_days=30,
        strategy_tier="tx_only_warn_backfill",
    )
    assert ui_comp_sync.render_daily_bars_gap_banner(newer_gap, bypass_proxy=True, has_market_data=True) is True


def test_sync_center_presets_and_card2_history_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify Sync Center presets and all 7 Card ② daily-bars modes render cleanly without touching real DBs."""
    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    sql_db = tmp_path / "sc_market.db"
    duck_db = tmp_path / "sc_history.duckdb"
    log_dir = tmp_path / "logs"
    trade_dates = _seed_golden_market(sql_db, duck_db)
    latest_td = trade_dates[-1]

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    # Default preset daily_eod enables smart_gap
    ui_tab_sync.render_sync_center_tab(latest_td, bypass_proxy=True)
    assert dummy_st.session_state["sc_preset"] == "daily_eod"
    assert dummy_st.session_state["sc_history_mode"] == "smart_gap"

    # Switching presets syncs sc_history_mode and sc_history_lookback_days cleanly
    dummy_st.session_state["sc_preset"] = "evening_full"
    ui_tab_sync._apply_sync_preset()
    assert dummy_st.session_state["sc_history_mode"] == "recent_n_days"
    assert dummy_st.session_state["sc_history_lookback_days"] == 30

    dummy_st.session_state["sc_preset"] = "backfill_deep"
    ui_tab_sync._apply_sync_preset()
    assert dummy_st.session_state["sc_history_mode"] == "full_market"
    assert dummy_st.session_state["sc_history_years"] == 3

    # Every supported history_mode renders Card ② without errors
    for mode in ("smart_gap", "today_tx", "recent_n_days", "active_core", "trades_only", "full_market", "none"):
        dummy_st.session_state["sc_preset"] = "custom"
        dummy_st.session_state["sc_history_mode"] = mode
        ui_tab_sync.render_sync_center_tab(latest_td, bypass_proxy=True)

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_sync_center_cold_start_wizard_auto_collapse_and_submission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Cold-start 3-tier wizard auto-expands on empty DB, auto-collapses when ready, and submits exact options."""
    from src.data_readiness import DataHealthMetrics, DataReadinessReport, get_starter_pack
    from src.history_sync import DailyBarsGapStatus

    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    sql_db = tmp_path / "wiz_market.db"
    duck_db = tmp_path / "wiz_history.duckdb"
    log_dir = tmp_path / "logs"
    init_db(sql_db)
    init_history_db(duck_db)

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    # 1. Empty DB -> wizard expander auto-expanded
    ui_tab_sync.render_sync_center_tab(None, bypass_proxy=True)
    wiz_exp = [e for e in dummy_st.expanders if "新手 3 档冷启动向导" in e[0]]
    assert len(wiz_exp) == 1
    assert wiz_exp[0][1] is True

    # 2. Clicking each of the 3 tier buttons submits the matching StarterPackSpec options
    submitted: list[tuple[str, Any, dict[str, Any]]] = []
    fake_mgr = ui_tab_sync.get_sync_job_manager()

    def _capture_submit(title, options, **kwargs):
        submitted.append((title, options, kwargs))
        return True, SimpleNamespace(title=title)

    monkeypatch.setattr(fake_mgr, "submit_pipeline", _capture_submit)
    click_target = {"key": ""}
    monkeypatch.setattr(dummy_st, "button", lambda *a, key=None, **kw: key == click_target["key"])

    for pack_id in ("quick_start", "short_term_standard", "full_quant_3y"):
        click_target["key"] = f"sc_wizard_run_{pack_id}"
        ui_tab_sync.render_sync_center_tab(None, bypass_proxy=True)
        expected = get_starter_pack(pack_id)
        title, opts, kwargs = submitted[-1]
        assert title == expected.job_title
        assert opts == expected.options
        assert kwargs["bypass_proxy"] is True
        assert kwargs["job_type"] == "pipeline"
        assert kwargs["trigger_source"] == f"sync_center_wizard_{pack_id}"

    # 3. Ready DB -> wizard expander auto-collapsed
    click_target["key"] = ""
    dummy_st.expanders.clear()
    ready_report = DataReadinessReport(
        overall_stage="quant_ready",
        is_cold_start=False,
        recommended_pack_id="",
        ready_view_count=11,
        total_view_count=11,
        metrics=DataHealthMetrics(
            market_db_exists=True,
            eod_days=20,
            eod_max_date="20261210",
            history_db_exists=True,
            daily_bar_stock_count=5200,
            daily_bars_count=3_700_000,
            daily_bars_bulk_days=730,
            daily_bars_max_date="20261210",
            rebuilt_emotion_days=730,
            f10_stocks=1700,
            active_concepts=450,
            theme_waves_count=6000,
            sustained_waves_count=4000,
            index_days=140,
            index_codes_count=4,
        ),
        gap_status=DailyBarsGapStatus(
            target_date="20261210",
            duckdb_max_date="20261210",
            bulk_max_date="20261210",
            gap_trading_days=0,
            stock_meta_count=5200,
            daily_bar_stock_count=5200,
            latest_day_coverage=5200,
            today_covered=True,
            needs_manual_backfill=False,
            strategy_tier="up_to_date",
        ),
    )
    monkeypatch.setattr(ui_tab_sync, "cached_data_readiness", lambda _fp: ready_report)
    ui_tab_sync.render_sync_center_tab("20261210", bypass_proxy=True)
    wiz_exp_ready = [e for e in dummy_st.expanders if "新手 3 档冷启动向导" in e[0]]
    assert len(wiz_exp_ready) == 1
    assert wiz_exp_ready[0][1] is False

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def _load_and_wire_app_module(
    monkeypatch: pytest.MonkeyPatch,
    dummy_st: _DummyStreamlit,
    sql_db: Path,
    duck_db: Path,
    log_dir: Path,
):
    """Import and wire `app` to temp DBs and `_DummyStreamlit` with zero bare-mode side effects."""
    import streamlit as real_st

    monkeypatch.setattr(real_st, "set_page_config", dummy_st.set_page_config)
    monkeypatch.setattr(real_st, "markdown", dummy_st.markdown)
    monkeypatch.setattr(real_st, "cache_data", lambda *a, **kw: (lambda fn: fn))
    import app as app_mod

    monkeypatch.setattr(app_mod, "st", dummy_st)
    monkeypatch.setattr(app_mod, "DEFAULT_DB_PATH", sql_db)
    monkeypatch.setattr(app_mod, "get_sync_job_manager", ui_common.get_sync_job_manager)
    monkeypatch.setattr(app_mod, "cached_data_readiness", ui_common.cached_data_readiness)
    monkeypatch.setattr(app_mod, "cached_daily_bars_gap", ui_common.cached_daily_bars_gap)
    monkeypatch.setattr(app_mod, "cached_history_stats", ui_common.cached_history_stats)
    monkeypatch.setattr(app_mod, "cached_f10_stats", ui_common.cached_f10_stats)
    monkeypatch.setattr(app_mod, "_get_cached_stock_catalog", lambda: ([], {}))
    monkeypatch.setattr(app_mod, "render_async_sync_banner", lambda: None)
    monkeypatch.setattr(app_mod, "render_review_home", ui_tab_journal.render_review_home)
    monkeypatch.setattr(app_mod, "render_active_kline_dialog", ui_stock_viewer.render_active_kline_dialog)
    for fn_name in ("list_synced_dates", "load_daily_summaries", "load_day_data", "record_usage_event"):
        monkeypatch.setattr(
            app_mod,
            fn_name,
            _wrap_db_path(getattr(app_mod, fn_name), sql_db=sql_db, duck_db=duck_db, db_is_duck=False),
        )
    return app_mod


def test_sidebar_click_uses_quick_sync_preset(tmp_path, monkeypatch):
    from src.pipeline import quick_sync_options

    st = _DummyStreamlit()
    st.clicked_keys.add("🚀 一键盘后快同步 (后台异步)")
    st.session_state["cfg_bypass_proxy"] = False
    stores = (tmp_path / "m.db", tmp_path / "h.duckdb", tmp_path / "logs")
    _wire_ui_to_temp_dbs(monkeypatch, st, *stores)
    app = _load_and_wire_app_module(monkeypatch, st, *stores)
    calls = []

    def submit(title, options, **kwargs):
        calls.append((options, kwargs))
        return False, "测试拦截"

    monkeypatch.setattr(app.get_sync_job_manager(), "submit_pipeline", submit)
    monkeypatch.setattr(app, "submit_async_feedback", lambda *args, **kwargs: None)
    monkeypatch.setattr(app, "get_db_cache_fingerprint", lambda: ())
    app.render_sidebar([])
    assert calls == [(quick_sync_options(), dict(bypass_proxy=False, job_type="pipeline",
                                                trigger_source="sidebar_quick_sync", target_date=None))]


def _seed_extra_eod_summaries(sql_db: Path, dates: list[str]) -> None:
    """Insert synthetic `daily_summary` rows into temporary SQLite DB to reach >=5 EOD days."""
    from src.db import get_connection

    with get_connection(sql_db) as conn:
        for idx, td in enumerate(dates):
            conn.execute(
                """
                INSERT OR REPLACE INTO daily_summary (
                    trade_date, zt_count, lianban_count, dt_count, zb_count, zb_rate,
                    max_height, prev_lb_avg_pct, prev_zt_avg_pct, prev_zt_win_rate,
                    promo_1_to_2_rate, promo_2_to_3_rate, promo_lb_rate,
                    sh_index_close, sh_index_pct, total_amount, emotion_score, emotion_phase, notes, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '2026-12-10 15:40:00')
                """,
                (
                    td,
                    45 + idx,
                    10 + (idx % 4),
                    4,
                    12,
                    21.0,
                    3 + (idx % 3),
                    2.5,
                    1.8,
                    58.0,
                    24.0,
                    33.0,
                    28.0,
                    3400.0 + idx * 5,
                    0.45,
                    15000.0,
                    52.0 + idx,
                    "震荡分歧期",
                ),
            )
        conn.commit()


def test_phase4b_batch1_app_entrypoint_empty_partial_ready_and_submission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """End-to-end from `app.main()` across empty, partial, ready, and button submission for the 3 views."""
    from src.history_store import get_history_connection

    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    # --- 1. Empty DB via actual `app.main()` entrypoint + 15d emotion submission ---
    empty_sql = tmp_path / "app_empty_market.db"
    empty_duck = tmp_path / "app_empty_history.duckdb"
    log_dir = tmp_path / "logs"
    init_db(empty_sql)
    init_history_db(empty_duck)

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, empty_sql, empty_duck, log_dir)
    app_mod = _load_and_wire_app_module(monkeypatch, dummy_st, empty_sql, empty_duck, log_dir)

    submitted: list[tuple[str, Any, dict[str, Any]]] = []
    mgr = ui_common.get_sync_job_manager()

    def _capture_submit(title, options, **kwargs):
        submitted.append((title, options, kwargs))
        return True, SimpleNamespace(title=title)

    monkeypatch.setattr(mgr, "submit_pipeline", _capture_submit)

    # Navigate to 情绪周期 from actual app.main() on empty DB and click the 15d EOD backfill button
    dummy_st.session_state["nav_workspace"] = "📊 每日盘后复盘"
    dummy_st.session_state["nav_subview_0"] = "emotion"
    dummy_st.clicked_keys = {"readiness_emotion_submit"}
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    app_mod.main()

    main_alerts = [
        (kind, msg)
        for kind, msg in dummy_st.messages
        if kind in ("warning", "info", "error") and "本地盘后库待初始化" not in msg
    ]
    assert len(main_alerts) == 1, f"Expected exactly 1 readiness prompt on empty emotion view, got {main_alerts}"
    assert "盘后库 0 天" in main_alerts[0][1]
    assert "15~20 天盘后池" in main_alerts[0][1]
    assert len(submitted) == 1
    emo_title, emo_opts, emo_kw = submitted[0]
    assert "15天盘后池" in emo_title
    assert emo_opts.sync_eod is True
    assert emo_opts.eod_days == 15
    assert emo_opts.history_mode == "none"
    assert emo_opts.sync_concepts is False
    assert emo_kw["trigger_source"] == "readiness_emotion"
    assert emo_kw["job_type"] == "pipeline"

    # Navigate to 今日题材轮动 and 主线龙头雷达 on empty DB via app.main(): single prompt, zero duplicate notice
    dummy_st.clicked_keys.clear()
    for view_id, expected_snippet in (
        ("theme_rotation", "缺盘后池与概念热度"),
        ("dragon_radar", "日线 0/30 天"),
    ):
        dummy_st.session_state["nav_workspace"] = "🐉 题材与龙头"
        dummy_st.session_state["nav_subview_1"] = view_id
        dummy_st.messages.clear()
        app_mod.main()
        alerts = [
            (kind, msg)
            for kind, msg in dummy_st.messages
            if kind in ("warning", "info", "error") and "本地盘后库待初始化" not in msg
        ]
        assert len(alerts) == 1, f"Duplicate or missing prompt on empty {view_id}: {alerts}"
        assert expected_snippet in alerts[0][1]

    # --- 2. Partial DB via `app.main()`: existing charts/tables render below single prompt ---
    pop_sql = tmp_path / "app_pop_market.db"
    pop_duck = tmp_path / "app_pop_history.duckdb"
    trade_dates = _seed_golden_market(pop_sql, pop_duck)
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, pop_sql, pop_duck, log_dir)
    app_mod = _load_and_wire_app_module(monkeypatch, dummy_st, pop_sql, pop_duck, log_dir)

    # Emotion partial (1/5 EOD days): single prompt + single-point charts & comparison table still render
    dummy_st.session_state["nav_workspace"] = "📊 每日盘后复盘"
    dummy_st.session_state["nav_subview_0"] = "emotion"
    dummy_st.messages.clear()
    dummy_st.figures.clear()
    dummy_st.dataframes.clear()
    app_mod.main()
    emo_partial_alerts = [m for k, m in dummy_st.messages if k in ("warning", "info", "error")]
    assert len(emo_partial_alerts) == 1
    assert "盘后库仅 1/5 天" in emo_partial_alerts[0]
    distribution, score, limits, premium = dummy_st.figures
    assert distribution.layout.yaxis.title.text == "涨跌幅"
    assert [fig.data[0].name for fig in (score, limits, premium)] == ["接力情绪分", "涨停数", "昨日连板今日均幅(%)"]
    assert all(len(fig.data[0].x) == 1 for fig in (score, limits, premium))
    assert len(dummy_st.dataframes) == 1

    # Theme partial (trim concept_daily to 7/10 days): single prompt + Top15 bar, partial heatmap & drill table render
    with get_history_connection(pop_duck, read_only=False) as conn:
        full_concept_daily_df = conn.execute("SELECT * FROM concept_daily").df()
        conn.execute("DELETE FROM concept_daily WHERE trade_date < ?", [trade_dates[-7]])
    dummy_st.session_state["nav_workspace"] = "🐉 题材与龙头"
    dummy_st.session_state["nav_subview_1"] = "theme_rotation"
    dummy_st.messages.clear()
    dummy_st.figures.clear()
    dummy_st.dataframes.clear()
    app_mod.main()
    theme_partial_alerts = [m for k, m in dummy_st.messages if k in ("warning", "info", "error")]
    assert len(theme_partial_alerts) == 1
    assert "概念热度 7/10 天" in theme_partial_alerts[0]
    assert len(dummy_st.figures) == 2
    assert len(dummy_st.dataframes) >= 1

    # Dragon partial (>7d daily_bars gap while waves exist): top_gap suppressed -> single prompt + waves still render
    base_pop_rep = ui_common.cached_data_readiness(())
    from dataclasses import replace as _dc_replace
    from src.data_readiness import _build_view_hints as _bvh
    from src.history_sync import DailyBarsGapStatus as _DBGS

    stale_gap = _DBGS(
        target_date=trade_dates[-1],
        duckdb_max_date=trade_dates[-15],
        bulk_max_date=trade_dates[-15],
        gap_trading_days=12,
        daily_bar_stock_count=base_pop_rep.metrics.daily_bar_stock_count,
        needs_manual_backfill=True,
        suggested_backfill_days=30,
        strategy_tier="tx_only_warn_backfill",
    )
    stale_hints = _bvh(
        base_pop_rep.metrics,
        stale_gap,
        overall_stage=base_pop_rep.overall_stage,
        is_cold_start=False,
        recommended_pack_id=base_pop_rep.recommended_pack_id,
    )
    stale_rep = _dc_replace(base_pop_rep, gap_status=stale_gap, view_hints=stale_hints)
    monkeypatch.setattr(app_mod, "cached_data_readiness", lambda _fp: stale_rep)
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", lambda _fp: stale_rep)
    dummy_st.session_state["nav_workspace"] = "🐉 题材与龙头"
    dummy_st.session_state["nav_subview_1"] = "dragon_radar"
    dummy_st.messages.clear()
    dummy_st.dataframes.clear()
    app_mod.main()
    dragon_gap_alerts = [m for k, m in dummy_st.messages if k in ("warning", "info", "error")]
    assert len(dragon_gap_alerts) == 1, f"Expected top_gap deduped on dragon_radar, got {dragon_gap_alerts}"
    assert "日线断档 12 天" in dragon_gap_alerts[0]
    assert len(dummy_st.dataframes) >= 2
    monkeypatch.setattr(app_mod, "cached_data_readiness", ui_common.cached_data_readiness)
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", ui_common.cached_data_readiness)

    # --- 3. Full / Ready DB via `app.main()`: readiness banners automatically disappear ---
    _seed_extra_eod_summaries(pop_sql, trade_dates[-6:-1])
    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.register("_restore_cd_df", full_concept_daily_df)
        conn.execute("INSERT OR REPLACE INTO concept_daily SELECT * FROM _restore_cd_df")
        conn.unregister("_restore_cd_df")

    for ws_name, sub_key, view_id in (
        ("📊 每日盘后复盘", "nav_subview_0", "emotion"),
        ("🐉 题材与龙头", "nav_subview_1", "theme_rotation"),
        ("🐉 题材与龙头", "nav_subview_1", "dragon_radar"),
    ):
        dummy_st.session_state["nav_workspace"] = ws_name
        dummy_st.session_state[sub_key] = view_id
        dummy_st.messages.clear()
        dummy_st.buttons.clear()
        dummy_st.figures.clear()
        dummy_st.dataframes.clear()
        app_mod.main()
        page_alerts = [m for k, m in dummy_st.messages if k in ("warning", "info", "error")]
        readiness_btns = [b for b in dummy_st.buttons if str(b["key"]).startswith("readiness_")]
        assert page_alerts == [], f"Expected zero readiness alerts on ready {view_id}, got {page_alerts}"
        assert readiness_btns == [], f"Expected zero readiness buttons on ready {view_id}, got {readiness_btns}"
        assert len(dummy_st.figures) >= 1 or len(dummy_st.dataframes) >= 1

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_phase4b_batch1_theme_actions_dragon_3steps_and_busy_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify theme action per missing item, Dragon Radar 3-step bottlenecks, and busy-state button lock."""
    from src.data_readiness import DataHealthMetrics, evaluate_data_readiness

    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    sql_db = tmp_path / "b1_market.db"
    duck_db = tmp_path / "b1_history.duckdb"
    log_dir = tmp_path / "logs"
    trade_dates = _seed_golden_market(sql_db, duck_db)
    latest_td = trade_dates[-1]
    day_data = load_day_data(latest_td, db_path=sql_db)

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    submitted: list[tuple[str, Any, dict[str, Any]]] = []
    busy_state = {"running": False}

    class _FakeMgr:
        def is_running(self) -> bool:
            return busy_state["running"]

        def submit_pipeline(self, title, options, **kwargs):
            submitted.append((title, options, kwargs))
            return True, SimpleNamespace(title=title)

    fake_mgr = _FakeMgr()
    for mod in (ui_common, ui_comp_sync, ui_comp_readiness, ui_tab_dragon, ui_tab_sync):
        monkeypatch.setattr(mod, "get_sync_job_manager", lambda: fake_mgr)

    def _build_report_from_metrics(**overrides):
        from src.data_readiness import DataReadinessReport, _build_view_hints
        from src.history_sync import DailyBarsGapStatus

        base = DataHealthMetrics(
            market_db_exists=True,
            eod_days=10,
            eod_max_date="20261210",
            history_db_exists=True,
            stock_meta_count=5200,
            daily_bar_stock_count=5200,
            daily_bars_count=350_000,
            daily_bars_bulk_days=35,
            daily_bars_max_date="20261210",
            f10_stocks=500,
            active_concepts=80,
            concept_daily_days=10,
            theme_waves_count=12,
            sustained_waves_count=6,
            index_days=60,
            index_codes_count=4,
        )
        for k, v in overrides.items():
            setattr(base, k, v)
        gap = DailyBarsGapStatus(
            target_date="20261210",
            duckdb_max_date=base.daily_bars_max_date,
            bulk_max_date=base.daily_bars_max_date,
            gap_trading_days=0,
            daily_bar_stock_count=base.daily_bar_stock_count,
            needs_manual_backfill=False,
            strategy_tier="up_to_date",
        )
        hints = _build_view_hints(
            base,
            gap,
            overall_stage="short_term_ready",
            is_cold_start=False,
            recommended_pack_id="short_term_standard",
        )
        return DataReadinessReport(
            overall_stage="short_term_ready",
            is_cold_start=False,
            metrics=base,
            gap_status=gap,
            view_hints=hints,
        )

    def _set_report(rep):
        for mod in (ui_common, ui_comp_readiness):
            monkeypatch.setattr(mod, "cached_data_readiness", lambda _fp: rep)

    # 1. Theme Rotation: each missing-item state submits its matching ReadinessAction
    # (a) No active F10 concepts while daily bars >= 10 -> F10 tag + heat rebuild without daily bar backfill
    rep_no_f10 = _build_report_from_metrics(f10_stocks=0, active_concepts=0, concept_daily_days=0)
    _set_report(rep_no_f10)
    dummy_st.clicked_keys = {"readiness_theme_rotation_submit"}
    submitted.clear()
    ui_tab_theme.render_theme_tab(latest_td, day_data)
    assert len(submitted) == 1
    _, opts_no_f10, kw_no_f10 = submitted[0]
    assert opts_no_f10 == rep_no_f10.get_hint("theme_rotation").action.options
    assert opts_no_f10.sync_concepts is True
    assert opts_no_f10.history_mode == "none"
    assert kw_no_f10["trigger_source"] == "readiness_theme_rotation"

    # (b) Active concepts exist, but concept_daily < 10 and daily_bars < 10 -> 15d bars + F10 heat rebuild
    rep_short_bars = _build_report_from_metrics(eod_days=3, daily_bars_bulk_days=4, concept_daily_days=4)
    _set_report(rep_short_bars)
    submitted.clear()
    ui_tab_theme.render_theme_tab(latest_td, day_data)
    assert len(submitted) == 1
    _, opts_short, _ = submitted[0]
    assert opts_short == rep_short_bars.get_hint("theme_rotation").action.options
    assert opts_short.sync_eod is True
    assert opts_short.eod_days == 10
    assert opts_short.history_mode == "recent_n_days"
    assert opts_short.history_lookback_days == 15
    assert opts_short.sync_concepts is True

    # 2. Dragon Radar: 3-step dependency checklist & active bottleneck across Steps 1, 2, 3
    dragon_cases = (
        (
            {"daily_bars_bulk_days": 5, "active_concepts": 0, "theme_waves_count": 0},
            "第 1 步",
            ("⏳ 当前卡点", "⬜ 待前置完成", "⬜ 待前置完成"),
            "dragon_bootstrap_60d",
        ),
        (
            {"daily_bars_bulk_days": 35, "f10_stocks": 0, "active_concepts": 0, "theme_waves_count": 0},
            "第 2 步",
            ("✅ 已就绪", "⏳ 当前卡点", "⬜ 待前置完成"),
            "dragon_f10_and_waves",
        ),
        (
            {"daily_bars_bulk_days": 35, "active_concepts": 80, "theme_waves_count": 0},
            "第 3 步",
            ("✅ 已就绪", "✅ 已就绪", "⏳ 当前卡点"),
            "dragon_rebuild_waves_30d",
        ),
    )
    for overrides, expected_step_txt, expected_badges, expected_action_id in dragon_cases:
        rep_dr = _build_report_from_metrics(**overrides)
        _set_report(rep_dr)
        dummy_st.messages.clear()
        dummy_st.buttons.clear()
        dummy_st.clicked_keys = {"readiness_dragon_radar_submit"}
        submitted.clear()
        ui_tab_dragon.render_dragon_radar_tab()

        warnings = [m for k, m in dummy_st.messages if k in ("warning", "info", "error")]
        assert len(warnings) == 1
        assert expected_step_txt in warnings[0]

        step_md = [
            m
            for k, m in dummy_st.messages
            if k == "markdown" and any(lbl in m for lbl in ("① 全市场日线底座", "② 有效 F10", "③ 主线概念波段"))
        ]
        assert len(step_md) == 3
        for md_text, badge in zip(step_md, expected_badges):
            assert badge in md_text

        assert len(submitted) == 1
        _, dr_opts, dr_kw = submitted[0]
        expected_action = rep_dr.get_hint("dragon_radar").action
        assert expected_action.action_id == expected_action_id
        assert dr_opts == expected_action.options
        assert dr_kw["trigger_source"] == "readiness_dragon_radar"

    # Adjustable lookback selectbox override on Dragon Step 1 only updates history_lookback_days,
    # preserving wave_incremental_days (30d) and leaving cached ReadinessAction.options unmutated
    from dataclasses import replace as _dc_replace

    rep_step1 = _build_report_from_metrics(daily_bars_bulk_days=5, active_concepts=0, theme_waves_count=0)
    orig_step1_opts = rep_step1.get_hint("dragon_radar").action.options
    _set_report(rep_step1)
    dummy_st.session_state["readiness_dragon_radar_days"] = 90
    dummy_st.clicked_keys = {"readiness_dragon_radar_submit"}
    submitted.clear()
    ui_tab_dragon.render_dragon_radar_tab()
    assert len(submitted) == 1
    adj_title, adj_opts, _ = submitted[0]
    assert "90天" in adj_title
    assert adj_opts.history_lookback_days == 90
    assert adj_opts.wave_incremental_days == 30
    assert adj_opts == _dc_replace(orig_step1_opts, history_lookback_days=90)
    assert orig_step1_opts.history_lookback_days == 60
    assert orig_step1_opts.wave_incremental_days == 30
    dummy_st.session_state.pop("readiness_dragon_radar_days", None)

    # 3. Busy-task lock: action buttons render disabled=True and block submission across all 3 views
    busy_state["running"] = True
    rep_all_missing = evaluate_data_readiness(db_path=tmp_path / "none.db", history_db_path=tmp_path / "none.duckdb")
    _set_report(rep_all_missing)
    submitted.clear()
    dummy_st.buttons.clear()
    dummy_st.clicked_keys = {
        "readiness_emotion_submit",
        "readiness_theme_rotation_submit",
        "readiness_dragon_radar_submit",
    }

    ui_tab_emotion.render_emotion_tab(pd.DataFrame())
    ui_tab_theme.render_theme_tab("", {"zt_pool": pd.DataFrame()})
    ui_tab_dragon.render_dragon_radar_tab()

    rendered_submit_btns = [
        b for b in dummy_st.buttons if b["key"] in dummy_st.clicked_keys
    ]
    assert len(rendered_submit_btns) == 3
    assert all(b["disabled"] is True for b in rendered_submit_btns)
    assert all("后台同步运行中" in b["label"] for b in rendered_submit_btns)
    assert submitted == []

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_phase4b_batch1_dedup_by_exact_defect_and_backfill_range(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Deduplicate prompts strictly by identical missing defect and equivalent backfill range."""
    from dataclasses import replace as _dc_replace
    from src.data_readiness import DataHealthMetrics, DataReadinessReport, _build_view_hints
    from src.history_sync import DailyBarsGapStatus

    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    sql_db = tmp_path / "dedup_market.db"
    duck_db = tmp_path / "dedup_history.duckdb"
    log_dir = tmp_path / "logs"
    trade_dates = _seed_golden_market(sql_db, duck_db)
    latest_td = trade_dates[-1]
    day_data = load_day_data(latest_td, db_path=sql_db)

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)
    app_mod = _load_and_wire_app_module(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    base_rep = ui_common.cached_data_readiness(())
    gap_20d = DailyBarsGapStatus(
        target_date=latest_td,
        duckdb_max_date=trade_dates[-25],
        bulk_max_date=trade_dates[-25],
        gap_trading_days=20,
        daily_bar_stock_count=base_rep.metrics.daily_bar_stock_count,
        needs_manual_backfill=True,
        suggested_backfill_days=30,
        strategy_tier="tx_only_warn_backfill",
    )

    # 1. Theme Rotation via `app.main()`: 20d gap (global suggested 30d adjustable) vs page fixed 15d -> keep BOTH
    theme_metrics = _dc_replace(
        base_rep.metrics,
        eod_days=5,
        daily_bars_bulk_days=5,
        concept_daily_days=5,
    )
    theme_hints = _build_view_hints(
        theme_metrics,
        gap_20d,
        overall_stage="starter_ready",
        is_cold_start=False,
        recommended_pack_id="short_term_standard",
    )
    theme_rep = DataReadinessReport(
        overall_stage="starter_ready",
        is_cold_start=False,
        recommended_pack_id="short_term_standard",
        metrics=theme_metrics,
        gap_status=gap_20d,
        view_hints=theme_hints,
    )
    assert theme_rep.get_hint("theme_rotation").action.options.history_lookback_days == 15
    assert theme_rep.get_hint("theme_rotation").action.adjustable_days_default is None

    monkeypatch.setattr(app_mod, "cached_data_readiness", lambda _fp: theme_rep)
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", lambda _fp: theme_rep)
    dummy_st.session_state["nav_workspace"] = "🐉 题材与龙头"
    dummy_st.session_state["nav_subview_1"] = "theme_rotation"
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    app_mod.main()

    btn_keys_theme = {b["key"] for b in dummy_st.buttons}
    assert "top_gap_submit" in btn_keys_theme
    assert "readiness_theme_rotation_submit" in btn_keys_theme
    theme_warnings = [m for k, m in dummy_st.messages if k == "warning"]
    assert any("断档 20 个交易日" in m for m in theme_warnings)
    assert any("概念热度 5/10 天" in m for m in theme_warnings)

    # 2. Dragon Radar via `app.main()`: in-page action targets the exact same 20d gap (30d adjustable) -> show ONCE
    dragon_metrics = _dc_replace(
        base_rep.metrics,
        eod_days=10,
        daily_bars_bulk_days=35,
        theme_waves_count=12,
        sustained_waves_count=6,
    )
    dragon_hints = _build_view_hints(
        dragon_metrics,
        gap_20d,
        overall_stage="short_term_ready",
        is_cold_start=False,
        recommended_pack_id="",
    )
    dragon_rep = DataReadinessReport(
        overall_stage="short_term_ready",
        is_cold_start=False,
        recommended_pack_id="",
        metrics=dragon_metrics,
        gap_status=gap_20d,
        view_hints=dragon_hints,
    )
    monkeypatch.setattr(app_mod, "cached_data_readiness", lambda _fp: dragon_rep)
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", lambda _fp: dragon_rep)
    dummy_st.session_state["nav_workspace"] = "🐉 题材与龙头"
    dummy_st.session_state["nav_subview_1"] = "dragon_radar"
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    app_mod.main()

    btn_keys_dragon = {b["key"] for b in dummy_st.buttons}
    assert "top_gap_submit" not in btn_keys_dragon
    assert "readiness_dragon_radar_submit" in btn_keys_dragon
    dragon_warnings = [m for k, m in dummy_st.messages if k == "warning"]
    assert len(dragon_warnings) == 1
    assert "日线断档 20 天" in dragon_warnings[0]

    # 3. Theme industry mode: F10 concept-only prompt MUST NOT swallow industry heatmap missing-history notice
    ind_metrics = DataHealthMetrics(
        market_db_exists=True,
        eod_days=10,
        eod_max_date=latest_td,
        history_db_exists=True,
        stock_meta_count=5200,
        daily_bar_stock_count=5200,
        daily_bars_count=350_000,
        daily_bars_bulk_days=35,
        daily_bars_max_date=latest_td,
        f10_stocks=0,
        active_concepts=0,
        concept_daily_days=0,
    )
    clean_gap = DailyBarsGapStatus(
        target_date=latest_td,
        duckdb_max_date=latest_td,
        bulk_max_date=latest_td,
        gap_trading_days=0,
        daily_bar_stock_count=5200,
        needs_manual_backfill=False,
        strategy_tier="up_to_date",
    )
    ind_hints = _build_view_hints(
        ind_metrics,
        clean_gap,
        overall_stage="bootstrap",
        is_cold_start=False,
        recommended_pack_id="quick_start",
    )
    ind_rep = DataReadinessReport(
        overall_stage="bootstrap",
        is_cold_start=False,
        recommended_pack_id="quick_start",
        metrics=ind_metrics,
        gap_status=clean_gap,
        view_hints=ind_hints,
    )
    # Action only tags F10 concepts (sync_eod=False, history_mode='none'), while SQLite zt_pool has only 1 day
    assert ind_rep.get_hint("theme_rotation").action.options.sync_eod is False
    assert ind_rep.get_hint("theme_rotation").action.options.sync_concepts is True
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", lambda _fp: ind_rep)
    dummy_st.session_state["theme_stat_mode"] = "industry_single"
    dummy_st.messages.clear()
    ui_tab_theme.render_theme_tab(latest_td, day_data)

    assert any(k == "warning" and "现代概念多标签尚未打标" in m for k, m in dummy_st.messages)
    assert any(
        k == "info" and "同步更多历史交易日后，此处将显示近 10 日题材轮动热力图" in m
        for k, m in dummy_st.messages
    )

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_phase4b_batch1_lazy_single_read_readiness_across_page_switches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Unwired pages skip full readiness report; wired pages read once per render despite telemetry fingerprint shift."""
    from src.data_readiness import evaluate_data_readiness

    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    sql_db = tmp_path / "lazy_market.db"
    duck_db = tmp_path / "lazy_history.duckdb"
    log_dir = tmp_path / "logs"
    _seed_golden_market(sql_db, duck_db)

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)
    app_mod = _load_and_wire_app_module(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    readiness_calls: list[Any] = []
    gap_only_calls: list[Any] = []

    def _counted_readiness(db_fp, max_auto_gap_days=7, default_backfill_days=30):
        readiness_calls.append(db_fp)
        return evaluate_data_readiness(
            db_path=sql_db,
            history_db_path=duck_db,
            max_auto_gap_days=max_auto_gap_days,
            default_backfill_days=default_backfill_days,
        )

    orig_gap_fn = ui_common.cached_daily_bars_gap

    def _counted_gap(db_fp, *args, **kwargs):
        gap_only_calls.append(db_fp)
        return orig_gap_fn(db_fp, *args, **kwargs)

    for mod in (ui_common, ui_comp_readiness, app_mod):
        monkeypatch.setattr(mod, "cached_data_readiness", _counted_readiness)
    for mod in (ui_common, ui_stock_viewer, app_mod):
        monkeypatch.setattr(mod, "cached_daily_bars_gap", _counted_gap)

    # Guarantee every page-switch telemetry write shifts get_db_cache_fingerprint() deterministically
    orig_record_usage = app_mod.record_usage_event

    def _telemetry_with_fp_shift(*args, **kwargs):
        res = orig_record_usage(*args, **kwargs)
        ui_common.bump_data_cache_version()
        return res

    monkeypatch.setattr(app_mod, "record_usage_event", _telemetry_with_fp_shift)
    orig_toc = app_mod.render_sidebar_toc
    monkeypatch.setattr(
        app_mod,
        "render_sidebar_toc",
        lambda vid: (orig_toc(vid), ui_common.bump_data_cache_version()),
    )

    # 1. Unwired pages (including 精选题材库 custom_themes) NEVER read the full readiness report
    for ws_name, sub_key, unwired_id in (
        ("🐉 题材与龙头", "nav_subview_1", "custom_themes"),
        ("💼 实盘与策略", "nav_subview_2", "trades"),
        ("⚙️ 数据与系统", "nav_subview_3", "usage_settings"),
    ):
        dummy_st.session_state["nav_workspace"] = ws_name
        dummy_st.session_state[sub_key] = unwired_id
        readiness_calls.clear()
        gap_only_calls.clear()
        app_mod.main()
        assert len(readiness_calls) == 0, f"Unwired page {unwired_id} unexpectedly read full readiness report"
        assert len(gap_only_calls) >= 1

    # 2. Wired pages read the full readiness report EXACTLY ONCE per render
    # even when _record_page_switch mutates SQLite and shifts get_db_cache_fingerprint()
    for ws_name, sub_key, wired_id in (
        ("📊 每日盘后复盘", "nav_subview_0", "relay"),
        ("📊 每日盘后复盘", "nav_subview_0", "journal"),
        ("📊 每日盘后复盘", "nav_subview_0", "anomaly"),
        ("📊 每日盘后复盘", "nav_subview_0", "emotion"),
        ("🐉 题材与龙头", "nav_subview_1", "theme_rotation"),
        ("🐉 题材与龙头", "nav_subview_1", "dragon_radar"),
        ("💼 实盘与策略", "nav_subview_2", "strategy"),
    ):
        fp_before = ui_common.get_db_cache_fingerprint()
        dummy_st.session_state["nav_workspace"] = ws_name
        dummy_st.session_state[sub_key] = wired_id
        readiness_calls.clear()
        app_mod.main()
        fp_after = ui_common.get_db_cache_fingerprint()
        assert fp_after != fp_before, f"Expected page-switch telemetry to shift fingerprint on {wired_id}"
        assert len(readiness_calls) == 1, (
            f"Expected exactly 1 full readiness read on {wired_id}, got {len(readiness_calls)}"
        )

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_phase4b_batch2_anomaly_app_empty_partial_ready_busy_and_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Cover Severe Anomaly empty, partial (indices/window/lag/target-date), ready, busy lock, and top-gap dedup."""
    from src.data_readiness import DataReadinessReport, _build_view_hints, evaluate_data_readiness
    from src.history_store import get_history_connection
    from src.history_sync import DailyBarsGapStatus

    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    # --- 1. Empty DB via `app.main()` -> exact missing-index prompt & 1-click async submission ---
    empty_sql = tmp_path / "anom_empty_market.db"
    empty_duck = tmp_path / "anom_empty_history.duckdb"
    log_dir = tmp_path / "logs"
    init_db(empty_sql)
    init_history_db(empty_duck)

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, empty_sql, empty_duck, log_dir)
    app_mod = _load_and_wire_app_module(monkeypatch, dummy_st, empty_sql, empty_duck, log_dir)

    submitted: list[tuple[str, Any, dict[str, Any]]] = []
    busy_state = {"running": False}
    mgr = ui_common.get_sync_job_manager()
    monkeypatch.setattr(mgr, "is_running", lambda: busy_state["running"])

    def _capture_submit(title, options, **kwargs):
        submitted.append((title, options, kwargs))
        return True, SimpleNamespace(title=title)

    monkeypatch.setattr(mgr, "submit_pipeline", _capture_submit)

    dummy_st.session_state["nav_workspace"] = "📊 每日盘后复盘"
    dummy_st.session_state["nav_subview_0"] = "anomaly"
    dummy_st.clicked_keys = {"readiness_anomaly_submit"}
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    app_mod.main()

    empty_alerts = [
        (kind, msg)
        for kind, msg in dummy_st.messages
        if kind in ("warning", "info", "error") and "本地盘后库待初始化" not in msg
    ]
    assert len(empty_alerts) == 1, f"Expected single missing-index prompt on empty anomaly page, got {empty_alerts}"
    assert "缺少 4 条交易所严重异动监管基准指数" in empty_alerts[0][1]
    assert "基准指数 0/4 条" in empty_alerts[0][1]
    assert not any(k == "success" and "全市场暂无" in m for k, m in dummy_st.messages)
    empty_btn_keys = {b["key"] for b in dummy_st.buttons}
    assert "readiness_anomaly_submit" in empty_btn_keys
    assert "btn_sync_bench_idx_init" not in empty_btn_keys

    assert len(submitted) == 1
    empty_title, empty_opts, empty_kw = submitted[0]
    assert "4条监管基准指数" in empty_title
    assert empty_opts.sync_eod is True
    assert empty_opts.eod_days == 1
    assert empty_opts.history_mode == "smart_gap"
    assert empty_opts.sync_concepts is False
    assert empty_opts.rebuild_waves is False
    assert empty_opts.sync_5m is False
    assert empty_opts.refresh_trades is False
    assert empty_kw["trigger_source"] == "readiness_anomaly"
    assert empty_kw["job_type"] == "pipeline"

    # Busy-task lock on empty DB: button disabled and repeat clicks submit 0 tasks
    busy_state["running"] = True
    submitted.clear()
    dummy_st.buttons.clear()
    app_mod.main()
    busy_btns = [b for b in dummy_st.buttons if b["key"] == "readiness_anomaly_submit"]
    assert len(busy_btns) == 1
    assert busy_btns[0]["disabled"] is True
    assert "后台同步运行中" in busy_btns[0]["label"]
    assert submitted == []
    busy_state["running"] = False
    dummy_st.clicked_keys.clear()

    # --- 2. Partial readiness states on populated golden market ---
    pop_sql = tmp_path / "anom_pop_market.db"
    pop_duck = tmp_path / "anom_pop_history.duckdb"
    trade_dates = _seed_golden_market(pop_sql, pop_duck)
    latest_td = trade_dates[-1]
    _seed_extra_eod_summaries(pop_sql, trade_dates[-16:-1])

    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, pop_sql, pop_duck, log_dir)
    app_mod = _load_and_wire_app_module(monkeypatch, dummy_st, pop_sql, pop_duck, log_dir)
    mgr = ui_common.get_sync_job_manager()
    monkeypatch.setattr(mgr, "is_running", lambda: busy_state["running"])
    monkeypatch.setattr(mgr, "submit_pipeline", _capture_submit)

    with get_history_connection(pop_duck, read_only=False) as conn:
        full_idx_df = conn.execute("SELECT * FROM index_daily_bars").df()
        full_bars_df = conn.execute("SELECT * FROM daily_bars").df()

    # 2a. Missing 2 of 4 benchmark indices (only sh000002 & sz399107 remain):
    #     - Distinguishes missing indices (`2/4 条`);
    #     - Main-board calculable results (600410), data date KPI & table `数据日`, and manual refresh button still show;
    #     - Empty filtered/high-threshold result does NOT falsely report `全市场暂无临近或触发严重异动`.
    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.execute("DELETE FROM index_daily_bars WHERE index_code IN ('sz399102', 'sh000688')")

    dummy_st.session_state["nav_workspace"] = "📊 每日盘后复盘"
    dummy_st.session_state["nav_subview_0"] = "anomaly"
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    dummy_st.dataframes.clear()
    dummy_st.figures.clear()
    dummy_st.metrics.clear()
    app_mod.main()

    idx_partial_alerts = [m for k, m in dummy_st.messages if k in ("warning", "info", "error")]
    assert len(idx_partial_alerts) == 1
    assert "基准指数 2/4 条" in idx_partial_alerts[0]
    assert "btn_refresh_bench_idx" in {b["key"] for b in dummy_st.buttons}
    assert any(lbl == "前复权计算基准日" and val == ui_common.fmt_date(latest_td) for lbl, val, _ in dummy_st.metrics)
    assert len(dummy_st.dataframes) == 1
    assert "数据日" in dummy_st.dataframes[0].columns
    assert "600410" in set(dummy_st.dataframes[0]["代码"].astype(str))
    assert len(dummy_st.figures) == 1

    # High threshold makes alerts_df empty while indices are incomplete -> MUST NOT emit `全市场暂无` success
    dummy_st.session_state["anom_min_10d"] = 99.0
    dummy_st.session_state["anom_min_30d"] = 199.0
    dummy_st.messages.clear()
    dummy_st.metrics.clear()
    app_mod.main()
    assert any(lbl == "前复权计算基准日" and val == ui_common.fmt_date(latest_td) for lbl, val, _ in dummy_st.metrics)
    assert not any("全市场暂无" in m for _, m in dummy_st.messages)
    assert any(k == "caption" and "当前可计算样本中暂未发现达到阈值的非 ST 个股" in m for k, m in dummy_st.messages)
    dummy_st.session_state.pop("anom_min_10d", None)
    dummy_st.session_state.pop("anom_min_30d", None)

    # Non-equivalent dedup: missing indices (`smart_gap`) + >7d daily-bars gap -> keep BOTH top_gap and readiness
    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date > ?", [trade_dates[-15]])
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    app_mod.main()
    both_btn_keys = {b["key"] for b in dummy_st.buttons}
    assert "top_gap_submit" in both_btn_keys
    assert "readiness_anomaly_submit" in both_btn_keys

    # Restore all 4 benchmark indices
    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.register("_restore_idx_df", full_idx_df)
        conn.execute("INSERT OR REPLACE INTO index_daily_bars SELECT * FROM _restore_idx_df")
        conn.unregister("_restore_idx_df")

    # 2b. Lagging daily bars (>7d gap: 14 missing trading days, 21 bulk days remaining):
    #     - Distinguishes daily-bars lag (`日线断档 14 天`), deduplicates top_gap_submit (equivalent adjustable backfill),
    #       preserves cached data date KPI, and submits user-adjusted 60d backfill via `app.main()`.
    dummy_st.session_state["readiness_anomaly_days"] = 60
    dummy_st.clicked_keys = {"readiness_anomaly_submit"}
    submitted.clear()
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    dummy_st.metrics.clear()
    app_mod.main()

    lag_btn_keys = {b["key"] for b in dummy_st.buttons}
    assert "top_gap_submit" not in lag_btn_keys
    assert "readiness_anomaly_submit" in lag_btn_keys
    lag_warnings = [m for k, m in dummy_st.messages if k == "warning"]
    assert len(lag_warnings) == 1
    assert "日线断档 14 天" in lag_warnings[0]
    assert any(lbl == "前复权计算基准日" and val == ui_common.fmt_date(trade_dates[-15]) for lbl, val, _ in dummy_st.metrics)
    assert not any(k == "success" and "全市场暂无" in m for k, m in dummy_st.messages)
    assert len(submitted) == 1
    lag_title, lag_opts, lag_kw = submitted[0]
    assert "60天" in lag_title
    assert lag_opts.history_mode == "recent_n_days"
    assert lag_opts.history_lookback_days == 60
    assert lag_opts.sync_eod is False
    assert lag_kw["trigger_source"] == "readiness_anomaly"
    dummy_st.clicked_keys.clear()
    dummy_st.session_state.pop("readiness_anomaly_days", None)

    # Busy-task lock on adjustable daily-gap readiness banner disables both selectbox and submit button
    busy_state["running"] = True
    submitted.clear()
    dummy_st.clicked_keys = {"readiness_anomaly_submit"}
    dummy_st.buttons.clear()
    dummy_st.selectboxes.clear()
    app_mod.main()
    assert any(sb["key"] == "readiness_anomaly_days" and sb["disabled"] is True for sb in dummy_st.selectboxes)
    assert any(b["key"] == "readiness_anomaly_submit" and b["disabled"] is True for b in dummy_st.buttons)
    assert submitted == []
    busy_state["running"] = False
    dummy_st.clicked_keys.clear()

    # 2c. Insufficient daily-bars window (<31 days, today covered):
    #     - Restore latest 10 days (10/31 days): distinguishes `日线仅 10/31 天`, deduplicates top_gap_submit,
    #       still renders calculable 10d alerts (300339/600410) + data date, and avoids false `全市场暂无` when empty.
    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.execute("DELETE FROM daily_bars")
        conn.register("_restore_bars_10d", full_bars_df[full_bars_df["trade_date"] >= trade_dates[-10]])
        conn.execute("INSERT INTO daily_bars SELECT * FROM _restore_bars_10d")
        conn.unregister("_restore_bars_10d")

    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    dummy_st.dataframes.clear()
    dummy_st.metrics.clear()
    app_mod.main()

    win_warnings = [m for k, m in dummy_st.messages if k == "warning"]
    assert len(win_warnings) == 1
    assert "日线仅 10/31 天" in win_warnings[0]
    assert "top_gap_submit" not in {b["key"] for b in dummy_st.buttons}
    assert any(lbl == "前复权计算基准日" and val == ui_common.fmt_date(latest_td) for lbl, val, _ in dummy_st.metrics)
    assert len(dummy_st.dataframes) == 1
    assert {"600410", "300339"} <= set(dummy_st.dataframes[0]["代码"].astype(str))

    # Empty alerts on insufficient 10/31d window also avoids reporting `全市场暂无`
    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.execute("UPDATE daily_bars SET open = 10.0, high = 10.1, low = 9.9, close = 10.0, preclose = 10.0, pct_chg = 0.0")
    dummy_st.messages.clear()
    app_mod.main()
    assert not any("全市场暂无" in m for _, m in dummy_st.messages)
    assert any(k == "caption" and "当前可计算样本中暂未发现达到阈值的非 ST 个股" in m for k, m in dummy_st.messages)

    # Tier-1 1-day daily_bars state (`1/31 天` with 4 indices cached): never falsely blames missing indices
    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date < ?", [latest_td])
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    app_mod.main()
    one_day_alerts = [m for k, m in dummy_st.messages if k in ("warning", "info", "error")]
    assert len(one_day_alerts) == 1
    assert "日线仅 1/31 天" in one_day_alerts[0]
    assert "尚未缓存 4 条监管对标基准指数" not in one_day_alerts[0]

    # Non-equivalent range check: if gap requires 90d (> 60d default on backfill_daily_60d), keep top_gap_submit
    rep_1d = evaluate_data_readiness(db_path=pop_sql, history_db_path=pop_duck)
    wide_gap_90d = DailyBarsGapStatus(
        target_date=latest_td,
        duckdb_max_date=latest_td,
        bulk_max_date=latest_td,
        gap_trading_days=75,
        daily_bar_stock_count=rep_1d.metrics.daily_bar_stock_count,
        today_covered=True,
        needs_manual_backfill=True,
        suggested_backfill_days=90,
        strategy_tier="tx_only_warn_backfill",
    )
    wide_hints = _build_view_hints(
        rep_1d.metrics,
        wide_gap_90d,
        overall_stage=rep_1d.overall_stage,
        is_cold_start=False,
        recommended_pack_id="short_term_standard",
    )
    wide_rep = DataReadinessReport(
        overall_stage=rep_1d.overall_stage,
        is_cold_start=False,
        recommended_pack_id="short_term_standard",
        metrics=rep_1d.metrics,
        gap_status=wide_gap_90d,
        view_hints=wide_hints,
    )
    monkeypatch.setattr(app_mod, "cached_data_readiness", lambda _fp: wide_rep)
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", lambda _fp: wide_rep)
    dummy_st.buttons.clear()
    app_mod.main()
    assert {"top_gap_submit", "readiness_anomaly_submit"} <= {b["key"] for b in dummy_st.buttons}
    monkeypatch.setattr(app_mod, "cached_data_readiness", ui_common.cached_data_readiness)
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", ui_common.cached_data_readiness)

    # Restore all 35 days of daily_bars -> workspace is now globally READY
    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.execute("DELETE FROM daily_bars")
        conn.register("_restore_full_bars", full_bars_df)
        conn.execute("INSERT INTO daily_bars SELECT * FROM _restore_full_bars")
        conn.unregister("_restore_full_bars")

    # 2d. Target-date missing-index fallback: global readiness is `ready`, but target date lacks index rows
    ready_rep = evaluate_data_readiness(db_path=pop_sql, history_db_path=pop_duck)
    assert ready_rep.get_hint("anomaly").status == "ready"
    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.execute("DELETE FROM index_daily_bars")
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", lambda _fp: ready_rep)
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    ui_tab_anomaly.render_anomaly_tab(load_day_data(latest_td, db_path=pop_sql), trade_date=latest_td, bypass_proxy=True)
    fallback_infos = [m for k, m in dummy_st.messages if k == "info"]
    assert len(fallback_infos) == 1
    assert "缺少 4 条监管对标基准指数" in fallback_infos[0]
    assert "btn_refresh_bench_idx" in {b["key"] for b in dummy_st.buttons}
    assert not any(k == "success" and "全市场暂无" in m for k, m in dummy_st.messages)

    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.register("_restore_idx_df2", full_idx_df)
        conn.execute("INSERT OR REPLACE INTO index_daily_bars SELECT * FROM _restore_idx_df2")
        conn.unregister("_restore_idx_df2")
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", ui_common.cached_data_readiness)

    # --- 3. Ready state via `app.main()`: prompt collapses, filters/table/chart & jump-to-K-line work ---
    readiness_reads: list[Any] = []

    def _counted_ready(db_fp, *a, **kw):
        readiness_reads.append(db_fp)
        return evaluate_data_readiness(db_path=pop_sql, history_db_path=pop_duck)

    monkeypatch.setattr(app_mod, "cached_data_readiness", _counted_ready)
    monkeypatch.setattr(ui_comp_readiness, "cached_data_readiness", _counted_ready)

    dummy_st.clicked_keys = {"btn_anom_open_kline"}
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    dummy_st.dataframes.clear()
    dummy_st.figures.clear()
    app_mod.main()

    ready_alerts = [m for k, m in dummy_st.messages if k in ("warning", "info", "error")]
    assert ready_alerts == [], f"Expected zero readiness alerts on ready anomaly view, got {ready_alerts}"
    assert not any(str(b["key"]).startswith("readiness_") for b in dummy_st.buttons)
    assert "btn_refresh_bench_idx" in {b["key"] for b in dummy_st.buttons}
    assert len(dummy_st.dataframes) >= 1
    # 1 anomaly 5-day bar chart + 1 K-line figure opened inside the global modal
    assert len(dummy_st.figures) == 2
    assert any(b["key"] and str(b["key"]).startswith("dlg_sync_btn_") for b in dummy_st.buttons)
    assert "_kline_dialog_open" not in dummy_st.session_state
    assert len(readiness_reads) == 1, f"Expected 1 full readiness read even when opening K-line modal, got {len(readiness_reads)}"

    # Ready state on a quiet market emits conservative calculable-sample notice (never over-claiming full-market zero anomalies)
    with get_history_connection(pop_duck, read_only=False) as conn:
        conn.execute("UPDATE daily_bars SET open = 10.0, high = 10.1, low = 9.9, close = 10.0, preclose = 10.0, pct_chg = 0.0")
    dummy_st.clicked_keys.clear()
    dummy_st.messages.clear()
    app_mod.main()
    assert not any("全市场暂无" in m for _, m in dummy_st.messages)
    assert any(k == "info" and "当前可计算样本中暂未发现达到阈值的非 ST 个股" in m for k, m in dummy_st.messages)

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_phase4b_batch2_kline_dialog_market_gap_single_stock_historical_and_zero_full_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Cover K-line modal market gap vs single-stock gap, historical cutoff, independent keys, trades embed & zero full read/network."""
    import src.common.tx_quotes as tx_quotes_mod
    from src.data_readiness import evaluate_data_readiness
    import src.fetcher as fetcher_mod
    from src.history_store import get_history_connection
    import src.history_sync as history_sync_mod
    import src.kline_engine as kline_engine_mod

    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    sql_db = tmp_path / "dlg_market.db"
    duck_db = tmp_path / "dlg_history.duckdb"
    log_dir = tmp_path / "logs"
    trade_dates = _seed_golden_market(sql_db, duck_db)
    latest_td = trade_dates[-1]
    _seed_extra_eod_summaries(sql_db, trade_dates[-20:-1])
    golden_clock = datetime.strptime(latest_td, "%Y%m%d").replace(hour=18, minute=0, second=0)

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)
    monkeypatch.setattr(ui_stock_viewer, "_current_pipeline_end_dt", lambda: golden_clock)
    app_mod = _load_and_wire_app_module(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    # Use auto_fetch_live=True like production ui.common while strictly blocking any outbound network call
    def _forbid_network(*args, **kwargs):
        raise AssertionError("Unexpected outbound network call while opening K-line dialog")

    monkeypatch.setattr(kline_engine_mod, "fetch_tx_live_bar", _forbid_network)
    monkeypatch.setattr(tx_quotes_mod, "fetch_tx_live_bar", _forbid_network)
    monkeypatch.setattr(history_sync_mod, "get_recent_trade_dates", _forbid_network)
    monkeypatch.setattr(fetcher_mod, "get_recent_trade_dates", _forbid_network)
    monkeypatch.setattr(
        ui_common,
        "cached_stock_kline_bundle",
        lambda code, as_of, bp, _fp: kline_engine_mod.load_stock_kline_bundle(
            code,
            as_of_date=as_of,
            auto_fetch_live=True,
            bypass_proxy=bp,
            db_path=sql_db,
            history_db_path=duck_db,
        ),
    )
    monkeypatch.setattr(ui_stock_viewer, "cached_stock_kline_bundle", ui_common.cached_stock_kline_bundle)

    readiness_calls: list[Any] = []

    def _counted_readiness(db_fp, *a, **kw):
        readiness_calls.append(db_fp)
        return evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)

    for mod in (ui_common, ui_comp_readiness, app_mod):
        monkeypatch.setattr(mod, "cached_data_readiness", _counted_readiness)

    submitted_pipelines: list[tuple[str, Any, dict[str, Any]]] = []
    single_stock_syncs: list[str] = []
    busy_state = {"running": False}
    mgr = ui_common.get_sync_job_manager()
    monkeypatch.setattr(mgr, "is_running", lambda: busy_state["running"])

    def _capture_pipeline(title, options, **kwargs):
        submitted_pipelines.append((title, options, kwargs))
        return True, SimpleNamespace(title=title)

    monkeypatch.setattr(mgr, "submit_pipeline", _capture_pipeline)
    monkeypatch.setattr(
        ui_stock_viewer,
        "sync_single_stock_recent_bars",
        lambda code, **kw: (single_stock_syncs.append(str(code)) or (12, latest_td)),
    )

    with get_history_connection(duck_db, read_only=False) as conn:
        full_bars_df = conn.execute("SELECT * FROM daily_bars").df()

    # --- 1. Market-wide >7d gap (14 missing days, even when viewed stock 600410 itself is up-to-date) ---
    with get_history_connection(duck_db, read_only=False) as conn:
        conn.execute(
            "DELETE FROM daily_bars WHERE trade_date > ? AND code != '600410'",
            [trade_dates[-15]],
        )

    # Render from unwired `custom_themes` via `app.main()` with dialog requested:
    # - Main page renders `top_gap_*` AND modal renders `dlg_gap_*` (independent widget keys, zero duplicate key collision);
    # - `600410` itself shows secondary `🔄 刷新该股最新日线` while modal shows full-market 14d gap banner;
    # - Zero full readiness report reads and zero network calls!
    dummy_st.session_state.update(nav_workspace="🐉 题材与龙头", nav_subview_1="custom_themes")
    ui_stock_viewer.request_stock_kline_dialog("600410", source="测试弹窗")
    dummy_st.session_state["dlg_gap_days"] = 60
    dummy_st.clicked_keys = {"dlg_gap_submit"}
    readiness_calls.clear()
    submitted_pipelines.clear()
    single_stock_syncs.clear()
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    dummy_st.figures.clear()
    app_mod.main()

    assert readiness_calls == [], f"Opening K-line dialog on unwired page must not read full readiness report: {readiness_calls}"
    btn_by_key = {b["key"]: b for b in dummy_st.buttons if b["key"]}
    assert "top_gap_submit" in btn_by_key
    assert "dlg_gap_submit" in btn_by_key
    assert "dlg_sync_btn_600410" in btn_by_key
    assert "🔄 刷新该股最新日线" in btn_by_key["dlg_sync_btn_600410"]["label"]
    assert len(submitted_pipelines) == 1
    dlg_title, dlg_opts, dlg_kw = submitted_pipelines[0]
    assert "近60天" in dlg_title
    assert dlg_opts.history_mode == "recent_n_days"
    assert dlg_opts.history_lookback_days == 60
    assert dlg_opts.sync_eod is False
    assert dlg_kw["trigger_source"] == "dlg_gap_backfill"
    assert single_stock_syncs == []
    assert len(dummy_st.figures) >= 1

    # Next rerun without new dialog trigger keeps modal closed (`_kline_dialog_open` was consumed)
    dummy_st.clicked_keys.clear()
    dummy_st.buttons.clear()
    app_mod.main()
    assert "dlg_gap_submit" not in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert readiness_calls == []

    # A real ladder row selection opens the same modal without a second full report.
    dummy_st.session_state.update(nav_workspace="📊 每日盘后复盘", nav_subview_0="relay")
    dataframe = dummy_st.dataframe

    def select_leader(data, **kwargs):
        event = dataframe(data, **kwargs)
        if kwargs.get("key") == "tbl_relay_tier_6":
            return SimpleNamespace(selection={"rows": [0]})
        return event

    monkeypatch.setattr(dummy_st, "dataframe", select_leader)
    dummy_st.buttons.clear()
    app_mod.main()
    assert len(readiness_calls) == 1
    assert {"top_gap_submit", "dlg_gap_submit", "dlg_sync_btn_600410"} <= {b["key"] for b in dummy_st.buttons}
    assert len(submitted_pipelines) == 1
    readiness_calls.clear()

    # Busy-task lock disables modal full-market backfill widgets and prevents submission
    busy_state["running"] = True
    submitted_pipelines.clear()
    ui_stock_viewer.request_stock_kline_dialog("600410", source="测试弹窗")
    dummy_st.clicked_keys = {"dlg_gap_submit"}
    dummy_st.buttons.clear()
    dummy_st.selectboxes.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=latest_td, bypass_proxy=True)
    assert any(sb["key"] == "dlg_gap_days" and sb["disabled"] is True for sb in dummy_st.selectboxes)
    assert any(b["key"] == "dlg_gap_submit" and b["disabled"] is True for b in dummy_st.buttons)
    assert submitted_pipelines == []
    assert readiness_calls == []
    busy_state["running"] = False
    dummy_st.clicked_keys.clear()

    # --- 2. Historical cutoff date (`as_of_date`) suppresses post-cutoff market-wide gaps ---
    # (a) Historical date <= bulk_max_date (`trade_dates[-16]` <= `trade_dates[-15]`): 0 missing days as of cutoff
    ui_stock_viewer.request_stock_kline_dialog("000158", source="历史复盘")
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=trade_dates[-16], bypass_proxy=True)
    assert "dlg_gap_submit" not in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert not any(k == "warning" and "历史日线底座断档" in m for k, m in dummy_st.messages)

    # (b) Historical date with only 3 missing days <=7 (`trade_dates[-12]` vs `bulk_max_date = trade_dates[-15]`):
    #     ignores the remaining 11 post-cutoff missing days and suppresses >7d manual backfill banner
    ui_stock_viewer.request_stock_kline_dialog("000158", source="历史复盘")
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=trade_dates[-12], bypass_proxy=True)
    assert "dlg_gap_submit" not in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert not any(k == "warning" and "历史日线底座断档" in m for k, m in dummy_st.messages)

    # --- 3. Single-stock gap ONLY (full market up-to-date, only `000158` lags by 6 days) ---
    with get_history_connection(duck_db, read_only=False) as conn:
        conn.execute("DELETE FROM daily_bars")
        conn.register("_restore_all_bars", full_bars_df)
        conn.execute("INSERT INTO daily_bars SELECT * FROM _restore_all_bars")
        conn.unregister("_restore_all_bars")
        conn.execute(
            "DELETE FROM daily_bars WHERE code = '000158' AND trade_date > ?",
            [trade_dates[-7]],
        )

    ui_stock_viewer.request_stock_kline_dialog("000158", source="单股缺口测试")
    dummy_st.clicked_keys = {"dlg_sync_btn_000158"}
    submitted_pipelines.clear()
    single_stock_syncs.clear()
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    readiness_calls.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=latest_td, bypass_proxy=True)

    single_btn_keys = {b["key"]: b for b in dummy_st.buttons if b["key"]}
    assert "dlg_gap_submit" not in single_btn_keys
    assert not any(k == "warning" and "历史日线底座断档" in m for k, m in dummy_st.messages)
    assert "dlg_sync_btn_000158" in single_btn_keys
    assert "⚡ 一键补齐该股近 20 日线" in single_btn_keys["dlg_sync_btn_000158"]["label"]
    assert any(k == "caption" and "滞后 6 个交易日" in m for k, m in dummy_st.messages)
    assert single_stock_syncs == ["000158"]
    assert submitted_pipelines == []
    assert readiness_calls == []

    # --- 4. Embedded K-line inside `ui/tab_trades.py` preserves original behavior without `dlg_gap_*` widgets ---
    with get_history_connection(duck_db, read_only=False) as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date > ?", [trade_dates[-15]])
    dummy_st.clicked_keys.clear()
    dummy_st.buttons.clear()
    dummy_st.figures.clear()
    readiness_calls.clear()
    ui_tab_trades.render_trades_tab()
    trades_btn_keys = {b["key"] for b in dummy_st.buttons if b["key"]}
    assert "dlg_gap_submit" not in trades_btn_keys
    assert any(str(k).startswith("tr_") and "_sync_btn_" in str(k) for k in trades_btn_keys)
    assert len(dummy_st.figures) >= 1
    assert readiness_calls == []

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_phase4b_batch2_p1_1_target_date_partial_benchmark_and_filter_empty_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-1 regression on real temp DuckDB/SQLite + real scan & readiness engines:
    deleting 1 target-date benchmark row (e.g. STAR sh000688) or filtering by today's ZT pool must NEVER falsely claim market-wide zero anomalies."""
    from src.anomaly_monitor import BENCHMARK_INDICES, scan_market_severe_anomalies
    from src.data_readiness import evaluate_data_readiness
    from src.db import get_connection
    from src.history_store import (
        get_history_connection,
        upsert_daily_bars,
        upsert_index_daily_bars,
        upsert_stock_meta,
    )
    from src.history_sync import annotate_bars_limit_and_lianban

    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    sql_db = tmp_path / "p1_1_market.db"
    duck_db = tmp_path / "p1_1_history.duckdb"
    log_dir = tmp_path / "logs"
    init_db(sql_db)
    init_history_db(duck_db)

    dates40 = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-10-15", periods=40)]
    target_td = dates40[-1]
    _seed_extra_eod_summaries(sql_db, dates40[-15:])

    upsert_stock_meta(
        pd.DataFrame(
            [
                {
                    "code": "688001",
                    "bs_code": "sh.688001",
                    "name": "科创样本",
                    "industry": "半导体",
                    "board": "STAR",
                    "limit_pct": 20.0,
                }
            ]
        ),
        db_path=duck_db,
    )

    def _build_stock_bars(code: str, spike_last_day: bool) -> pd.DataFrame:
        rows: list[dict[str, Any]] = []
        px = 10.0
        for idx, td in enumerate(dates40):
            pre = px
            cls = round(pre * 2.10, 2) if (spike_last_day and idx == len(dates40) - 1) else 10.0
            pct = round((cls / pre - 1.0) * 100.0, 2)
            rows.append(
                {
                    "trade_date": td,
                    "code": code,
                    "open": cls,
                    "high": cls,
                    "low": cls,
                    "close": cls,
                    "preclose": pre,
                    "volume": 500_000.0,
                    "amount": cls * 500_000.0,
                    "turnover": 6.0,
                    "pct_chg": pct,
                    "is_st": 0,
                    "tradestatus": 1,
                }
            )
            px = cls
        return annotate_bars_limit_and_lianban(pd.DataFrame(rows))

    upsert_daily_bars(_build_stock_bars("688001", spike_last_day=True), db_path=duck_db)
    upsert_index_daily_bars(
        pd.DataFrame(
            [
                {"trade_date": td, "index_code": ic, "close": 1000.0, "pct_chg": 0.0}
                for ic in BENCHMARK_INDICES
                for td in dates40
            ]
        ),
        db_path=duck_db,
    )

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)
    app_mod = _load_and_wire_app_module(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    readiness_calls: list[Any] = []

    def _counted_readiness(db_fp, *a, **kw):
        readiness_calls.append(db_fp)
        return evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)

    for mod in (ui_common, ui_comp_readiness, app_mod):
        monkeypatch.setattr(mod, "cached_data_readiness", _counted_readiness)

    # 1. Complete data: global readiness is ready, 688001 triggers alert (count == 1)
    dummy_st.session_state["nav_workspace"] = "📊 每日盘后复盘"
    dummy_st.session_state["nav_subview_0"] = "anomaly"
    readiness_calls.clear()
    dummy_st.messages.clear()
    dummy_st.dataframes.clear()
    app_mod.main()
    assert len(readiness_calls) == 1
    assert len(dummy_st.dataframes) == 1
    assert list(dummy_st.dataframes[0]["代码"].astype(str)) == ["688001"]
    assert [m for k, m in dummy_st.messages if k in ("warning", "error")] == []

    # 2. Delete ONLY target_td's STAR benchmark row (`sh000688`):
    #    Real readiness stays `ready`, real scan has `has_index_data=True, scanned_stocks=1, alerts_df=empty`,
    #    yet UI MUST NOT display `全市场暂无临近或触发严重异动`, and MUST identify missing `科创50(sh000688)`.
    with get_history_connection(duck_db, read_only=False) as conn:
        conn.execute(
            "DELETE FROM index_daily_bars WHERE index_code = 'sh000688' AND trade_date = ?",
            [target_td],
        )

    raw_rep = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)
    raw_scan = scan_market_severe_anomalies(as_of_date=target_td, db_path=sql_db, history_db_path=duck_db)
    assert raw_rep.get_hint("anomaly").status == "ready"
    assert raw_scan.has_index_data is True
    assert raw_scan.scanned_stocks == 1
    assert raw_scan.alerts_df.empty

    readiness_calls.clear()
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    dummy_st.dataframes.clear()
    dummy_st.metrics.clear()
    app_mod.main()

    assert len(readiness_calls) == 1
    assert not any(k == "success" and "全市场暂无" in m for k, m in dummy_st.messages)
    assert any(k == "warning" and "科创50(sh000688)" in m for k, m in dummy_st.messages)
    assert any(k == "caption" and "当前可计算样本中暂未发现" in m for k, m in dummy_st.messages)
    assert "btn_refresh_bench_idx" in {b["key"] for b in dummy_st.buttons}
    assert any(lbl == "前复权计算基准日" and val == ui_common.fmt_date(target_td) for lbl, val, _ in dummy_st.metrics)

    # 3. Partial benchmark missing while another board (`600410` 沪主板) has a valid alert:
    #    Warning names missing `科创50(sh000688)`, AND `600410`'s alert table, chart, data date & refresh button still render.
    upsert_stock_meta(
        pd.DataFrame(
            [
                {
                    "code": "600410",
                    "bs_code": "sh.600410",
                    "name": "主板样本",
                    "industry": "软件",
                    "board": "MAIN",
                    "limit_pct": 10.0,
                }
            ]
        ),
        db_path=duck_db,
    )
    upsert_daily_bars(_build_stock_bars("600410", spike_last_day=True), db_path=duck_db)

    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    dummy_st.dataframes.clear()
    dummy_st.figures.clear()
    dummy_st.metrics.clear()
    app_mod.main()

    assert any(k == "warning" and "科创50(sh000688)" in m for k, m in dummy_st.messages)
    assert len(dummy_st.dataframes) == 1
    assert list(dummy_st.dataframes[0]["代码"].astype(str)) == ["600410"]
    assert "数据日" in dummy_st.dataframes[0].columns
    assert len(dummy_st.figures) == 1
    assert "btn_refresh_bench_idx" in {b["key"] for b in dummy_st.buttons}
    assert any(lbl == "前复权计算基准日" and val == ui_common.fmt_date(target_td) for lbl, val, _ in dummy_st.metrics)

    # 4. Restore `sh000688` on target_td -> data is 100% complete again:
    #    Check `only_today_zt` filter empty-result semantics (both when zt_pool is empty and when zt_pool has non-matching code)
    upsert_index_daily_bars(
        pd.DataFrame([{"trade_date": target_td, "index_code": "sh000688", "close": 1000.0, "pct_chg": 0.0}]),
        db_path=duck_db,
    )

    dummy_st.session_state["anom_only_zt"] = True
    dummy_st.messages.clear()
    dummy_st.dataframes.clear()
    app_mod.main()
    assert dummy_st.dataframes == []
    assert not any(k == "success" and "全市场暂无" in m for k, m in dummy_st.messages)
    assert any(k == "info" and "仅看今日涨停/连板股" in m for k, m in dummy_st.messages)

    with get_connection(sql_db) as conn:
        conn.execute(
            """
            INSERT INTO zt_pool (
                trade_date, code, name, pct_chg, close_price, amount, float_mv, total_mv,
                turnover_rate, seal_amount, first_seal_time, last_seal_time, bomb_count, limit_stat, lianban_count, industry
            ) VALUES (?, '000158', '今日首板股', 10.0, 11.0, 1e8, 5e9, 5e9, 5.0, 5e7, '093500', '093500', 0, '1/1', 1, '软件')
            """,
            (target_td,),
        )
        conn.commit()
    dummy_st.messages.clear()
    dummy_st.dataframes.clear()
    app_mod.main()
    assert dummy_st.dataframes == []
    assert not any(k == "success" and "全市场暂无" in m for k, m in dummy_st.messages)
    assert any(k == "info" and "仅看今日涨停/连板股" in m and "2 只异动候选" in m for k, m in dummy_st.messages)
    dummy_st.session_state["anom_only_zt"] = False

    # 5. Quiet market across all 4 boards -> conservative calculable-sample notice, never `全市场暂无`
    upsert_daily_bars(_build_stock_bars("688001", spike_last_day=False), db_path=duck_db)
    upsert_daily_bars(_build_stock_bars("600410", spike_last_day=False), db_path=duck_db)
    dummy_st.messages.clear()
    app_mod.main()
    assert [m for k, m in dummy_st.messages if k in ("warning", "error")] == []
    assert not any("全市场暂无" in m for _, m in dummy_st.messages)
    assert any(k == "info" and "当前可计算样本中暂未发现达到阈值的非 ST 个股" in m for k, m in dummy_st.messages)

    # 6. Round 2 P1-1a: 10 stocks × 40 days × 4 indices where ONLY `688001` (+15% × 4 days) alerts;
    #    deleting ONLY `688001`'s target-date daily_bars row (9/10 >= 90%, readiness still `ready`) MUST NOT declare market-wide zero anomalies.
    extra_codes = [f"600{101 + i:03d}" for i in range(8)]
    upsert_stock_meta(
        pd.DataFrame(
            [
                {"code": c, "bs_code": f"sh.{c}", "name": f"样本{c}", "industry": "软件", "board": "MAIN", "limit_pct": 10.0}
                for c in extra_codes
            ]
        ),
        db_path=duck_db,
    )
    upsert_daily_bars(_make_flat_bars(extra_codes, dates40), db_path=duck_db)

    star_4d_rows: list[dict[str, Any]] = []
    px = 10.0
    for idx, td in enumerate(dates40):
        pre = px
        cls = round(pre * 1.15, 2) if idx >= len(dates40) - 4 else 10.0
        star_4d_rows.append(
            {
                "trade_date": td,
                "code": "688001",
                "open": cls,
                "high": cls,
                "low": cls,
                "close": cls,
                "preclose": pre,
                "volume": 400_000.0,
                "amount": cls * 400_000.0,
                "turnover": 5.0,
                "pct_chg": round((cls / pre - 1.0) * 100.0, 2),
                "is_st": 0,
                "tradestatus": 1,
            }
        )
        px = cls
    star_4d_df = annotate_bars_limit_and_lianban(pd.DataFrame(star_4d_rows))
    upsert_daily_bars(star_4d_df, db_path=duck_db)

    full10_scan = scan_market_severe_anomalies(as_of_date=target_td, db_path=sql_db, history_db_path=duck_db)
    assert full10_scan.scanned_stocks == 10
    assert len(full10_scan.alerts_df) == 1

    with get_history_connection(duck_db, read_only=False) as conn:
        conn.execute("DELETE FROM daily_bars WHERE code = '688001' AND trade_date = ?", [target_td])
    miss1_rep = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)
    miss1_scan = scan_market_severe_anomalies(as_of_date=target_td, db_path=sql_db, history_db_path=duck_db)
    assert miss1_rep.get_hint("anomaly").status == "ready"
    assert miss1_scan.scanned_stocks == 9
    assert miss1_scan.alerts_df.empty

    readiness_calls.clear()
    dummy_st.messages.clear()
    dummy_st.dataframes.clear()
    app_mod.main()
    assert len(readiness_calls) == 1
    assert not any("全市场暂无" in m for _, m in dummy_st.messages)
    assert any(k == "info" and "当前可计算样本中暂未发现达到阈值的非 ST 个股" in m and "9 股" in m for k, m in dummy_st.messages)

    # 7. Round 2 P1-1b: Mid-render DB update between scan (missing target-date sh000688 -> 0 alerts)
    #    and coverage probe (sh000688 written back before probe runs) MUST detect fingerprint drift and never stitch false completion.
    upsert_daily_bars(star_4d_df, db_path=duck_db)
    with get_history_connection(duck_db, read_only=False) as conn:
        conn.execute("DELETE FROM index_daily_bars WHERE index_code = 'sh000688' AND trade_date = ?", [target_td])

    orig_scan_fn = ui_tab_anomaly.cached_scan_severe_anomalies

    def _scan_with_concurrent_index_restore(as_of, m10, m30, fp):
        res = orig_scan_fn(as_of, m10, m30, fp)
        upsert_index_daily_bars(
            pd.DataFrame([{"trade_date": target_td, "index_code": "sh000688", "close": 1000.0, "pct_chg": 0.0}]),
            db_path=duck_db,
        )
        return res

    monkeypatch.setattr(ui_tab_anomaly, "cached_scan_severe_anomalies", _scan_with_concurrent_index_restore)
    readiness_calls.clear()
    dummy_st.messages.clear()
    dummy_st.dataframes.clear()
    app_mod.main()
    monkeypatch.setattr(ui_tab_anomaly, "cached_scan_severe_anomalies", orig_scan_fn)

    assert len(readiness_calls) == 1
    assert not any("全市场暂无" in m for _, m in dummy_st.messages)
    assert any(k == "caption" and "扫描期间发生更新" in m for k, m in dummy_st.messages)
    assert any(k == "caption" and "当前可计算样本中暂未发现达到阈值的非 ST 个股" in m for k, m in dummy_st.messages)

    # 8. Round 3 P2-2: Coverage probe read failure (`probed=False`) with UNCHANGED DB fingerprint
    #    MUST report `本次未能核实目标日数据覆盖` (NEVER `扫描期间发生更新`), keeping calculable alerts & conservative empty copy.
    orig_cov_fn = ui_tab_anomaly._cached_target_anomaly_coverage
    monkeypatch.setattr(
        ui_tab_anomaly,
        "_cached_target_anomaly_coverage",
        lambda _as_of, _fp: {"probed": False, "target_date": target_td, "duckdb_max_date": ""},
    )

    # 8a. Calculable alert (`688001`) still renders alongside accurate unverified-coverage caption
    dummy_st.messages.clear()
    dummy_st.dataframes.clear()
    dummy_st.figures.clear()
    dummy_st.buttons.clear()
    app_mod.main()
    assert not any("扫描期间发生更新" in m for _, m in dummy_st.messages)
    assert any(k == "caption" and "本次未能核实目标日数据覆盖" in m for k, m in dummy_st.messages)
    assert len(dummy_st.dataframes) == 1
    assert list(dummy_st.dataframes[0]["代码"].astype(str)) == ["688001"]
    assert len(dummy_st.figures) == 1
    assert "btn_refresh_bench_idx" in {b["key"] for b in dummy_st.buttons}

    # 8b. Empty calculable sample under probe failure preserves conservative sample-scoped wording
    upsert_daily_bars(_make_flat_bars(["688001"], dates40), db_path=duck_db)
    dummy_st.messages.clear()
    dummy_st.dataframes.clear()
    app_mod.main()
    monkeypatch.setattr(ui_tab_anomaly, "_cached_target_anomaly_coverage", orig_cov_fn)
    assert dummy_st.dataframes == []
    assert not any("扫描期间发生更新" in m for _, m in dummy_st.messages)
    assert not any("全市场暂无" in m for _, m in dummy_st.messages)
    assert any(k == "caption" and "本次未能核实目标日数据覆盖" in m for k, m in dummy_st.messages)
    assert any(k == "caption" and "当前可计算样本中暂未发现达到阈值的非 ST 个股" in m for k, m in dummy_st.messages)

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def _make_flat_bars(codes: list[str], dates: list[str], *, close: float = 10.0) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "trade_date": td,
                "code": c,
                "open": close,
                "high": round(close * 1.02, 2),
                "low": round(close * 0.98, 2),
                "close": close,
                "preclose": close,
                "volume": 200_000.0,
                "amount": close * 200_000.0,
                "turnover": 2.0,
                "pct_chg": 0.0,
                "is_st": 0,
                "tradestatus": 1,
            }
            for td in dates
            for c in codes
        ]
    )


def test_phase4b_batch2_p1_2_kline_dialog_interior_and_out_of_window_gaps_vs_trailing_backfill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-2 & Round-2 P2-1B/P2-2 regression: deterministic clock, interior/out-of-window gaps,
    checkpoint read OSError guard, and zero-checkpoint vs older-checkpoint trailing backfill."""
    from src.history_store import (
        get_history_connection,
        load_sync_checkpoints,
        update_sync_checkpoints,
        upsert_daily_bars,
        upsert_stock_meta,
    )

    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    # Single deterministic reference clock used across data generation, UI window checks, and assertions
    pipe_end_dt = datetime(2026, 12, 14, 18, 0, 0)
    monkeypatch.setattr(ui_stock_viewer, "_current_pipeline_end_dt", lambda: pipe_end_dt)

    sql_db = tmp_path / "p1_2_market.db"
    duck_db = tmp_path / "p1_2_history.duckdb"
    log_dir = tmp_path / "logs"
    init_db(sql_db)
    init_history_db(duck_db)

    cal40 = [d.strftime("%Y%m%d") for d in pd.bdate_range(end=pipe_end_dt.date(), periods=40)]
    codes = [f"600{100 + i:03d}" for i in range(6)]
    upsert_stock_meta(
        pd.DataFrame(
            [
                {"code": c, "bs_code": f"sh.{c}", "name": f"测试股{i}", "industry": "软件", "board": "MAIN", "limit_pct": 10.0}
                for i, c in enumerate(codes)
            ]
        ),
        db_path=duck_db,
    )
    _seed_extra_eod_summaries(sql_db, cal40)

    all_bars = _make_flat_bars(codes, cal40)
    upsert_daily_bars(all_bars, db_path=duck_db)

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    submitted_pipelines: list[tuple[str, Any, dict[str, Any]]] = []
    single_stock_syncs: list[str] = []
    busy_state = {"running": False}
    mgr = ui_common.get_sync_job_manager()
    monkeypatch.setattr(mgr, "is_running", lambda: busy_state["running"])
    monkeypatch.setattr(
        mgr,
        "submit_pipeline",
        lambda title, opts, **kw: (submitted_pipelines.append((title, opts, kw)) or (True, SimpleNamespace(title=title))),
    )
    monkeypatch.setattr(
        ui_stock_viewer,
        "sync_single_stock_recent_bars",
        lambda code, **kw: (single_stock_syncs.append(str(code)) or (8, cal40[-1])),
    )

    # --- 1. Historical cutoff with 11-day interior gap (`cal40[10..20]`) while latest snapshot (`cal40[-1]`)
    #        and stock `sync_checkpoint`s are already at `cal40[-1]` -> MUST NOT show misleading 1-click button ---
    interior_missing = cal40[10:21]  # 11 trading days > 7
    hist_cutoff = cal40[22]
    with get_history_connection(duck_db, read_only=False) as conn:
        conn.execute(
            "DELETE FROM daily_bars WHERE trade_date >= ? AND trade_date <= ?",
            [interior_missing[0], interior_missing[-1]],
        )
    update_sync_checkpoints([(c, cal40[-1], len(cal40)) for c in codes], db_path=duck_db)

    ui_stock_viewer.request_stock_kline_dialog(codes[0], source="内部断档测试")
    dummy_st.clicked_keys = {"dlg_gap_submit"}
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    dummy_st.selectboxes.clear()
    submitted_pipelines.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=hist_cutoff, bypass_proxy=True)

    assert "dlg_gap_submit" not in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert not any(sb["key"] == "dlg_gap_days" for sb in dummy_st.selectboxes)
    assert submitted_pipelines == []
    interior_warnings = [m for k, m in dummy_st.messages if k == "warning"]
    assert len(interior_warnings) == 1
    assert "历史内部日线断档 11 个交易日" in interior_warnings[0]
    assert ui_common.fmt_date(interior_missing[0]) in interior_warnings[0]
    assert ui_common.fmt_date(interior_missing[-1]) in interior_warnings[0]
    assert "强力修补窗口内缺口 (忽略断点)" in interior_warnings[0]
    assert f"dlg_sync_btn_{codes[0]}" in {b["key"] for b in dummy_st.buttons if b["key"]}

    # --- 2. Historical missing range outside the 90-trading-day recent lookback window -> MUST NOT show 1-click button ---
    old_sql = tmp_path / "p1_2_old_market.db"
    old_duck = tmp_path / "p1_2_old_history.duckdb"
    init_db(old_sql)
    init_history_db(old_duck)
    old_end = (pipe_end_dt - timedelta(days=175)).date()
    cal_old = [d.strftime("%Y%m%d") for d in pd.bdate_range(end=old_end, periods=20)]
    upsert_stock_meta(
        pd.DataFrame(
            [{"code": c, "bs_code": f"sh.{c}", "name": f"老样本{i}", "industry": "软件", "board": "MAIN", "limit_pct": 10.0} for i, c in enumerate(codes)]
        ),
        db_path=old_duck,
    )
    _seed_extra_eod_summaries(old_sql, cal_old)
    upsert_daily_bars(_make_flat_bars(codes, cal_old[:5]), db_path=old_duck)
    assert ui_stock_viewer._pipeline_lookback_covers_date(90, cal_old[5], pipe_end_dt=pipe_end_dt) is False

    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, old_sql, old_duck, log_dir)
    old_mgr = ui_common.get_sync_job_manager()
    monkeypatch.setattr(old_mgr, "is_running", lambda: busy_state["running"])
    monkeypatch.setattr(
        old_mgr,
        "submit_pipeline",
        lambda title, opts, **kw: (submitted_pipelines.append((title, opts, kw)) or (True, SimpleNamespace(title=title))),
    )

    ui_stock_viewer.request_stock_kline_dialog(codes[0], source="超窗口测试")
    dummy_st.clicked_keys = {"dlg_gap_submit"}
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    submitted_pipelines.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=cal_old[-1], bypass_proxy=True)

    assert "dlg_gap_submit" not in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert submitted_pipelines == []
    out_warnings = [m for k, m in dummy_st.messages if k == "warning"]
    assert len(out_warnings) == 1
    assert "超出近期快捷回溯范围" in out_warnings[0]
    assert ui_common.fmt_date(cal_old[5]) in out_warnings[0]
    assert "1–3 年完整回测底座" in out_warnings[0]

    # --- 3. Checkpoint read failure (`OSError`) vs normal zero-checkpoint & older-checkpoint trailing backfill ---
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)
    mgr = ui_common.get_sync_job_manager()
    monkeypatch.setattr(mgr, "is_running", lambda: busy_state["running"])
    monkeypatch.setattr(
        mgr,
        "submit_pipeline",
        lambda title, opts, **kw: (submitted_pipelines.append((title, opts, kw)) or (True, SimpleNamespace(title=title))),
    )

    with get_history_connection(duck_db, read_only=False) as conn:
        conn.execute("DELETE FROM daily_bars")
        conn.execute("DELETE FROM sync_checkpoint")
    upsert_daily_bars(all_bars[all_bars["trade_date"] <= cal40[-15]].copy(), db_path=duck_db)
    earliest_trailing_missing = cal40[-14]  # 14 missing trading days

    # 3a. Normal empty checkpoints (`{}`) -> legitimate recent trailing backfill IS allowed
    ui_stock_viewer.request_stock_kline_dialog(codes[0], source="无断点尾部断档")
    dummy_st.clicked_keys = {"dlg_gap_submit"}
    submitted_pipelines.clear()
    dummy_st.buttons.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=cal40[-1], bypass_proxy=True)
    assert "dlg_gap_submit" in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert len(submitted_pipelines) == 1

    # 3b. Checkpoints already at `cal40[-1]` normally block shortcut; if `load_sync_checkpoints` raises OSError,
    #     UI MUST NOT silently treat exception as `{}` or submit unconfirmed shortcut task, and MUST expose retry + Sync Center guidance.
    update_sync_checkpoints([(c, cal40[-1], 40) for c in codes], db_path=duck_db)
    orig_load_cps = ui_stock_viewer.load_sync_checkpoints
    ui_stock_viewer.request_stock_kline_dialog(codes[0], source="最新断点阻断")
    dummy_st.clicked_keys = {"dlg_gap_submit"}
    submitted_pipelines.clear()
    dummy_st.buttons.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=cal40[-1], bypass_proxy=True)
    assert "dlg_gap_submit" not in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert submitted_pipelines == []

    cp_state = {"fail": True, "calls": 0}

    def _flaky_checkpoints(*_a, **_kw):
        cp_state["calls"] += 1
        if cp_state["fail"]:
            raise OSError("checkpoint table locked")
        return orig_load_cps(*_a, **_kw)

    monkeypatch.setattr(ui_stock_viewer, "load_sync_checkpoints", _flaky_checkpoints)
    update_sync_checkpoints([(c, cal40[-15], 26) for c in codes], db_path=duck_db)

    # Initial open consumes `_kline_dialog_open` and shows unverified checkpoint warning + retry button
    ui_stock_viewer.request_stock_kline_dialog(codes[0], source="断点读取失败")
    dummy_st.clicked_keys = {"dlg_gap_submit"}
    submitted_pipelines.clear()
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    dummy_st.selectboxes.clear()
    dummy_st.reruns.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=cal40[-1], bypass_proxy=True)
    assert "_kline_dialog_open" not in dummy_st.session_state
    assert cp_state["calls"] == 1
    cp_err_btns = {b["key"] for b in dummy_st.buttons if b["key"]}
    assert "dlg_gap_submit" not in cp_err_btns
    assert not any(sb["key"] == "dlg_gap_days" for sb in dummy_st.selectboxes)
    assert "dlg_gap_retry_check" in cp_err_btns
    assert submitted_pipelines == []
    cp_err_warnings = [m for k, m in dummy_st.messages if k == "warning"]
    assert len(cp_err_warnings) == 1
    assert "无法读取本地同步断点状态" in cp_err_warnings[0]
    assert "强力修补窗口内缺口 (忽略断点)" in cp_err_warnings[0]

    # Retry Case A (persistent failure): clicking `dlg_gap_retry_check` triggers fragment-scoped rerun
    # (keeping dialog open even though `_kline_dialog_open` was already consumed) and re-checks checkpoints
    cache_ver_before = int(dummy_st.session_state.get("_data_cache_ver", 0))
    dummy_st.clicked_keys = {"dlg_gap_retry_check"}
    dummy_st.reruns.clear()
    ui_stock_viewer._show_stock_kline_dialog(codes[0], cal40[-1], True)
    assert dummy_st.reruns == ["fragment"]
    assert int(dummy_st.session_state.get("_data_cache_ver", 0)) == cache_ver_before + 1
    assert submitted_pipelines == []

    # Execute the triggered fragment rerun while failure persists -> modal stays open, re-checks, still conservative
    calls_before_rerun = cp_state["calls"]
    dummy_st.clicked_keys.clear()
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    ui_stock_viewer._show_stock_kline_dialog(codes[0], cal40[-1], True)
    assert cp_state["calls"] == calls_before_rerun + 1
    assert "dlg_gap_retry_check" in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert "dlg_gap_submit" not in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert any(k == "warning" and "无法读取本地同步断点状态" in m for k, m in dummy_st.messages)
    assert submitted_pipelines == []

    # Retry Case B (recovery succeeds after cache bump): clicking `dlg_gap_retry_check` triggers fragment rerun,
    # re-reads recovered checkpoints inside open dialog, and exposes actionable backfill controls without auto-submitting
    dummy_st.clicked_keys = {"dlg_gap_retry_check"}
    dummy_st.reruns.clear()
    ui_stock_viewer._show_stock_kline_dialog(codes[0], cal40[-1], True)
    assert dummy_st.reruns == ["fragment"]
    cp_state["fail"] = False
    calls_before_rec = cp_state["calls"]
    dummy_st.clicked_keys.clear()
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    dummy_st.selectboxes.clear()
    ui_stock_viewer._show_stock_kline_dialog(codes[0], cal40[-1], True)
    assert cp_state["calls"] == calls_before_rec + 1
    assert not any("无法读取本地同步断点状态" in m for _, m in dummy_st.messages)
    assert "dlg_gap_submit" in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert any(sb["key"] == "dlg_gap_days" for sb in dummy_st.selectboxes)
    assert submitted_pipelines == []

    # Retry Case C (defensive fallback when fragment-scoped rerun is unavailable during a full-script context):
    # restores `_kline_dialog_open=True` before app rerun so `render_active_kline_dialog` keeps modal open & re-checks
    from streamlit.errors import StreamlitInvalidLayoutContextError

    cp_state["fail"] = True
    orig_dummy_rerun = dummy_st.rerun

    def _fallback_rerun(scope: str = "app", *a, **kw):
        if scope == "fragment":
            raise StreamlitInvalidLayoutContextError("not in fragment rerun")
        orig_dummy_rerun(scope, *a, **kw)

    monkeypatch.setattr(dummy_st, "rerun", _fallback_rerun)
    dummy_st.clicked_keys = {"dlg_gap_retry_check"}
    dummy_st.reruns.clear()
    ui_stock_viewer._show_stock_kline_dialog(codes[0], cal40[-1], True)
    assert dummy_st.reruns == ["app"]
    assert dummy_st.session_state.get("_kline_dialog_open") is True
    cp_state["fail"] = False
    dummy_st.clicked_keys.clear()
    dummy_st.buttons.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=cal40[-1], bypass_proxy=True)
    assert "dlg_gap_submit" in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert submitted_pipelines == []
    monkeypatch.setattr(dummy_st, "rerun", orig_dummy_rerun)
    monkeypatch.setattr(ui_stock_viewer, "load_sync_checkpoints", orig_load_cps)

    # 3c. Ordinary recent trailing gap with checkpoints at `cal40[-15]`: submitted lookback covers missing range
    update_sync_checkpoints([(c, cal40[-15], 26) for c in codes], db_path=duck_db)
    dummy_st.session_state["dlg_gap_days"] = 5
    ui_stock_viewer.request_stock_kline_dialog(codes[0], source="尾部断档测试")
    dummy_st.clicked_keys = {"dlg_gap_submit"}
    submitted_pipelines.clear()
    dummy_st.buttons.clear()
    dummy_st.selectboxes.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=cal40[-1], bypass_proxy=True)

    assert len(submitted_pipelines) == 1
    _, sub_opts, sub_kw = submitted_pipelines[0]
    assert sub_opts.history_mode == "recent_n_days"
    assert sub_opts.history_repair_gaps is False
    assert sub_opts.sync_eod is False
    assert sub_kw["trigger_source"] == "dlg_gap_backfill"

    lb_submitted = int(sub_opts.history_lookback_days)
    cal_span_submitted = max(lb_submitted, int(round(lb_submitted * 1.55)) + 5)
    baostock_win_start_ymd = (pipe_end_dt - timedelta(days=cal_span_submitted)).strftime("%Y%m%d")
    assert baostock_win_start_ymd <= earliest_trailing_missing
    assert lb_submitted >= len(pd.bdate_range(earliest_trailing_missing, pipe_end_dt.strftime("%Y%m%d")))
    dlg_sb = next(sb for sb in dummy_st.selectboxes if sb["key"] == "dlg_gap_days")
    assert all(
        ui_stock_viewer._pipeline_lookback_covers_date(opt, earliest_trailing_missing, pipe_end_dt=pipe_end_dt)
        for opt in dlg_sb["options"]
    )
    cps_now = load_sync_checkpoints(db_path=duck_db)
    pipe_end_ymd = pipe_end_dt.strftime("%Y%m%d")
    assert all(cp < pipe_end_ymd for cp in cps_now.values())
    assert all(
        (datetime.strptime(cp, "%Y%m%d") - timedelta(days=20)).strftime("%Y%m%d") <= earliest_trailing_missing
        for cp in cps_now.values()
    )

    # Busy-task lock prevents duplicate submission
    busy_state["running"] = True
    submitted_pipelines.clear()
    ui_stock_viewer.request_stock_kline_dialog(codes[0], source="忙碌测试")
    dummy_st.clicked_keys = {"dlg_gap_submit"}
    dummy_st.buttons.clear()
    dummy_st.selectboxes.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=cal40[-1], bypass_proxy=True)
    assert any(sb["key"] == "dlg_gap_days" and sb["disabled"] is True for sb in dummy_st.selectboxes)
    assert any(b["key"] == "dlg_gap_submit" and b["disabled"] is True for b in dummy_st.buttons)
    assert submitted_pipelines == []

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_phase4b_batch2_p2_1_sparse_bars_empty_bulk_max_historical_cutoffs_and_cold_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P2-1 & Round-2 P2-1A/P2-2 regression: when `bulk_max_date` is empty due to sparse stock coverage (<50% universe),
    BOTH historical cutoffs (0, 3, 7, 8 days) AND current-date views (3, 7, 8 days) apply unified thresholds while preserving true 0-stock cold start."""
    from src.history_store import upsert_daily_bars, upsert_stock_meta
    from src.history_sync import detect_daily_bars_gap

    real_sql_before = _file_stat_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH))

    pipe_end_dt = datetime(2026, 12, 14, 18, 0, 0)
    monkeypatch.setattr(ui_stock_viewer, "_current_pipeline_end_dt", lambda: pipe_end_dt)

    sql_db = tmp_path / "p2_1_market.db"
    duck_db = tmp_path / "p2_1_history.duckdb"
    log_dir = tmp_path / "logs"
    init_db(sql_db)
    init_history_db(duck_db)

    cal13 = [d.strftime("%Y%m%d") for d in pd.bdate_range(end=pipe_end_dt.date(), periods=13)]
    before_all_td = cal13[0]
    cal12 = cal13[1:]  # 12 consecutive known trading days

    # 20 stocks in universe (`bulk_threshold = 10`), only 2 sparse stocks have daily_bars -> `bulk_max_date == ""`
    codes20 = [f"002{100 + i:03d}" for i in range(20)]
    meta20_df = pd.DataFrame(
        [
            {"code": c, "bs_code": f"sz.{c}", "name": f"稀疏股{i}", "industry": "电子", "board": "MAIN", "limit_pct": 10.0}
            for i, c in enumerate(codes20)
        ]
    )
    upsert_stock_meta(meta20_df, db_path=duck_db)
    _seed_extra_eod_summaries(sql_db, cal12)
    upsert_daily_bars(_make_flat_bars(codes20[:2], cal12, close=12.0), db_path=duck_db)

    raw_gap = detect_daily_bars_gap(db_path=duck_db, market_db_path=sql_db, allow_network_calendar=False)
    assert raw_gap.bulk_max_date == ""
    assert raw_gap.daily_bar_stock_count == 2
    assert raw_gap.gap_trading_days == 12
    assert raw_gap.missing_dates == cal12

    dummy_st = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, sql_db, duck_db, log_dir)

    # 1. Historical cutoff earlier than all known missing dates (`0` known missing days):
    s0 = ui_stock_viewer._scope_gap_status_to_as_of(raw_gap, before_all_td)
    assert s0.gap_trading_days == 0
    assert s0.missing_dates == []
    assert s0.needs_manual_backfill is False
    assert s0.today_covered is False
    assert s0.strategy_tier == "coverage_unknown"

    ui_stock_viewer.request_stock_kline_dialog(codes20[0], source="稀疏0天边界")
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=before_all_td, bypass_proxy=True)
    assert "dlg_gap_submit" not in {b["key"] for b in dummy_st.buttons if b["key"]}
    assert not any(k == "warning" for k, _ in dummy_st.messages)
    assert any(k == "caption" and "历史覆盖状态未知（未确认完整覆盖）" in m for k, m in dummy_st.messages)

    # 2. Historical cutoffs with `3` and `7` missing days (<= 7 manual backfill threshold):
    for expected_days, cutoff_td in ((3, cal12[2]), (7, cal12[6])):
        sc = ui_stock_viewer._scope_gap_status_to_as_of(raw_gap, cutoff_td)
        assert sc.gap_trading_days == expected_days
        assert sc.missing_dates == cal12[:expected_days]
        assert sc.needs_manual_backfill is False
        assert sc.today_covered is False
        assert sc.strategy_tier == "sparse_short_gap"

        ui_stock_viewer.request_stock_kline_dialog(codes20[0], source=f"稀疏{expected_days}天边界")
        dummy_st.messages.clear()
        dummy_st.buttons.clear()
        ui_stock_viewer.render_active_kline_dialog(as_of_date=cutoff_td, bypass_proxy=True)
        assert "dlg_gap_submit" not in {b["key"] for b in dummy_st.buttons if b["key"]}
        assert not any(k == "warning" for k, _ in dummy_st.messages)
        assert any(
            k == "caption" and "覆盖稀疏" in m and f"{expected_days} 个交易日" in m
            for k, m in dummy_st.messages
        )

    # 3. Historical cutoff with `8` missing days (> 7 manual backfill threshold):
    s8 = ui_stock_viewer._scope_gap_status_to_as_of(raw_gap, cal12[7])
    assert s8.gap_trading_days == 8
    assert s8.missing_dates == cal12[:8]
    assert s8.needs_manual_backfill is True
    assert s8.today_covered is False
    assert s8.strategy_tier == "sparse_backfill"

    ui_stock_viewer.request_stock_kline_dialog(codes20[0], source="稀疏8天边界")
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=cal12[7], bypass_proxy=True)
    assert "dlg_gap_submit" in {b["key"] for b in dummy_st.buttons if b["key"]}
    s8_warnings = [m for k, m in dummy_st.messages if k == "warning"]
    assert len(s8_warnings) == 1
    assert "覆盖稀疏" in s8_warnings[0]
    assert "8 个交易日" in s8_warnings[0]
    assert "尚未初始化" not in s8_warnings[0]

    # 4. Round 2 P2-1A: Current-date (`as_of_date == raw_gap.target_date`) sparse coverage at 3, 7, and 8 trading days
    for cur_days in (3, 7, 8):
        cur_sql = tmp_path / f"p2_1_cur_{cur_days}_market.db"
        cur_duck = tmp_path / f"p2_1_cur_{cur_days}_history.duckdb"
        init_db(cur_sql)
        init_history_db(cur_duck)
        cur_cal = cal12[-cur_days:]
        upsert_stock_meta(meta20_df, db_path=cur_duck)
        _seed_extra_eod_summaries(cur_sql, cur_cal)
        upsert_daily_bars(_make_flat_bars(codes20[:2], cur_cal, close=12.0), db_path=cur_duck)

        _wire_ui_to_temp_dbs(monkeypatch, dummy_st, cur_sql, cur_duck, log_dir)
        cur_raw = detect_daily_bars_gap(db_path=cur_duck, market_db_path=cur_sql, allow_network_calendar=False)
        assert cur_raw.bulk_max_date == ""
        assert cur_raw.target_date == cur_cal[-1]
        assert cur_raw.gap_trading_days == cur_days

        ui_stock_viewer.request_stock_kline_dialog(codes20[0], source=f"当前日稀疏{cur_days}天")
        dummy_st.messages.clear()
        dummy_st.buttons.clear()
        ui_stock_viewer.render_active_kline_dialog(as_of_date=cur_cal[-1], bypass_proxy=True)
        cur_btn_keys = {b["key"] for b in dummy_st.buttons if b["key"]}
        if cur_days <= 7:
            assert "dlg_gap_submit" not in cur_btn_keys
            assert not any(k == "warning" for k, _ in dummy_st.messages)
            assert not any("超 7 天" in m for _, m in dummy_st.messages)
            assert any(k == "caption" and "覆盖稀疏" in m and f"{cur_days} 个交易日" in m for k, m in dummy_st.messages)
        else:
            assert "dlg_gap_submit" in cur_btn_keys
            cur_warns = [m for k, m in dummy_st.messages if k == "warning"]
            assert len(cur_warns) == 1
            assert "覆盖稀疏" in cur_warns[0]
            assert "8 个交易日" in cur_warns[0]
            assert "尚未初始化" not in cur_warns[0]

    # 5. True cold-start initialization at current date (`daily_bar_stock_count == 0`, 1 EOD day) retains valid init guidance
    cold_sql = tmp_path / "p2_1_cold_market.db"
    cold_duck = tmp_path / "p2_1_cold_history.duckdb"
    init_db(cold_sql)
    init_history_db(cold_duck)
    _seed_extra_eod_summaries(cold_sql, [cal12[-1]])
    _wire_ui_to_temp_dbs(monkeypatch, dummy_st, cold_sql, cold_duck, log_dir)

    ui_stock_viewer.request_stock_kline_dialog("600410", source="冷启动当前日")
    dummy_st.messages.clear()
    dummy_st.buttons.clear()
    ui_stock_viewer.render_active_kline_dialog(as_of_date=cal12[-1], bypass_proxy=True)
    assert "dlg_gap_submit" in {b["key"] for b in dummy_st.buttons if b["key"]}
    cold_warnings = [m for k, m in dummy_st.messages if k == "warning"]
    assert len(cold_warnings) == 1
    assert "尚未初始化" in cold_warnings[0]

    assert _file_stat_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_stat_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_phase4b_batch2_p2_2_future_system_date_determinism(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P2-2 regression: verify Batch 2 K-line dialog window tests remain deterministic when system date is 2027-01-18."""
    import datetime as dt_mod
    import src.history_sync as history_sync_mod

    class _FutureDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 18, 18, 0, 0, tzinfo=tz)

    monkeypatch.setattr(dt_mod, "datetime", _FutureDateTime)
    monkeypatch.setattr(ui_stock_viewer, "datetime", _FutureDateTime)
    monkeypatch.setattr(history_sync_mod, "datetime", _FutureDateTime)
    assert ui_stock_viewer._current_pipeline_end_dt() == _FutureDateTime(2027, 1, 18, 18, 0, 0)

    test_phase4b_batch2_kline_dialog_market_gap_single_stock_historical_and_zero_full_read(
        tmp_path / "fut_dlg", monkeypatch
    )
    test_phase4b_batch2_p1_2_kline_dialog_interior_and_out_of_window_gaps_vs_trailing_backfill(
        tmp_path / "fut_p1_2", monkeypatch
    )
    test_phase4b_batch2_p2_1_sparse_bars_empty_bulk_max_historical_cutoffs_and_cold_start(
        tmp_path / "fut_p2_1", monkeypatch
    )


@pytest.fixture
def readiness_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run app.main against local synthetic data, stopping sync at the queue boundary."""
    from copy import deepcopy
    from src import history_sync
    from tests.test_data_readiness import _seed_duckdb, _weekdays

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 10, 18, tzinfo=tz)

    monkeypatch.setattr(history_sync, "datetime", Clock)
    monkeypatch.setattr(ui_stock_viewer, "datetime", Clock)
    days = _weekdays(70, end=Clock.now().date())
    sql, duck, logs = tmp_path / "market.db", tmp_path / "history.duckdb", tmp_path / "logs"
    init_db(sql)
    init_history_db(duck)
    ui = _DummyStreamlit()
    _wire_ui_to_temp_dbs(monkeypatch, ui, sql, duck, logs)
    app = _load_and_wire_app_module(monkeypatch, ui, sql, duck, logs)
    ui.session_state["cfg_bypass_proxy"] = False
    monkeypatch.setattr(ui_tab_strategy, "get_default_webhook_url", lambda: "")
    monkeypatch.setattr(ui_tab_strategy, "send_webhook_notification", lambda *a, **kw: pytest.fail("Unexpected push"))
    submitted = []
    mgr = ui_common.get_sync_job_manager()

    def submit(title, options, **kwargs):
        submitted.append((title, options, kwargs))
        return True, SimpleNamespace(title=title)

    monkeypatch.setattr(mgr, "submit_pipeline", submit)
    monkeypatch.setattr(mgr, "is_running", lambda: bool(submitted))
    read_report = ui_common.cached_data_readiness
    reports = []

    def read_once(fp):
        report = read_report(fp)
        reports.append((report, deepcopy(report)))
        return report

    for module in (app, ui_common, ui_comp_readiness):
        monkeypatch.setattr(module, "cached_data_readiness", read_once)

    def render(view_id, *clicks):
        workspace = "💼 实盘与策略" if view_id == "strategy" else "📊 每日盘后复盘"
        ui.session_state["nav_workspace"] = workspace
        ui.session_state[f"nav_subview_{list(ui_common.WORKSPACE_NAV).index(workspace)}"] = view_id
        reports.clear()
        ui.clicked_keys = set(clicks)
        for items in (ui.messages, ui.buttons, ui.selectboxes, ui.expanders, ui.dataframes, ui.figures, ui.metrics):
            items.clear()
        app.main()
        (report, before), = reports
        assert report == before
        messages = "\n".join(msg for _, msg in ui.messages)
        for anchor, _ in ui_common.PAGE_TOC_MAP[view_id]:
            assert f"href='#{anchor}'" in messages and messages.count(f"id='{anchor}'") == 1
        return messages, report.get_hint(view_id)

    return SimpleNamespace(
        ui=ui, app=app, sql=sql, duck=duck, days=days, render=render,
        submitted=submitted, seed=functools.partial(_seed_duckdb, duck),
    )


def _seed_ready_market(sql_db: Path, duck_db: Path) -> None:
    """Extend the golden sample to cover the strategy window and the EOD history views."""
    from tests.test_data_readiness import _seed_duckdb, _weekdays

    dates = _seed_golden_market(sql_db, duck_db)
    _seed_extra_eod_summaries(sql_db, dates[-20:-1])
    earlier = _weekdays(30, end=datetime.strptime(dates[0], "%Y%m%d").date() - timedelta(days=1))
    _seed_duckdb(
        duck_db, codes=["600410", "000158", "300339"], bar_dates=earlier,
        emotion_days=earlier, index_dates=earlier, f10_codes=["600410", "000158"],
    )


@pytest.mark.parametrize("ready", [False, True], ids=["empty", "ready"])
def test_all_11_views_through_app_navigation(readiness_page, monkeypatch, ready):
    """Check actual entrypoint dispatch and per-page guidance, including views without sync actions."""
    p = readiness_page
    ui = p.ui
    if ready:
        _seed_ready_market(p.sql, p.duck)
    report = ui_common.cached_data_readiness(ui_common.get_db_cache_fingerprint())
    assert report.is_cold_start is not ready
    if ready:
        assert report.ready_view_count == report.total_view_count == 11
    monkeypatch.setattr(p.app, "render_async_sync_banner", inspect.unwrap(ui_common.render_async_sync_banner))
    content = {
        "relay": "梯队晋级漏斗与接力溢价",
        "journal": "本地复盘笔记与明日预案",
        "anomaly": "严重异动监管预警",
        "emotion": "情绪周期与冰点监控趋势",
        "theme_rotation": "题材主线与行业轮动",
        "dragon_radar": "主线概念波段与龙头辨识度雷达",
        "strategy": "策略回测实验室",
    }
    visited = set()
    for index, (workspace, views) in enumerate(ui_common.WORKSPACE_NAV.items()):
        for view, _ in views:
            visited.add(view)
            ui.session_state["nav_workspace"] = workspace
            ui.session_state[f"nav_subview_{index}"] = view
            ui.messages.clear()
            ui.buttons.clear()
            ui.expanders.clear()
            p.app.main()
            text = "\n".join(msg for _, msg in ui.messages)
            keys = {b["key"] for b in ui.buttons if b["key"] and not b["disabled"]}
            assert not [msg for kind, msg in ui.messages if kind == "error"], view
            assert not (p.submitted or ui.toasts or ui.reruns), view
            if ready:
                assert "欢迎使用" not in text and "待初始化" not in text, view
                assert not any(k.startswith(("readiness_", "top_gap_")) for k in keys), view
            if view in content:
                if ready:
                    assert content[view] in text
                else:
                    assert f"readiness_{view}_submit" in keys
            elif view == "custom_themes":
                assert "已入库精选题材清单" in text and "ct_save_btn" in keys
                if not ready:
                    assert "股票代码表" in text and "极速上手包" in text
            elif view == "trades":
                assert "交割单与交易情绪归因分析" in text
                assert [opened for t, opened in ui.expanders if "导入券商交割单" in t] == [not ready]
                if not ready:
                    assert "暂无成交记录" in text and "补齐交割单个股" not in text
            elif view == "sync_center":
                assert [opened for t, opened in ui.expanders if "新手 3 档冷启动向导" in t] == [not ready]
                assert {k for k in keys if k.startswith("sc_wizard_run_")} == {
                    "sc_wizard_run_quick_start", "sc_wizard_run_short_term_standard", "sc_wizard_run_full_quant_3y",
                }
            elif view == "usage_settings":
                assert "本地使用频次统计" in text and "本机配置与网络环境" in text
            else:
                pytest.fail(f"Missing checks for {view}")
    assert len(visited) == 11


def test_trades_imported_without_round_trips_or_bars(readiness_page):
    from tests.test_data_readiness import _seed_trade_execution

    p = readiness_page
    _seed_trade_execution(p.sql)
    ui_tab_trades.render_trades_tab()
    messages = "\n".join(msg for _, msg in p.ui.messages)
    assert "暂无成交记录" not in messages
    assert "暂无可展示的交易回合" in messages and "补齐交割单个股日线" in messages
    assert not p.submitted


@pytest.fixture
def strategy_page(readiness_page):
    page = readiness_page
    return page.ui, functools.partial(page.render, "strategy"), page.submitted, page.seed, page.days


def test_strategy_empty_adjustable_backfill_and_busy_rerun(strategy_page):
    ui, render, submitted, _, _ = strategy_page
    messages, hint = render()
    assert hint.status == "missing"
    assert "缺少全市场日线" in messages and "历史情绪 0/5" in messages
    assert "暂不能运行回测和信号探测" in messages
    assert sum(kind == "warning" for kind, _ in ui.messages) == 1
    assert "strat_select" not in ui.session_state and not submitted
    assert ui.session_state["readiness_strategy_days"] == 60
    assert f"预计耗时 {hint.action.eta_label}" in messages
    ui.session_state["readiness_strategy_days"] = 90
    messages, _ = render("readiness_strategy_submit")
    assert f"预计耗时 {hint.action.eta_label}" not in messages
    render("readiness_strategy_submit")
    (title, opts, kwargs), = submitted
    assert "90天" in title and opts.history_mode == "recent_n_days" and opts.history_lookback_days == 90
    assert not opts.history_repair_gaps
    assert not (opts.sync_eod or opts.sync_concepts or opts.rebuild_waves or opts.sync_5m or opts.refresh_trades)
    assert kwargs == dict(bypass_proxy=False, job_type="pipeline", trigger_source="readiness_strategy")
    assert any(b["key"] == "readiness_strategy_submit" and b["disabled"] for b in ui.buttons)
    assert any(s["key"] == "readiness_strategy_days" and s["disabled"] for s in ui.selectboxes)


def test_strategy_sparse_daily_bars_are_not_an_empty_store(strategy_page):
    ui, render, submitted, seed, days = strategy_page
    seed()  # Four stocks in the universe, only one with bars.
    seed(codes=["000158"], bar_dates=days[-35:])
    messages, hint = render()
    assert hint.status == "missing" and "仅有 1 只股票的日线" in messages
    assert "未达全市场覆盖" in messages and "尚未初始化" not in messages and "底座为空" not in messages
    assert "strat_select" not in ui.session_state
    # Same default window, but only the strategy action ignores checkpoints.
    assert ui.session_state["top_gap_days"] == ui.session_state["readiness_strategy_days"] == 60
    ui.session_state["readiness_strategy_days"] = 90
    render("readiness_strategy_submit")
    (_, opts, _), = submitted
    assert opts.history_lookback_days == 90 and opts.history_repair_gaps and not opts.refresh_trades


def test_strategy_four_five_day_gate_results_and_ready(strategy_page):
    ui, render, submitted, seed, days = strategy_page
    seed(bar_dates=days[-5:], emotion_days=days[-4:])
    messages, hint = render()
    assert hint.status == "missing" and "历史情绪 4/5" in messages
    assert "strat_select" not in ui.session_state
    assert not any("运行历史回测" in b["label"] or "探测最新收盘" in b["label"] for b in ui.buttons)

    seed(emotion_days=days[-5:])
    messages, hint = render()
    assert hint.status == "partial" and "样本期偏短" in messages
    assert "回测底座就绪" not in messages and "last_bt_result" not in ui.session_state
    assert "strat_select" in ui.session_state and "last_probe_result" not in ui.session_state
    ui.session_state["bt_hold_days"] = 2
    render("🚀 运行历史回测 (Test)")
    render("💾 保存本次回测记录")
    messages, _ = render("📡 探测最新收盘信号 (EOD Probe)")
    assert ui.session_state["last_bt_result"].config.hold_days == 2
    assert ui.session_state["last_probe_result"]["trade_date"] == days[-1]
    assert "回测报告" in messages and "盘后信号探测结果" in messages and ui.figures
    assert any("记录ID" in df.columns and len(df) == 1 for df in ui.dataframes)

    seed(bar_dates=days[-60:], emotion_days=days[-60:])
    messages, hint = render()
    assert hint.status == "ready" and "样本期偏短" not in messages
    assert not any("完整量化" in label for label, _ in ui.expanders)
    assert not any(b["key"] in ("readiness_strategy_submit", "top_gap_submit") for b in ui.buttons)
    assert any(s["key"] == "strat_select" for s in ui.selectboxes)
    assert "回测报告" in messages and "盘后信号探测结果" in messages and not submitted

    # A larger stock universe can expose sparse coverage after results were saved.
    seed(codes=[f"00000{i}" for i in range(1, 7)])
    messages, hint = render()
    assert hint.status == "missing" and not any(s["key"] == "strat_select" for s in ui.selectboxes)
    assert "回测报告" in messages and "盘后信号探测结果" in messages
    assert any("记录ID" in df.columns for df in ui.dataframes)


@pytest.mark.parametrize("emotion_days", [4, 5])
def test_strategy_quant_pack_is_guidance_only(strategy_page, emotion_days):
    ui, render, submitted, seed, days = strategy_page
    seed(bar_dates=days[-60:], emotion_days=days[-emotion_days:])
    messages, hint = render("readiness_strategy_submit")
    assert hint.action.options.refresh_trades and hint.action.action_id == "starter_full_quant_3y"
    assert hint.status == ("missing" if emotion_days == 4 else "partial")
    assert ("strat_select" in ui.session_state) == (emotion_days == 5)
    assert "异步重算全量3年情绪" in messages and "新手 3 档冷启动向导" in messages
    assert "全市场 3 年" in messages and "F10" in messages and "5 分钟" in messages
    assert any("15–25 分钟" in label and "刷新个人交割单归因" in label for label, _ in ui.expanders)
    assert not any(b["key"] == "readiness_strategy_submit" for b in ui.buttons)
    assert not submitted


def test_strategy_trailing_and_interior_gap_dedup(strategy_page):
    ui, render, submitted, seed, days = strategy_page
    seed(bar_dates=days[:-10], emotion_days=days[:-10], index_dates=days[-10:])
    messages, hint = render()
    assert hint.status == "partial" and "断档 10 个交易日" in messages and "可能滞后" in messages
    assert not any(b["key"] == "top_gap_submit" for b in ui.buttons)
    assert ui.session_state["readiness_strategy_days"] == 30 and "strat_select" in ui.session_state
    ui.session_state["readiness_strategy_days"] = 60
    render("readiness_strategy_submit")
    (_, opts, kwargs), = submitted
    assert opts.history_lookback_days == 60 and not opts.history_repair_gaps and not opts.refresh_trades
    assert kwargs["trigger_source"] == "readiness_strategy"

    # With today's snapshot restored, the remaining gap is inside the historical window.
    submitted.clear()
    seed(bar_dates=days[-1:])
    messages, _ = render()
    assert "历史窗口仍有缺口" in messages and "强力修补" in messages and "可能滞后" not in messages


def test_strategy_short_sample_repair_keeps_separate_top_gap(strategy_page):
    ui, render, submitted, seed, days = strategy_page
    seed(bar_dates=days[-5:], emotion_days=days[-5:], index_dates=days[-15:])
    messages, hint = render("readiness_strategy_submit")
    assert hint.status == "partial" and "样本期偏短" in messages and "断档 10 个交易日" in messages
    assert {"top_gap_submit", "readiness_strategy_submit"} <= {b["key"] for b in ui.buttons}
    assert ui.session_state["top_gap_days"] == 30
    (_, opts, _), = submitted
    assert opts.history_lookback_days == 60 and opts.history_repair_gaps and not opts.refresh_trades


@pytest.mark.parametrize(("view", "days"), [("relay", 15), ("journal", 1)])
def test_eod_empty_entry_and_safe_shortcuts(readiness_page, monkeypatch, view, days):
    from src.data_readiness import get_starter_pack
    from src.pipeline import PipelineOptions

    p = readiness_page
    ui = p.ui
    pack = get_starter_pack("quick_start")
    monkeypatch.setattr(p.app, "get_starter_pack", lambda pack_id: pack)
    monkeypatch.setattr(p.app, "load_day_data", lambda *a: pytest.fail("No date to load"))
    monkeypatch.setattr(ui_tab_journal, "load_review_report", lambda *a: pytest.fail("No date to load"))
    monkeypatch.setattr(ui_tab_journal, "generate_daily_brief", lambda *a: pytest.fail("No snapshot"))
    monkeypatch.setattr(ui_tab_relay, "cached_scan_severe_anomalies", lambda *a: pytest.fail("No date to scan"))
    ui.session_state["cfg_bypass_proxy"] = bypass = view == "journal"
    key = f"readiness_{view}_submit"
    messages, hint = p.render(view)
    assert hint.status == "missing" and hint.action.options.refresh_trades
    assert hint.action.options.history_mode == "smart_gap" and hint.action.options.sync_concepts
    if view == "relay":
        assert hint.action.options == pack.options
    else:
        assert hint.action.action_id == "sync_eod_today"
    assert not p.submitted and not ui.metrics and not ui.figures and not ui.dataframes
    assert not any(k.startswith("note_editor_") for k in ui.session_state)
    assert not any("保存复盘笔记" in b["label"] or b["key"] == "top_gap_submit" for b in ui.buttons)
    alert, = [msg for kind, msg in ui.messages if kind in ("info", "warning", "error")]
    assert ("晋级漏斗" if view == "relay" else "按日期编辑和保存笔记") in alert
    assert "监管基准指数" in alert and "前复权" in alert and "不会刷新交割单归因" in alert
    assert "预计" not in alert and "极速上手包" not in alert
    assert "数据与系统 → 数据同步与任务 → 新手 3 档冷启动向导 → 档位 1" in messages
    assert pack.eta_label in messages and "会执行全市场日线智能快补" in messages and "刷新个人交割单归因" in messages
    assert [b["label"] for b in ui.buttons if b["key"] == key] == [f"补齐近 {days} 个交易日盘后数据"]

    p.render(view, key)
    (title, opts, kwargs), = p.submitted
    assert title == f"{ui_common.VIEW_LABELS[view]} · 补齐近 {days} 个交易日盘后数据"
    assert opts == PipelineOptions(eod_days=days, sync_concepts=False, refresh_trades=False)
    assert kwargs == dict(job_type="pipeline", trigger_source=f"readiness_{view}", bypass_proxy=bypass)
    assert len(ui.toasts) == 1 and title in ui.toasts[0] and ui.reruns == ["app"]
    p.render(view, key)
    assert any(b["key"] == key and b["disabled"] for b in ui.buttons)
    assert len(p.submitted) == 1 and pack == get_starter_pack("quick_start")

    # Sparse bars and a trailing market gap both need their own warning alongside the EOD action.
    p.submitted.clear()
    p.seed()
    p.seed(codes=["000158"], bar_dates=p.days[-15:-10])
    messages, _ = p.render(view)
    assert "历史日线底座覆盖稀疏" in messages and "盘后池已有数据" not in messages
    p.seed(bar_dates=p.days[-15:-10], index_dates=p.days[-15:])
    messages, hint = p.render(view)
    assert hint.status == "missing" and "历史日线底座断档 10 个交易日" in messages
    assert {key, "top_gap_submit"} <= {b["key"] for b in ui.buttons}
    assert "盘后池已有数据" not in messages and not p.submitted


def test_relay_partial_f10_and_overlapping_ready_tags(readiness_page, monkeypatch):
    from src.analytics import annotate_prev_zt_promotions, build_daily_summary, compute_tier_promotions
    from src.db import save_day_snapshot, update_daily_note
    from src.history_store import upsert_concept_members, upsert_f10_stock_concepts
    from src.pipeline import PipelineOptions

    p = readiness_page
    ui, td = p.ui, p.days[-1]
    p.seed(bar_dates=p.days[-15:-10], index_dates=p.days[-15:])
    p.render("relay")
    assert any(b["key"] == "readiness_relay_submit" for b in ui.buttons)
    zt = pd.DataFrame([
        dict(code="600410", name="梯队样本", industry="软件", lianban_count=3, bomb_count=0),
        dict(code="000158", name="首板样本", industry="通信", lianban_count=1, bomb_count=0),
    ])
    prev = annotate_prev_zt_promotions(pd.DataFrame([
        dict(code="600410", name="梯队样本", yesterday_lianban=2, amount=1e8, pct_chg=10.0),
        dict(code="300339", name="断板样本", yesterday_lianban=3, amount=1e8, pct_chg=-5.0),
    ]), zt)
    empty = pd.DataFrame()
    promo = compute_tier_promotions(prev)
    summary = build_daily_summary(zt, prev, empty, empty, promo)
    save_day_snapshot(td, summary, zt, prev, empty, empty, promo, db_path=p.sql)
    update_daily_note(td, "保留笔记", db_path=p.sql)
    # Another session synced EOD before the old button's click reached this rerun.
    messages, hint = p.render("relay", "readiness_relay_submit")
    assert not p.submitted, "A stale EOD click must never start an F10 query"
    assert not any(b["key"] == "readiness_relay_submit" for b in ui.buttons)
    assert hint.status == "partial" and "暂缺有效概念标签" in messages
    assert "断档 10 个交易日" in messages and "今日无炸板数据" in messages and "今日无跌停" in messages
    assert len(ui.metrics) == 6 and ui.figures and "晋级率(%)" in ui.dataframes[0]
    assert {"行业过滤", "板型过滤", "概念标签过滤 (可重叠)"} <= {s["label"] for s in ui.selectboxes}
    assert [df.iloc[0]["名称"] for df in ui.dataframes if "名称" in df] == ["梯队样本", "首板样本", "断板样本"]
    assert "监管预警" in ui.dataframes[1]

    upsert_concept_members("EM_NOISE", "噪声", ["600410"], is_noise=1, db_path=p.duck)
    upsert_concept_members("EM_EMPTY", "空标签", [], db_path=p.duck)
    key = "readiness_relay_f10_submit"
    _, hint = p.render("relay", key)
    assert hint.status == "partial" and hint.action.action_id == "sync_f10_15d"
    (title, opts, kwargs), = p.submitted
    assert title == hint.action.job_title and opts is hint.action.options
    assert opts == PipelineOptions(sync_eod=False, sync_concepts=True, concept_lookback_days=15, refresh_trades=False)
    assert kwargs == dict(job_type="pipeline", trigger_source="readiness_relay", bypass_proxy=False)
    p.render("relay", key, "top_gap_submit")
    assert {key, "top_gap_submit"} <= {b["key"] for b in ui.buttons if b["disabled"]}
    assert any(s["key"] == "top_gap_days" and s["disabled"] for s in ui.selectboxes)
    assert len(p.submitted) == 1 and load_day_data(td, db_path=p.sql)["summary"]["notes"] == "保留笔记"

    p.submitted.clear()
    upsert_f10_stock_concepts({"600410": [("001", "算力")]}, db_path=p.duck)
    _, hint = p.render("relay")
    assert hint.status == "ready" and ui.dataframes[1].iloc[0]["概念标签"] == "算力"
    upsert_concept_members("CUSTOM_A", "精选", ["600410"], db_path=p.duck)
    messages, hint = p.render("relay")
    assert hint.status == "ready" and ui.dataframes[1].iloc[0]["概念标签"] == "精选、算力"
    assert "暂缺有效概念标签" not in messages and "断档 10 个交易日" in messages
    assert key not in {b["key"] for b in ui.buttons}
    upsert_f10_stock_concepts({"600410": []}, db_path=p.duck)
    monkeypatch.setattr(ui, "number_input", lambda label, **kw: 20 if label == "最低连板数" else kw["value"])
    messages, hint = p.render("relay")
    assert hint.status == "ready" and "当前筛选条件下无符合连板标准的个股" in messages
    assert "尚未初始化" not in messages and not p.submitted


def test_emotion_breadth_selected_date_cache_and_missing_detail(readiness_page, monkeypatch):
    import socket
    from src.history_store import get_history_connection

    p = readiness_page
    ui = p.ui
    earlier, missing, latest = p.days[0], p.days[-2], p.days[-1]
    reads = []
    load = ui_common.load_market_breadth

    def counted(day, *, db_path):
        assert db_path == p.duck
        reads.append(day)
        return load(day, db_path=db_path)

    def forbid_network(*args, **kwargs):
        pytest.fail("Browsing the selected day's breadth must stay offline")

    monkeypatch.setattr(ui_common, "load_market_breadth", counted)
    monkeypatch.setattr(socket.socket, "connect", forbid_network)
    p.render("emotion")
    assert not reads and not ui.figures
    _seed_extra_eod_summaries(p.sql, p.days)
    with get_history_connection(p.duck) as conn:
        conn.executemany(
            "INSERT INTO daily_bars (trade_date, code, tradestatus, pct_chg) VALUES (?, ?, ?, ?)",
            [(earlier, "000001", 1, -1.25), (latest, "000002", 1, 2.2),
             (latest, "000003", 1, 0), (latest, "000004", 1, None), (latest, "000005", 0, -3)],
        )
        conn.executemany(
            "INSERT INTO hist_market_daily (trade_date, up_count, down_count) VALUES (?, ?, ?)",
            [(earlier, 7, 3), (missing, 8, 1)],
        )
    before = _file_stat_sig(p.duck)
    selected = latest
    selectbox = ui.selectbox

    def pick_date(label, options, **kwargs):
        if label == "📅 选择复盘日期":
            kwargs["index"] = options.index(selected)
        return selectbox(label, options, **kwargs)

    monkeypatch.setattr(ui, "selectbox", pick_date)
    messages, _ = p.render("emotion")
    assert f"数据日 {ui_common.fmt_date(latest)}" in messages and "日线 4 条" in messages
    assert "1 条交易状态非 1" in messages and "1 条涨跌幅缺失或无效" in messages
    assert "缺少同日重建汇总" in messages and "可能补零" in messages and "无法确认全市场覆盖" in messages
    assert [v for _, v, _ in ui.metrics[6:]] == ["2", "0", "1", "1"]
    zero, up = ui.figures[0].data
    assert list(zero.x) == [1] and list(zero.y) == [0]
    assert list(up.x) == [2] and list(up.y) == [2.2] and up.line.color == ui_common.RED
    assert list(up.customdata) == ["000002"]
    p.render("emotion")
    assert reads == [latest]

    # A selectable day can be outside the 60-day trend window.
    selected = earlier
    messages, _ = p.render("emotion")
    assert f"数据日 {ui_common.fmt_date(earlier)}" in messages and "上涨 7 家、下跌 3 家" in messages
    assert "与日线明细不一致" in messages and "下方趋势" in messages
    assert [v for _, v, _ in ui.metrics[6:]] == ["1", "1", "0", "0"]
    (down,) = ui.figures[0].data
    assert list(down.y) == [-1.25] and down.line.color == ui_common.GREEN and down.mode == "markers"
    assert ui_common.fmt_date(earlier) not in ui.figures[1].data[0].x
    selected = missing
    messages, _ = p.render("emotion")
    assert f"复盘日 {ui_common.fmt_date(missing)}" in messages and "仅有重建汇总" in messages
    assert len(ui.figures) == 3 and len(ui.metrics) == 6
    selected = latest
    p.render("emotion")
    assert reads == [latest, earlier, missing] and _file_stat_sig(p.duck) == before

    with get_history_connection(p.duck) as conn:
        conn.execute("INSERT INTO hist_market_daily (trade_date, up_count, down_count) VALUES (?, 1, 0)", [latest])
    messages, _ = p.render("emotion")
    assert reads == [latest, earlier, missing, latest] and "涨跌家数与同日重建汇总一致" in messages
    assert not p.submitted


def test_emotion_breadth_no_usable_detail_preserves_trends(readiness_page, monkeypatch):
    from src.history_store import get_history_connection

    p = readiness_page
    day = p.days[-1]
    _seed_extra_eod_summaries(p.sql, [day])
    messages, _ = p.render("emotion")
    assert "缺少当日日线明细" in messages and len(p.ui.figures) == 3
    with get_history_connection(p.duck) as conn:
        conn.execute("""
            INSERT INTO daily_bars (trade_date, code, tradestatus, pct_chg)
            VALUES (?, '000001', 0, 0), (?, '000002', 1, 'nan')
        """, [day, day])
    messages, _ = p.render("emotion")
    assert "日线 2 条" in messages and "没有可计算的样本" in messages
    assert len(p.ui.metrics) == 6 and len(p.ui.figures) == 3

    with get_history_connection(p.duck) as conn:
        conn.execute("UPDATE daily_bars SET pct_chg = 0 WHERE tradestatus = 1")
    p.render("emotion")
    chart = p.ui.figures[0]
    assert chart.layout.yaxis.rangemode == "normal" and chart.layout.yaxis.exponentformat == "none"
    assert chart.data[0].name == "记录为零" and list(chart.data[0].y) == [0]

    def locked(*args, **kwargs):
        raise OSError("private path")

    monkeypatch.setattr(ui_tab_emotion, "cached_market_breadth", locked)
    messages, _ = p.render("emotion")
    assert "读取失败" in messages and "private path" not in messages
    assert len(p.ui.figures) == 3 and not p.submitted


def test_journal_one_day_brief_explicit_save_and_date_switch(readiness_page, monkeypatch):
    from src.db import update_daily_note

    p = readiness_page
    ui = p.ui
    earlier, latest = p.days[-2:]
    _seed_extra_eod_summaries(p.sql, [latest])
    update_daily_note(latest, "当日原文", db_path=p.sql)
    code_blocks = []
    monkeypatch.setattr(ui, "code", lambda text, language: code_blocks.append((text, language)))
    selected = latest
    selectbox = ui.selectbox

    def pick_date(label, options, **kwargs):
        if label == "📅 选择复盘日期":
            kwargs["index"] = options.index(selected)
        return selectbox(label, options, **kwargs)

    monkeypatch.setattr(ui, "selectbox", pick_date)
    messages, hint = p.render("journal")
    (brief, language), = code_blocks
    assert hint.status == "ready" and language == "markdown" and ("markdown", brief) in ui.messages
    assert brief.startswith(f"### {ui_common.fmt_date(latest)} 盘后接力简报") and "飞书" in messages
    assert "自动保存" not in messages and len(ui.metrics) == 6
    assert "readiness_journal_submit" not in {b["key"] for b in ui.buttons}
    assert "top_gap_submit" in {b["key"] for b in ui.buttons}
    assert ui.session_state[f"note_editor_{latest}"] == "当日原文"
    ui.session_state[f"note_editor_{latest}"] = "未保存草稿"
    ui.text_callbacks[f"note_editor_{latest}"]()
    p.render("journal")
    assert load_day_data(latest, db_path=p.sql)["summary"]["notes"] == "当日原文"

    _seed_extra_eod_summaries(p.sql, [earlier])
    update_daily_note(earlier, "前日原文", db_path=p.sql)
    selected = earlier
    p.render("journal")
    # Streamlit removes widgets absent from the current page after a rerun.
    ui.session_state.pop(f"note_editor_{latest}")
    assert code_blocks[-1][0].startswith(f"### {ui_common.fmt_date(earlier)} 盘后接力简报")
    assert ui.session_state[f"note_editor_{earlier}"] == "前日原文"
    ui.session_state[f"note_editor_{earlier}"] = "前日修订"
    ui.text_callbacks[f"note_editor_{earlier}"]()
    messages, _ = p.render("journal", f"save_note_{earlier}")
    assert f"已保存 {ui_common.fmt_date(earlier)}" in messages
    assert f"note_draft_{earlier}" not in ui.session_state
    assert load_daily_summaries(db_path=p.sql).set_index("trade_date")["notes"].to_dict() == {
        earlier: "前日修订", latest: "当日原文",
    }
    selected = latest
    p.render("journal")
    assert ui.session_state[f"note_editor_{latest}"] == "未保存草稿"
    # A new session only sees the last explicitly saved notes.
    ui.session_state.clear()
    p.render("journal")
    assert ui.session_state[f"note_editor_{latest}"] == "当日原文"
    assert not p.submitted


def test_journal_report_is_plain_text_date_bound_and_never_copied_or_saved(readiness_page, monkeypatch):
    from src.config import REPO_ROOT
    from src.db import update_daily_note

    p = readiness_page
    ui = p.ui
    earlier, latest = p.days[-2:]
    _seed_extra_eod_summaries(p.sql, [earlier, latest])
    update_daily_note(latest, "原笔记", db_path=p.sql)
    monkeypatch.setattr(ui_tab_journal, "update_daily_note", lambda *a: pytest.fail("Unexpected write"))
    copied = []
    monkeypatch.setattr(ui, "code", lambda text, language: copied.append(text))
    folder = p.sql.parent / "review_reports"
    folder.mkdir()
    path = folder / f"{latest}.json"
    source = json.loads((REPO_ROOT / "docs" / "review_report.example.json").read_bytes())
    payload = "私密正文 ![图](https://example.invalid/image) <img src='network'>"
    source.update(trade_date=latest, market=payload)
    path.write_text(json.dumps(source), encoding="utf-8")
    messages, _ = p.render("journal")
    assert ("text", payload) in ui.messages
    assert messages.count("私密正文") == 1 and "次日思考" in messages
    assert len(copied) == 1 and "私密正文" not in copied[0]
    assert ui.session_state[f"note_editor_{latest}"] == "原笔记"
    ui.session_state[f"note_editor_{latest}"] = ""
    ui.text_callbacks[f"note_editor_{latest}"]()

    monkeypatch.setattr(p.app, "list_synced_dates", lambda: [earlier, latest])
    messages, _ = p.render("journal")
    assert "暂无报告" in messages and "私密正文" not in messages
    assert ui_common.fmt_date(earlier) in copied[-1]
    ui.session_state.pop(f"note_editor_{latest}")
    path = folder / f"{earlier}.json"
    for raw, expected in (
        (json.dumps(source), "报告日期与复盘日不符"),
        ("{", "报告格式无效"),
        (json.dumps(source | {"trade_date": earlier, "market": "前日正文"}), "前日正文"),
    ):
        path.write_text(raw, encoding="utf-8")
        messages, _ = p.render("journal", "reload_review_report")
        assert expected in messages and "私密正文" not in messages
        assert copied[-1] == copied[1] and "前日正文" not in copied[-1]
        assert f"save_note_{earlier}" in {b["key"] for b in ui.buttons}
    path.unlink()
    messages, _ = p.render("journal", "reload_review_report")
    assert "暂无报告" in messages and "前日正文" not in messages
    monkeypatch.setattr(p.app, "list_synced_dates", lambda: [latest, earlier])
    p.render("journal")
    assert ui.session_state[f"note_editor_{latest}"] == ""
    assert load_day_data(latest, db_path=p.sql)["summary"]["notes"] == "原笔记"
    assert not p.submitted


def test_discussion_home_and_report_refresh_one_question_at_a_time(readiness_page, monkeypatch):
    from src.review_discussion import append_change
    from tests.test_review_discussion import DAY, EXAMPLE, THREAD, minute, question, start

    p, ui = readiness_page, readiness_page.ui
    earlier, latest = p.days[-2:]
    _seed_extra_eod_summaries(p.sql, [earlier, latest])
    folder = p.sql.parent / "review_reports"
    folder.mkdir()
    for day in (latest, earlier):
        (folder / f"{day}.json").write_bytes(EXAMPLE.replace(DAY.encode(), day.encode()))
    links, copies = [], []
    monkeypatch.setattr(ui, "link_button", lambda label, url: links.append(url), raising=False)
    monkeypatch.setattr(ui, "code", lambda text, language: copies.append(text))
    monkeypatch.setattr(ui_tab_journal, "update_daily_note", lambda *a: pytest.fail("unexpected write"))

    def save(change, day=latest):
        report = ui_tab_journal.load_review_report(day)
        state = ui_tab_journal.load_review_discussion(day, report)
        raw = append_change(day, report.revision, state, change, thread=THREAD if day == latest else "",
                            by_user=change["op"] == "confirm")
        (folder / f"{day}.discussion.json").write_bytes(raw)
        return report.revision

    def tick():
        # Only the on-screen fragment runs again. No click, data reload or note callback.
        ui.messages.clear()
        ui_tab_journal._render_review_report(latest)
        return "\n".join(msg for _, msg in ui.messages)

    rev = save(start(source="screenshot"))
    assert "暂没有待讨论" in p.render("relay")[0] and "追加" in copies[-1]
    save(dict(op="add", question=question("b", 3)))
    save(dict(op="add", question=question("a", 2)))
    messages, _ = p.render("relay")
    assert "仅有截图" in messages and "缺少成交记录不代表没有交易" in messages
    assert links[-1] == f"codex://threads/{THREAD}"
    assert all(s in copies[-1] for s in [latest, "短线接力", "题号 a", rev])
    assert "同名题" not in copies[-1]
    assert "已讨论 0/2" in p.render("journal")[0]
    note = f"note_editor_{latest}"
    ui.session_state[note] = "用户暂未保存的笔记"
    ui.text_callbacks[note]()
    save(minute("a"))
    messages = tick()
    assert "已讨论 1/2" in messages and "a · 已讨论 · 证据待核" in messages
    assert "b · 待讨论" in messages and "分歧保留" in messages and "第一条纪要" in messages
    assert "当前题　a" in messages and "下一步　继续处理题号 a" in messages
    assert messages.count("未确认") == 3
    save(dict(op="priority", id="b", priority=1))
    assert "第一条纪要" in tick() and "题号 a" in copies[-1]
    save(minute("b", summary="另一题 <b>原文</b>", pending=False))
    save(dict(op="confirm", target="report", decision="仅确认此稿"))
    messages = tick()
    assert tick() == messages and "已讨论 2/2" in messages and messages.count("第一条纪要") == 1
    assert any(kind == "text" and "另一题 <b>原文</b>" in msg for kind, msg in ui.messages)
    assert "报告定稿 · 已确认" in messages and messages.count("未确认") == 2
    assert ui.session_state[note] == "用户暂未保存的笔记"
    assert not load_day_data(latest, db_path=p.sql)["summary"]["notes"]
    save(dict(op="add", question=question("t", 4, "trades")))
    save(dict(op="source", source="checked"))
    save(minute("t", "trades", summary="核对时的记录", pending=False))
    assert "t · 已讨论 · 证据待核" not in tick()
    save(dict(op="source", source="screenshot"))
    assert "t · 已讨论 · 证据待核" in tick()
    save(dict(op="source", source="checked"))
    assert "t · 已讨论 · 证据待核" in tick() and "核对时的记录" in tick()
    save(dict(op="stage_end", omissions=["a", "t"], next="a", can_switch=False))
    assert "阶段收尾检查发现未归位题目：a、t" in tick()
    assert ui.selectboxes[-1]["value"] == "a"
    save(dict(op="resolve", id="a", status="deferred", reason="等待补证"))
    save(dict(op="resolve", id="t", status="deferred", reason="等待补证"))
    save(dict(op="stage_end", omissions=[], next=None, can_switch=True))
    assert "可以考虑换会话" in tick()

    links.clear()
    save(start(question("a")), earlier)
    monkeypatch.setattr(p.app, "list_synced_dates", lambda: [earlier, latest])
    messages, _ = p.render("relay")
    assert "第一条纪要" not in messages and "原会话不可用" in messages and not links
    assert earlier in copies[-1] and rev not in copies[-1] and "题号 a" in copies[-1]
    path = folder / f"{latest}.json"
    path.write_bytes(path.read_bytes() + b" ")
    assert "已隐藏纪要" in tick() and "第一条纪要" not in tick()
    assert not p.submitted


def test_journal_broken_report_keeps_explicit_save_working(readiness_page, monkeypatch):
    p = readiness_page
    day = p.days[-1]
    _seed_extra_eod_summaries(p.sql, [day])
    folder = p.sql.parent / "review_reports"
    folder.mkdir()
    path = folder / f"{day}.json"
    path.write_bytes(b"broken")
    with monkeypatch.context() as other_view:
        other_view.setattr(ui_tab_journal, "load_review_report", lambda *a: pytest.fail("Unexpected report read"))
        p.render("relay")
    p.render("journal")
    p.ui.session_state[f"note_editor_{day}"] = "手工修订"
    p.ui.text_callbacks[f"note_editor_{day}"]()
    messages, _ = p.render("journal", f"save_note_{day}")
    assert "报告格式无效" in messages and "已保存" in messages
    assert load_day_data(day, db_path=p.sql)["summary"]["notes"] == "手工修订"
    assert path.read_bytes() == b"broken" and not p.submitted


@pytest.mark.parametrize("view", ["relay", "journal"])
def test_eod_missing_selected_summary_is_not_a_cold_start(readiness_page, monkeypatch, view):
    p = readiness_page
    existing, missing = p.days[-2:]
    _seed_extra_eod_summaries(p.sql, [existing])
    # Simulate a stale date picker. Let the actual SQLite read return the absent summary.
    monkeypatch.setattr(p.app, "list_synced_dates", lambda: [missing, existing])
    monkeypatch.setattr(ui_tab_journal, "load_review_report", lambda *a: pytest.fail("No matching snapshot"))
    monkeypatch.setattr(ui_tab_journal, "update_daily_note", lambda *a: pytest.fail("Unexpected note write"))
    monkeypatch.setattr(ui_tab_journal, "generate_daily_brief", lambda *a: pytest.fail("No matching summary"))
    monkeypatch.setattr(ui_tab_relay, "cached_scan_severe_anomalies", lambda *a: pytest.fail("No matching summary"))
    messages, hint = p.render(view, "💾 保存复盘笔记", f"readiness_{view}_submit", "readiness_relay_f10_submit")
    assert hint.status == ("ready" if view == "journal" else "partial")
    assert f"{ui_common.fmt_date(missing)} 缺少对应的盘后汇总" in messages
    assert "盘后涨跌停池尚未初始化" not in messages and "极速上手包" not in messages
    assert not any("保存复盘笔记" in b["label"] or str(b["key"]).startswith("readiness_") for b in p.ui.buttons)
    assert not any(k.startswith("note_editor_") for k in p.ui.session_state)
    assert not p.ui.metrics and not p.submitted

    # Even a non-empty snapshot for a different date must not enable business actions.
    monkeypatch.setattr(p.app, "load_day_data", lambda td: load_day_data(existing, db_path=p.sql))
    messages, _ = p.render(view, "💾 保存复盘笔记")
    assert f"{ui_common.fmt_date(missing)} 缺少对应的盘后汇总" in messages
    assert not p.ui.metrics and not any(k.startswith("note_editor_") for k in p.ui.session_state)


def test_invalid_draft_cannot_block_notes_or_render_markdown(readiness_page):
    p = readiness_page
    latest = p.days[-1]
    _seed_extra_eod_summaries(p.sql, [latest])
    result = ui_tab_journal.generate_review_draft(latest, load_day_data(latest, db_path=p.sql))
    assert result.status == "created"
    record = json.loads(result.path.read_text(encoding="utf-8"))
    payload = "![图](https://example.invalid/image)"
    record["warnings"] = [payload]
    result.path.write_text(json.dumps(record))
    p.render("journal")
    assert ("text", payload) in p.ui.messages
    record["intraday"]["missing_codes"] = None
    result.path.write_text(json.dumps(record))
    old = result.path.read_bytes()
    messages, _ = p.render("journal")
    assert "草稿格式无效" in messages
    assert f"save_note_{latest}" in {btn["key"] for btn in p.ui.buttons}
    assert result.path.read_bytes() == old


def test_draft_first_click_exposes_manual_sync_and_requires_extra_approval(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest
    from unittest.mock import Mock
    from src.config import load_local_config

    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    cfg = load_local_config(tmp_path / "absent.toml", base_dir=tmp_path)
    monkeypatch.setattr("src.review_draft.load_local_config", lambda: cfg)
    sync = Mock(side_effect=["approval_required", "synced"])
    monkeypatch.setattr(ui_tab_journal, "sync_review_code", sync)
    app = AppTest.from_string("""
import pandas as pd
from ui.tab_journal import _render_review_draft
_render_review_draft("20240108", {
    "summary": {"trade_date": "20240108"},
    "zt_pool": pd.DataFrame([{"code": "600001", "lianban_count": 3}]),
})
""", default_timeout=10)
    app.run()
    app.button[0].click().run()
    assert not app.exception and len(app.success) == 1
    assert app.selectbox[0].value == "600001" and not sync.called
    app.button[1].click().run()
    assert "批准" in app.button[1].label and app.warning
    sync.assert_called_once_with("20240108", "600001", approved=False)
    app.button[1].click().run()
    assert not app.exception and sync.call_count == 2
    sync.assert_called_with("20240108", "600001", approved=True)
