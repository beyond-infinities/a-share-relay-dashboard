"""Unified sync orchestration pipeline for the frontend Sync Center and Sidebar quick sync."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
import time
from typing import Any, Callable

from src.anomaly_monitor import sync_anomaly_candidates_qfq, sync_benchmark_indices
from src.concept_sync import rebuild_concept_daily, sync_f10_incremental_concepts
from src.db import DEFAULT_DB_PATH, get_connection, init_db, load_trade_executions
from src.history_store import DEFAULT_HISTORY_DB_PATH, get_history_connection, init_history_db
from src.history_sync import sync_baostock_history
from src.sync import sync_latest_n_days
from src.theme_engine import build_theme_waves_and_dragons, sync_pruned_5m_bars
from src.trade_analytics import refresh_trade_round_trips


@dataclass
class PipelineOptions:
    """Configuration for which stages to run in the unified sync pipeline."""

    # Stage 1: EOD post-close pools & index (SQLite market.db)
    sync_eod: bool = True
    eod_days: int = 1
    eod_force: bool = False

    # Stage 2: Baostock historical daily OHLCV + 3Y emotion rebuild (DuckDB history.duckdb)
    # Valid values: "none" | "trades_only" | "full_market"
    history_mode: str = "none"
    history_years: int = 3

    # Stage 3: Eastmoney F10 incremental modern multi-label concept tagging
    sync_concepts: bool = True
    concept_lookback_days: int = 15
    concept_force: bool = False
    concept_workers: int = 6

    # Stage 4: Theme wave rebuild (default fast 30-day incremental) & optional pruned 5-minute VWAP bars
    rebuild_waves: bool = False
    wave_mode: str = "incremental"  # "incremental" | "full"
    wave_incremental_days: int = 30
    sync_5m: bool = False
    days_5m: int = 30

    # Stage 5: Trade round-trip FIFO matching & emotion/sector/K-line attribution
    refresh_trades: bool = True


@dataclass
class PipelineStepResult:
    stage: str
    ok: bool
    summary: str
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    elapsed_sec: float = 0.0


@dataclass
class PipelineReport:
    steps: list[PipelineStepResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def all_ok(self) -> bool:
        return len(self.errors) == 0 and all(s.ok for s in self.steps)


def _is_equity_code(code: str) -> bool:
    c = str(code).strip().zfill(6)
    return len(c) == 6 and c.isdigit() and c.startswith(("00", "30", "60", "68", "8", "4", "92"))


def collect_recent_active_codes(
    lookback_days: int = 15,
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> list[str]:
    """Gather unique A-share stock codes across DuckDB recent ZT, custom themes, market.db ZT, and user trades."""
    codes: set[str] = set()

    # 1. Recent ZT stocks + CUSTOM_* theme stocks from history.duckdb
    if Path(history_db_path).exists():
        init_history_db(history_db_path)
        with get_history_connection(history_db_path, read_only=True) as conn:
            max_td = conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()[0]
            if max_td:
                cutoff = (
                    datetime.strptime(str(max_td), "%Y%m%d") - timedelta(days=int(lookback_days))
                ).strftime("%Y%m%d")
                zt_rows = conn.execute(
                    "SELECT DISTINCT code FROM daily_bars WHERE is_zt = 1 AND is_st = 0 AND trade_date >= ?",
                    [cutoff],
                ).fetchall()
                codes.update(str(r[0]).zfill(6) for r in zt_rows if r[0])
            custom_rows = conn.execute(
                "SELECT DISTINCT code FROM stock_concepts WHERE concept_code LIKE 'CUSTOM_%'"
            ).fetchall()
            codes.update(str(r[0]).zfill(6) for r in custom_rows if r[0])

    # 2. Recent EOD ZT stocks + trade executions from SQLite market.db
    # Ensures newly limit-up stocks at 15:35 get tagged immediately even before Baostock closes at 17:30
    if Path(db_path).exists():
        init_db(db_path)
        with get_connection(db_path) as conn:
            date_rows = conn.execute(
                "SELECT trade_date FROM daily_summary ORDER BY trade_date DESC LIMIT ?",
                [max(1, int(lookback_days))],
            ).fetchall()
            dates = [str(r["trade_date"]) for r in date_rows]
            if dates:
                ph = ", ".join(["?"] * len(dates))
                zt_m = conn.execute(
                    f"SELECT DISTINCT code FROM zt_pool WHERE trade_date IN ({ph})",
                    dates,
                ).fetchall()
                codes.update(str(r["code"]).zfill(6) for r in zt_m if r["code"])
            tr_m = conn.execute("SELECT DISTINCT code FROM trade_executions").fetchall()
            codes.update(str(r["code"]).zfill(6) for r in tr_m if r["code"])

    return sorted(c for c in codes if _is_equity_code(c))


def run_unified_sync_pipeline(
    options: PipelineOptions,
    *,
    bypass_proxy: bool = True,
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    status_cb: Callable[[str, float, str], None] | None = None,
) -> PipelineReport:
    """Execute selected post-close sync stages sequentially with unified progress callbacks."""
    report = PipelineReport()

    def _emit(stage: str, pct: float, msg: str) -> None:
        if status_cb:
            status_cb(stage, max(0.0, min(1.0, float(pct))), msg)

    # Determine active stage list for clean overall progress scaling
    active_stages: list[str] = []
    if options.sync_eod:
        active_stages.append("eod")
    if options.history_mode in ("trades_only", "full_market"):
        active_stages.append("history")
    if options.sync_concepts:
        active_stages.append("concepts")
    if options.rebuild_waves or options.sync_5m:
        active_stages.append("waves_5m")
    if options.refresh_trades:
        active_stages.append("trades")

    total_stages = max(1, len(active_stages))
    stage_idx = 0

    def _stage_pct(local_frac: float) -> float:
        return (stage_idx + max(0.0, min(1.0, local_frac))) / total_stages

    # --- Stage 1: EOD post-close pools & index ---
    if options.sync_eod:
        stage_name = "1. 盘后涨跌停池与大盘指数"
        t_st = time.perf_counter()
        _emit(stage_name, _stage_pct(0.05), f"准备拉取近 {options.eod_days} 个交易日收盘数据...")
        try:
            def _eod_cb(i: int, tot: int, td: str) -> None:
                _emit(stage_name, _stage_pct(i / max(tot, 1)), f"正在拉取 {td} ({i}/{tot})...")

            res = sync_latest_n_days(
                days=max(1, int(options.eod_days)),
                db_path=db_path,
                force=bool(options.eod_force),
                bypass_proxy=bypass_proxy,
                progress_cb=_eod_cb,
            )
            idx_warns: list[str] = []
            idx_rows = 0
            qfq_stocks = 0
            try:
                _emit(stage_name, _stage_pct(0.85), "顺手更新 4 条严重异动监管基准指数...")
                idx_rows, idx_warns = sync_benchmark_indices(
                    days=max(90, int(options.eod_days) + 45),
                    bypass_proxy=bypass_proxy,
                    db_path=history_db_path,
                )
                _emit(stage_name, _stage_pct(0.92), "快速补齐异动候选股前复权收盘价...")
                qfq_stocks, _ = sync_anomaly_candidates_qfq(
                    bypass_proxy=bypass_proxy,
                    db_path=db_path,
                    history_db_path=history_db_path,
                )
            except Exception as idx_exc:
                idx_warns = [f"异动基准/候选同步提示: {idx_exc}"]

            all_w = [*res.warnings, *idx_warns]
            summary = (
                f"更新 {len(res.synced_dates)} 天（{', '.join(res.synced_dates)}）"
                if res.synced_dates
                else f"跳过已存在 {len(res.skipped_dates)} 天（暂无新日更新）"
            )
            if idx_rows > 0:
                summary += f" | 基准指数 {idx_rows} 条"
            if qfq_stocks > 0:
                summary += f" | 异动前复权候选 {qfq_stocks} 股"
            step_metrics = {
                "synced_dates": list(res.synced_dates),
                "skipped_dates": list(res.skipped_dates),
                "index_rows": int(idx_rows),
                "qfq_stocks": int(qfq_stocks),
                "updated_tables": ["daily_summary", "zt_pool", "prev_zt_pool", "zb_pool", "dt_pool", "tier_promotions", "index_daily_bars", "recent_qfq_bars"],
            }
            report.steps.append(
                PipelineStepResult(stage_name, True, summary, all_w, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
            )
            report.warnings.extend(all_w)
        except Exception as exc:
            err = f"{stage_name}失败: {exc}"
            report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            report.errors.append(err)
        stage_idx += 1

    # --- Stage 2: Baostock historical daily bars (DuckDB) ---
    if options.history_mode in ("trades_only", "full_market"):
        is_full = options.history_mode == "full_market"
        stage_name = "2. Baostock 全市场历史日线底座" if is_full else "2. Baostock 交割单个股日线补齐"
        t_st = time.perf_counter()
        _emit(stage_name, _stage_pct(0.02), "连接 Baostock 历史行情服务...")
        try:
            target_codes: list[str] | None = None
            skip_reason: str | None = None
            if not is_full:
                exec_df = load_trade_executions(db_path=db_path)
                if exec_df.empty:
                    skip_reason = "当前无交割单成交记录，已跳过个股日线补齐"
                else:
                    target_codes = sorted({str(c).zfill(6) for c in exec_df["code"].dropna().tolist() if c})

            if skip_reason:
                report.steps.append(PipelineStepResult(stage_name, True, skip_reason, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            else:
                def _hist_cb(i: int, tot: int, msg: str) -> None:
                    _emit(stage_name, _stage_pct(i / max(tot, 1)), f"{msg} ({i}/{tot})")

                rep = sync_baostock_history(
                    years=max(1, int(options.history_years)),
                    codes=target_codes,
                    db_path=history_db_path,
                    rebuild=is_full,
                    progress_cb=_hist_cb,
                )
                summary = (
                    f"更新 {rep.synced_stocks} 只 / 跳过最新 {rep.skipped_stocks} 只 / "
                    f"写入 {rep.bars_written:,} 条日线"
                    + (f" / 重建大盘情绪 {rep.rebuilt_days} 天" if is_full else "")
                )
                warns = rep.errors[:5]
                step_metrics = {
                    "synced_stocks": int(rep.synced_stocks),
                    "skipped_stocks": int(rep.skipped_stocks),
                    "bars_written": int(rep.bars_written),
                    "rebuilt_days": int(rep.rebuilt_days),
                    "updated_tables": ["stock_meta", "daily_bars", "sync_checkpoint"] + (["hist_market_daily", "hist_industry_daily"] if is_full else []),
                }
                report.steps.append(
                    PipelineStepResult(stage_name, True, summary, warns, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
                )
                report.warnings.extend(warns)
        except Exception as exc:
            err = f"{stage_name}失败: {exc}"
            report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            report.errors.append(err)
        stage_idx += 1

    # --- Stage 3: Eastmoney F10 incremental modern multi-label concept tagging ---
    concept_daily_rebuilt = False
    if options.sync_concepts:
        stage_name = "3. F10 现代概念多标签增量打标"
        t_st = time.perf_counter()
        _emit(stage_name, _stage_pct(0.05), "扫描近期涨停股、交割单股与自定义题材股票...")
        try:
            active_codes = collect_recent_active_codes(
                lookback_days=max(1, int(options.concept_lookback_days)),
                db_path=db_path,
                history_db_path=history_db_path,
            )
            if not active_codes:
                report.steps.append(
                    PipelineStepResult(stage_name, True, "暂无待打标股票（请先同步盘后涨停池或历史日线）", elapsed_sec=round(time.perf_counter() - t_st, 2))
                )
            else:
                def _f10_cb(i: int, tot: int, msg: str) -> None:
                    _emit(stage_name, _stage_pct(i / max(tot, 1)), msg)

                rep = sync_f10_incremental_concepts(
                    lookback_days=max(1, int(options.concept_lookback_days)),
                    codes=active_codes,
                    force=bool(options.concept_force),
                    bypass_proxy=bypass_proxy,
                    max_workers=max(1, int(options.concept_workers)),
                    db_path=history_db_path,
                    progress_cb=_f10_cb,
                )
                concept_daily_rebuilt = True
                summary = (
                    f"目标 {rep.total_boards} 只 | 新增打标 {rep.synced_boards} 只 | "
                    f"命中缓存跳过 {rep.skipped_cached} 只 | 写入多标签关联 {rep.total_links:,} 条"
                )
                warns = rep.errors[:5]
                step_metrics = {
                    "target_stocks": int(rep.total_boards),
                    "f10_new_stocks": int(rep.synced_boards),
                    "skipped_cached": int(rep.skipped_cached),
                    "concept_links_written": int(rep.total_links),
                    "updated_tables": ["concept_meta", "stock_concepts", "stock_f10_checkpoint", "concept_daily"],
                }
                report.steps.append(
                    PipelineStepResult(stage_name, True, summary, warns, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
                )
                report.warnings.extend(warns)
        except Exception as exc:
            err = f"{stage_name}失败: {exc}"
            report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            report.errors.append(err)
        stage_idx += 1

    # --- Stage 4: Theme wave rebuild & optional pruned 5m VWAP sync ---
    if options.rebuild_waves or options.sync_5m:
        is_full_wave = options.wave_mode == "full"
        inc_days = None if is_full_wave else max(5, int(options.wave_incremental_days))
        mode_lbl = "全量3年" if is_full_wave else f"近{inc_days}天增量"
        stage_name = (
            f"4. 题材波段({mode_lbl})与剪枝5分钟VWAP"
            if options.sync_5m
            else f"4. 重算主线概念波段与龙头评分({mode_lbl})"
        )
        t_st = time.perf_counter()
        _emit(stage_name, _stage_pct(0.05), f"正在执行{mode_lbl}概念热度与主线波段重算...")
        try:
            if not Path(history_db_path).exists():
                report.steps.append(
                    PipelineStepResult(stage_name, True, "DuckDB 历史底座尚未初始化，已跳过波段重算", elapsed_sec=round(time.perf_counter() - t_st, 2))
                )
            else:
                if not concept_daily_rebuilt:
                    rebuild_concept_daily(db_path=history_db_path, incremental_days=inc_days)
                w_cnt, c_cnt = build_theme_waves_and_dragons(
                    db_path=history_db_path,
                    incremental_days=inc_days,
                )
                if options.sync_5m:
                    def _5m_cb(i: int, tot: int, msg: str) -> None:
                        _emit(stage_name, _stage_pct(0.2 + 0.75 * (i / max(tot, 1))), msg)

                    rep_5m = sync_pruned_5m_bars(
                        lookback_days=max(5, int(options.days_5m)),
                        db_path=history_db_path,
                        progress_cb=_5m_cb,
                    )
                    summary = (
                        f"库内波段 {w_cnt} 个 | 剪枝5m命中 {rep_5m.target_pairs} 组分歧日（{rep_5m.unique_stocks} 只股） | "
                        f"写入 {rep_5m.bars_written:,} 条5m线 | 龙头记录总计 {rep_5m.rescored_rows:,} 条"
                    )
                    warns = rep_5m.errors[:5]
                    step_metrics = {
                        "waves_count": int(w_cnt),
                        "bars_5m_target_pairs": int(rep_5m.target_pairs),
                        "bars_5m_written": int(rep_5m.bars_written),
                        "dragon_candidates_count": int(rep_5m.rescored_rows),
                        "updated_tables": ["concept_daily", "theme_waves", "dragon_candidates", "bars_5m"],
                    }
                    report.steps.append(
                        PipelineStepResult(stage_name, True, summary, warns, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
                    )
                    report.warnings.extend(warns)
                else:
                    summary = f"{mode_lbl}完成：库内共 {w_cnt} 个概念波段 / {c_cnt:,} 条剪枝龙头评分记录"
                    step_metrics = {
                        "waves_count": int(w_cnt),
                        "dragon_candidates_count": int(c_cnt),
                        "updated_tables": ["concept_daily", "theme_waves", "dragon_candidates"],
                    }
                    report.steps.append(
                        PipelineStepResult(stage_name, True, summary, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
                    )
        except Exception as exc:
            err = f"{stage_name}失败: {exc}"
            report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            report.errors.append(err)
        stage_idx += 1

    # --- Stage 5: Refresh trade round-trip attribution ---
    if options.refresh_trades:
        stage_name = "5. 刷新交割单大盘情绪与板块归因"
        t_st = time.perf_counter()
        _emit(stage_name, _stage_pct(0.3), "重新撮合交割单并回填大盘情绪/板块热度/K线诊断...")
        try:
            trip_cnt = refresh_trade_round_trips(db_path=db_path, history_db_path=history_db_path)
            summary = f"已刷新 {trip_cnt} 笔交易回合归因" if trip_cnt > 0 else "暂无交割单记录（跳过）"
            step_metrics = {
                "trips_refreshed": int(trip_cnt),
                "updated_tables": ["trade_round_trips"] if trip_cnt > 0 else [],
            }
            report.steps.append(
                PipelineStepResult(stage_name, True, summary, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
            )
        except Exception as exc:
            err = f"{stage_name}失败: {exc}"
            report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            report.errors.append(err)
        stage_idx += 1

    _emit("完成", 1.0, "所有勾选同步步骤已执行完毕")
    return report
