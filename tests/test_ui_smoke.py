"""Headless UI smoke tests rendering ALL 11 workspace sub-views + KPI header + K-line viewer.

Runs every real `ui/tab_*.py` render function against BOTH:
1. A brand-new empty temporary SQLite + DuckDB (verifies new-user cold start never crashes).
2. A fully populated temporary SQLite + DuckDB (verifies every chart, table, and column mapping executes cleanly).

Bypasses Windows sandbox `AppTest` socketpair hangs (PITFALL #16) while strictly guaranteeing
zero writes or reads against the user's real `data/market.db` or `data/history.duckdb`.
"""

from __future__ import annotations

from datetime import date
import functools
import inspect
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from src.config import LocalConfig
from src.db import DEFAULT_DB_PATH, init_db, load_daily_summaries, load_day_data, record_usage_event
from src.history_store import DEFAULT_HISTORY_DB_PATH, init_history_db
from src.job_logger import JobLogRecord, persist_job_log
from src.sync_jobs import SyncJobManager
from tests.test_golden_regression import _seed_golden_market
import ui.common as ui_common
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
        self.figures: list[Any] = []
        self.dataframes: list[Any] = []
        self.messages: list[tuple[str, str]] = []
        self.expanders: list[tuple[str, bool]] = []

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

    def selectbox(self, label, options, index=0, key=None, **kwargs):
        opts = list(options)
        if key and key in self.session_state and self.session_state[key] in opts:
            return self.session_state[key]
        if not opts or index is None:
            val = None
        else:
            val = opts[min(max(0, int(index)), len(opts) - 1)]
        if key:
            self.session_state[key] = val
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
        return self.text_input(label, value=value, key=key, **kwargs)

    def date_input(self, label, value=None, min_value=None, max_value=None, key=None, **kwargs):
        if key and key in self.session_state:
            return self.session_state[key]
        val = value or min_value or date.today()
        if key:
            self.session_state[key] = val
        return val

    def button(self, *args, **kwargs):
        return False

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

    def metric(self, *args, **kwargs):
        return None

    def markdown(self, body, *args, **kwargs):
        self.messages.append(("markdown", str(body)))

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

    def toast(self, *args, **kwargs):
        return None

    def rerun(self, *args, **kwargs):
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

    # Unwrap @st.fragment on _render_live_job_history so it runs directly under dummy_st
    raw_live_fn = getattr(ui_tab_sync._render_live_job_history, "__wrapped__", ui_tab_sync._render_live_job_history)
    monkeypatch.setattr(ui_tab_sync, "_render_live_job_history", raw_live_fn)

    # Redirect SyncJobManager singleton to temp DBs
    tmp_mgr = SyncJobManager(max_history=5, db_path=sql_db, history_db_path=duck_db, log_dir=log_dir, persist=True)
    for mod in (ui_common, ui_comp_sync, ui_tab_dragon, ui_tab_sync):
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
    monkeypatch.setattr(ui_tab_strategy, "cached_history_stats", ui_common.cached_history_stats)
    monkeypatch.setattr(ui_tab_sync, "cached_data_readiness", ui_common.cached_data_readiness)
    monkeypatch.setattr(ui_stock_viewer, "cached_stock_kline_bundle", ui_common.cached_stock_kline_bundle)

    # Redirect direct DB helper imports inside each UI module
    sql_fn_names = (
        "list_synced_dates",
        "load_daily_summaries",
        "load_day_data",
        "load_recent_zt_industries",
        "load_round_trips",
        "load_trade_executions",
        "load_strategy_runs",
        "load_usage_summary",
        "record_usage_event",
        "update_daily_note",
        "load_persisted_job_logs",
    )
    duck_fn_names = (
        "get_history_stats",
        "get_dragon_stats",
        "load_f10_stats",
        "load_custom_themes",
        "load_theme_waves",
        "load_dragon_candidates_for_waves",
        "load_stocks_preclose_on_date",
        "load_bars_5m",
        "load_recent_concept_heat",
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
