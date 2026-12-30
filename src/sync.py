"""Sync orchestration for fetching post-close A-share data into SQLite."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from src.analytics import (
    annotate_prev_zt_promotions,
    build_daily_summary,
    compute_tier_promotions,
)
from src.db import DEFAULT_DB_PATH, list_synced_dates, save_day_snapshot
from src.fetcher import fetch_day_pools, fetch_index_series, get_recent_trade_dates
from src.historical_pools import HistoricalPools
from src.history_store import DEFAULT_HISTORY_DB_PATH
from src.sync_target import valid_index_close
from src.trade_analytics import refresh_trade_round_trips


@dataclass
class SyncResult:
    synced_dates: list[str] = field(default_factory=list)
    skipped_dates: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    failed_dates: list[str] = field(default_factory=list)


def sync_trade_dates(
    dates: list[str],
    db_path: Path | str = DEFAULT_DB_PATH,
    force: bool = False,
    bypass_proxy: bool = False,
    progress_cb: Callable[[int, int, str], None] | None = None,
    *,
    refresh_trades: bool = True,
    history_db_path: Path | str | None = None,
    missing_only: bool = False,
) -> SyncResult:
    """Fetch and store post-close snapshots for the specified trading dates (YYYYMMDD)."""
    if missing_only and force:
        raise ValueError("仅补缺与强制刷新互斥")
    result = SyncResult()
    if not dates:
        return result

    ordered = sorted(set(dates))
    if history_db_path is None and Path(db_path) == Path(DEFAULT_DB_PATH):
        history_db_path = DEFAULT_HISTORY_DB_PATH
    existing = set(list_synced_dates(db_path))
    to_fetch = [d for d in ordered if force or d not in existing]
    result.skipped_dates = [d for d in ordered if not force and d in existing]

    if not to_fetch:
        return result

    index_map = fetch_index_series(
        start_date=to_fetch[0],
        end_date=to_fetch[-1],
        bypass_proxy=bypass_proxy,
    )

    total = len(to_fetch)
    def save_one(td: str) -> None:
        index = index_map.get(td)
        if not index or not valid_index_close(index.get("sh_index_close")):
            result.warnings.append(f"{td}: 缺少有效上证收盘价，已跳过当日快照")
            result.failed_dates.append(td)
            result.skipped_dates.append(td)
            return
        backfill = None
        if td not in existing and history_db_path:
            backfill = HistoricalPools(td, db_path, history_db_path, index.get("previous_trade_date"))
        kwargs = {"backfill": backfill} if backfill else {}
        pools, warnings, has_failure = fetch_day_pools(td, bypass_proxy=bypass_proxy, **kwargs)
        result.warnings.extend(warnings)

        if has_failure:
            result.warnings.append(f"{td}: 部分接口拉取异常，为防止写入残缺统计（如跌停数归零），已跳过保存")
            result.failed_dates.append(td)
            result.skipped_dates.append(td)
            return

        zt_df = pools["zt_pool"]
        prev_zt_df = pools["prev_zt_pool"]
        zb_df = pools["zb_pool"]
        dt_df = pools["dt_pool"]

        annotated_prev = annotate_prev_zt_promotions(prev_zt_df, zt_df)
        promotions_df = compute_tier_promotions(annotated_prev)
        summary = build_daily_summary(
            zt_df=zt_df,
            prev_zt_df=annotated_prev,
            zb_df=zb_df,
            dt_df=dt_df,
            promotions_df=promotions_df,
            index_info=index,
        )
        saved = save_day_snapshot(
            trade_date=td,
            summary=summary,
            zt_df=zt_df,
            prev_zt_df=annotated_prev,
            zb_df=zb_df,
            dt_df=dt_df,
            promotions_df=promotions_df,
            db_path=db_path,
            missing_only=missing_only or bool(backfill and backfill.verified),
        )
        if saved is False:
            result.warnings.append(f"{td}: 已有快照或明细，历史补录未覆盖")
            result.failed_dates.append(td)
            result.skipped_dates.append(td)
            return
        result.synced_dates.append(td)

    for idx, td in enumerate(to_fetch, start=1):
        try:
            if progress_cb:
                progress_cb(idx, total, td)
            save_one(td)
        except Exception:
            if not missing_only:
                raise
            # Prior days committed independently. Preserve those receipts, and
            # stop before another day's previous-pool comparison can be affected.
            result.failed_dates.extend(to_fetch[idx - 1:])
            result.skipped_dates.extend(to_fetch[idx - 1:])
            result.warnings.append(f"{td}: 盘后补录中断，保留已确认日期，其余待核")
            break

    if result.synced_dates and refresh_trades and not missing_only:
        if history_db_path is not None:
            refresh_trade_round_trips(db_path=db_path, history_db_path=history_db_path)
        else:
            refresh_trade_round_trips(db_path=db_path)

    return result


def sync_latest_n_days(
    days: int = 1,
    db_path: Path | str = DEFAULT_DB_PATH,
    force: bool = False,
    bypass_proxy: bool = False,
    progress_cb: Callable[[int, int, str], None] | None = None,
    *,
    refresh_trades: bool = True,
    history_db_path: Path | str | None = None,
) -> SyncResult:
    """Resolve the latest `days` trading dates and sync them into SQLite."""
    dates = get_recent_trade_dates(count=days, bypass_proxy=bypass_proxy)
    return sync_trade_dates(
        dates=dates,
        db_path=db_path,
        force=force,
        bypass_proxy=bypass_proxy,
        progress_cb=progress_cb,
        refresh_trades=refresh_trades,
        history_db_path=history_db_path,
    )
