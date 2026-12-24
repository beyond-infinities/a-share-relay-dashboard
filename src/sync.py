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
) -> SyncResult:
    """Fetch and store post-close snapshots for the specified trading dates (YYYYMMDD)."""
    result = SyncResult()
    if not dates:
        return result

    ordered = sorted(set(dates))
    existing = set(list_synced_dates(db_path)) if not force else set()
    to_fetch = [d for d in ordered if d not in existing]
    result.skipped_dates = [d for d in ordered if d in existing]

    if not to_fetch:
        return result

    index_map = fetch_index_series(
        start_date=to_fetch[0],
        end_date=to_fetch[-1],
        bypass_proxy=bypass_proxy,
    )

    total = len(to_fetch)
    for idx, td in enumerate(to_fetch, start=1):
        if progress_cb:
            progress_cb(idx, total, td)
        pools, warnings, has_failure = fetch_day_pools(td, bypass_proxy=bypass_proxy)
        result.warnings.extend(warnings)

        if has_failure:
            result.warnings.append(f"{td}: 部分接口拉取异常，为防止写入残缺统计（如跌停数归零），已跳过保存")
            result.failed_dates.append(td)
            result.skipped_dates.append(td)
            continue

        zt_df = pools["zt_pool"]
        prev_zt_df = pools["prev_zt_pool"]
        zb_df = pools["zb_pool"]
        dt_df = pools["dt_pool"]

        if td not in index_map and zt_df.empty and prev_zt_df.empty:
            result.warnings.append(f"{td}: 暂无收盘数据（可能尚未收盘或非交易日），已跳过")
            result.failed_dates.append(td)
            result.skipped_dates.append(td)
            continue

        annotated_prev = annotate_prev_zt_promotions(prev_zt_df, zt_df)
        promotions_df = compute_tier_promotions(annotated_prev)
        summary = build_daily_summary(
            zt_df=zt_df,
            prev_zt_df=annotated_prev,
            zb_df=zb_df,
            dt_df=dt_df,
            promotions_df=promotions_df,
            index_info=index_map.get(td),
        )
        save_day_snapshot(
            trade_date=td,
            summary=summary,
            zt_df=zt_df,
            prev_zt_df=annotated_prev,
            zb_df=zb_df,
            dt_df=dt_df,
            promotions_df=promotions_df,
            db_path=db_path,
        )
        result.synced_dates.append(td)

    if result.synced_dates and refresh_trades:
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
    )
