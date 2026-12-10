"""Resumable Baostock historical downloader and 2-3 year emotion/sector reconstruction engine."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from src.analytics import compute_emotion_score_and_phase
from src.history_store import (
    DEFAULT_HISTORY_DB_PATH,
    get_history_connection,
    init_history_db,
    load_sync_checkpoints,
    update_sync_checkpoints,
    upsert_daily_bars,
    upsert_stock_meta,
)


@dataclass
class HistorySyncReport:
    total_stocks: int = 0
    synced_stocks: int = 0
    skipped_stocks: int = 0
    bars_written: int = 0
    rebuilt_days: int = 0
    errors: list[str] = field(default_factory=list)


def classify_board_and_limit(code: str) -> tuple[str, float]:
    """Return (board_type, standard_limit_pct) for a 6-digit A-share stock code."""
    c = str(code).zfill(6)
    if c.startswith(("300", "301")):
        return "CHINEXT", 20.0
    if c.startswith(("688", "689")):
        return "STAR", 20.0
    if c.startswith(("8", "4", "92")):
        return "BSE", 30.0
    return "MAIN", 10.0


def is_a_share_equity(bs_code: str) -> bool:
    """Filter Baostock codes to A-share equities (exclude indices/ETFs/bonds)."""
    if "." not in bs_code:
        return False
    prefix, raw = bs_code.lower().split(".", 1)
    if prefix == "sh":
        return raw.startswith(("600", "601", "603", "605", "688", "689"))
    if prefix == "sz":
        return raw.startswith(("000", "001", "002", "003", "300", "301"))
    return False


def to_bs_code(code: str) -> str:
    """Convert a 6-digit A-share code into Baostock 'sh.xxxxxx' / 'sz.xxxxxx' format."""
    c = str(code).zfill(6)
    if c.startswith(("6", "9")):
        return f"sh.{c}"
    return f"sz.{c}"


def annotate_bars_limit_and_lianban(df: pd.DataFrame) -> pd.DataFrame:
    """Compute is_zt, is_dt, touched_zt (broken board), and consecutive lianban_count per stock."""
    if df.empty:
        return df.copy()
    out = df.copy()
    out = out.sort_values(["code", "trade_date"], ascending=True).reset_index(drop=True)

    for col in ("open", "high", "low", "close", "preclose", "volume", "amount", "turnover", "pct_chg"):
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out["is_st"] = pd.to_numeric(out.get("is_st", 0), errors="coerce").fillna(0).astype(int)
    out["tradestatus"] = pd.to_numeric(out.get("tradestatus", 1), errors="coerce").fillna(1).astype(int)

    board_limits = out["code"].astype(str).apply(lambda c: classify_board_and_limit(c)[1])
    eff_limit = np.where((out["is_st"] == 1) & (board_limits == 10.0), 5.0, board_limits)

    pre = out["preclose"].fillna(0.0).to_numpy(dtype=float)
    valid = (pre > 0) & (out["tradestatus"].to_numpy() == 1)
    limit_up = np.round(pre * (1.0 + eff_limit / 100.0), 2)
    limit_down = np.round(pre * (1.0 - eff_limit / 100.0), 2)

    close_arr = out["close"].fillna(0.0).to_numpy(dtype=float)
    high_arr = out["high"].fillna(0.0).to_numpy(dtype=float)

    is_zt = valid & (close_arr >= limit_up - 0.005)
    is_dt = valid & (close_arr <= limit_down + 0.005)
    touched_zt = valid & (~is_zt) & (high_arr >= limit_up - 0.005)

    out["is_zt"] = is_zt.astype(int)
    out["is_dt"] = is_dt.astype(int)
    out["touched_zt"] = touched_zt.astype(int)

    # Compute consecutive limit-up streak per stock
    lianban = np.zeros(len(out), dtype=int)
    codes = out["code"].astype(str).to_numpy()
    zt_arr = out["is_zt"].to_numpy()
    streak = 0
    prev_code = ""
    for i in range(len(out)):
        if codes[i] != prev_code:
            streak = 0
            prev_code = codes[i]
        if zt_arr[i] == 1:
            streak += 1
        else:
            streak = 0
        lianban[i] = streak
    out["lianban_count"] = lianban
    return out


def rebuild_historical_emotion(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> int:
    """Reconstruct hist_market_daily and hist_industry_daily from stored daily_bars in DuckDB."""
    init_history_db(db_path)
    with get_history_connection(db_path) as conn:
        bars = conn.execute(
            """
            SELECT b.trade_date, b.code, b.close, b.preclose, b.amount, b.pct_chg,
                   b.tradestatus, b.is_zt, b.is_dt, b.touched_zt, b.lianban_count,
                   COALESCE(NULLIF(m.industry, ''), '未分类') AS industry
            FROM daily_bars b
            LEFT JOIN stock_meta m ON b.code = m.code
            WHERE b.tradestatus = 1
            ORDER BY b.code ASC, b.trade_date ASC
            """
        ).df()

    if bars.empty:
        return 0

    bars["prev_is_zt"] = bars.groupby("code")["is_zt"].shift(1).fillna(0).astype(int)
    bars["prev_lianban"] = bars.groupby("code")["lianban_count"].shift(1).fillna(0).astype(int)

    # 1. Industry daily strength + rank_by_zt
    ind_daily = (
        bars.groupby(["trade_date", "industry"], as_index=False)
        .agg(
            zt_count=("is_zt", "sum"),
            lianban_count=("lianban_count", lambda s: int((s >= 2).sum())),
            max_height=("lianban_count", "max"),
            avg_pct=("pct_chg", "mean"),
            total_amount=("amount", "sum"),
        )
    )
    ind_daily["avg_pct"] = ind_daily["avg_pct"].fillna(0.0).round(2)
    ind_daily["total_amount"] = ind_daily["total_amount"].fillna(0.0)
    ind_daily = ind_daily.sort_values(
        ["trade_date", "zt_count", "lianban_count", "avg_pct"],
        ascending=[True, False, False, False],
    )
    ind_daily["rank_by_zt"] = ind_daily.groupby("trade_date").cumcount() + 1

    # 2. Market daily summary
    mkt_rows: list[dict[str, Any]] = []
    ind_top_map: dict[str, list[dict[str, Any]]] = {}
    for td, grp in ind_daily[ind_daily["zt_count"] > 0].groupby("trade_date"):
        top3 = grp.head(5)
        ind_top_map[str(td)] = [
            {"industry": str(r["industry"]), "zt_count": int(r["zt_count"]), "lianban_count": int(r["lianban_count"])}
            for _, r in top3.iterrows()
        ]

    for td, day_df in bars.groupby("trade_date", sort=True):
        td_str = str(td)
        zt_count = int(day_df["is_zt"].sum())
        lianban_count = int((day_df["lianban_count"] >= 2).sum())
        dt_count = int(day_df["is_dt"].sum())
        zb_count = int(day_df["touched_zt"].sum())
        denom = zt_count + zb_count
        zb_rate = round(zb_count / denom * 100.0, 1) if denom > 0 else 0.0
        max_height = int(day_df["lianban_count"].max()) if not day_df.empty else 0
        up_count = int((day_df["pct_chg"] > 0).sum())
        down_count = int((day_df["pct_chg"] < 0).sum())
        total_amount = float(day_df["amount"].fillna(0.0).sum())

        prev_zt = day_df[day_df["prev_is_zt"] == 1]
        prev_zt_avg_pct = round(float(prev_zt["pct_chg"].mean()), 2) if not prev_zt.empty else 0.0
        prev_zt_win_rate = round(float((prev_zt["pct_chg"] > 0).mean() * 100.0), 1) if not prev_zt.empty else 0.0

        prev_lb = day_df[day_df["prev_lianban"] >= 2]
        if not prev_lb.empty:
            prev_lb_avg_pct = round(float(prev_lb["pct_chg"].mean()), 2)
            promo_lb_rate = round(float((prev_lb["is_zt"] == 1).mean() * 100.0), 1)
        else:
            prev_lb_avg_pct = prev_zt_avg_pct
            promo_lb_rate = None

        t1 = day_df[day_df["prev_lianban"] == 1]
        promo_12 = round(float((t1["is_zt"] == 1).mean() * 100.0), 1) if not t1.empty else None
        t2 = day_df[day_df["prev_lianban"] == 2]
        promo_23 = round(float((t2["is_zt"] == 1).mean() * 100.0), 1) if not t2.empty else None

        metrics = {
            "max_height": max_height,
            "zt_count": zt_count,
            "dt_count": dt_count,
            "zb_rate": zb_rate,
            "prev_lb_avg_pct": prev_lb_avg_pct,
            "promo_lb_rate": promo_lb_rate,
            "promo_1_to_2_rate": promo_12,
        }
        score, phase = compute_emotion_score_and_phase(metrics)

        mkt_rows.append(
            {
                "trade_date": td_str,
                "zt_count": zt_count,
                "lianban_count": lianban_count,
                "dt_count": dt_count,
                "zb_count": zb_count,
                "zb_rate": zb_rate,
                "max_height": max_height,
                "up_count": up_count,
                "down_count": down_count,
                "total_amount": round(total_amount, 2),
                "prev_zt_avg_pct": prev_zt_avg_pct,
                "prev_lb_avg_pct": prev_lb_avg_pct,
                "prev_zt_win_rate": prev_zt_win_rate,
                "promo_1_to_2_rate": promo_12,
                "promo_2_to_3_rate": promo_23,
                "promo_lb_rate": promo_lb_rate,
                "emotion_score": score,
                "emotion_phase": phase,
                "top_industries_json": json.dumps(ind_top_map.get(td_str, []), ensure_ascii=False),
            }
        )

    mkt_df = pd.DataFrame(mkt_rows).sort_values("trade_date").reset_index(drop=True)
    mkt_df["amount_ma5"] = mkt_df["total_amount"].rolling(5, min_periods=1).mean().round(2)
    mkt_df["amount_ratio_ma5"] = (
        (mkt_df["total_amount"] / mkt_df["amount_ma5"]).where(mkt_df["amount_ma5"] > 0, 1.0).round(2)
    )

    cols_mkt = [
        "trade_date",
        "zt_count",
        "lianban_count",
        "dt_count",
        "zb_count",
        "zb_rate",
        "max_height",
        "up_count",
        "down_count",
        "total_amount",
        "amount_ma5",
        "amount_ratio_ma5",
        "prev_zt_avg_pct",
        "prev_lb_avg_pct",
        "prev_zt_win_rate",
        "promo_1_to_2_rate",
        "promo_2_to_3_rate",
        "promo_lb_rate",
        "emotion_score",
        "emotion_phase",
        "top_industries_json",
    ]
    mkt_df = mkt_df[cols_mkt]

    with get_history_connection(db_path) as conn:
        conn.execute("DELETE FROM hist_market_daily")
        conn.register("tmp_mkt", mkt_df)
        conn.execute(f"INSERT INTO hist_market_daily ({', '.join(cols_mkt)}) SELECT {', '.join(cols_mkt)} FROM tmp_mkt")
        conn.unregister("tmp_mkt")

        conn.execute("DELETE FROM hist_industry_daily")
        conn.register("tmp_ind", ind_daily)
        conn.execute(
            """
            INSERT INTO hist_industry_daily
            (trade_date, industry, zt_count, lianban_count, max_height, avg_pct, total_amount, rank_by_zt)
            SELECT trade_date, industry, zt_count, lianban_count, max_height, avg_pct, total_amount, rank_by_zt
            FROM tmp_ind
            """
        )
        conn.unregister("tmp_ind")

    return len(mkt_df)


def _fetch_bs_table(rs: Any) -> pd.DataFrame:
    rows: list[list[str]] = []
    while rs.error_code == "0" and rs.next():
        rows.append(rs.get_row_data())
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=rs.fields)


def sync_baostock_history(
    *,
    years: int = 3,
    end_date: str | None = None,
    codes: list[str] | None = None,
    batch_size: int = 50,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    rebuild: bool = True,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> HistorySyncReport:
    """Download/incrementally sync A-share daily OHLCV history from Baostock into DuckDB."""
    import baostock as bs

    init_history_db(db_path)
    report = HistorySyncReport()

    target_end_dt = pd.to_datetime(end_date).to_pydatetime() if end_date else datetime.now()
    if not end_date and (target_end_dt.hour < 15):
        target_end_dt = target_end_dt - timedelta(days=1)
    end_dash = target_end_dt.strftime("%Y-%m-%d")
    end_ymd = target_end_dt.strftime("%Y%m%d")
    start_dash = (target_end_dt - timedelta(days=int(years * 366))).strftime("%Y-%m-%d")

    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"Baostock 登录失败: {lg.error_code} {lg.error_msg}")

    try:
        # 1. Fetch stock industry classification
        ind_df = _fetch_bs_table(bs.query_stock_industry())
        ind_map: dict[str, tuple[str, str]] = {}
        if not ind_df.empty:
            for _, r in ind_df.iterrows():
                bs_c = str(r.get("code", ""))
                ind_map[bs_c] = (str(r.get("code_name", "")), str(r.get("industry", "")))

        # 2. Resolve universe of stocks
        if codes:
            bs_codes = sorted({to_bs_code(c) for c in codes if c})
            meta_rows = []
            for bc in bs_codes:
                short_c = bc.split(".", 1)[1]
                board, lim = classify_board_and_limit(short_c)
                nm, ind = ind_map.get(bc, ("", ""))
                meta_rows.append(
                    {"code": short_c, "bs_code": bc, "name": nm, "industry": ind, "board": board, "limit_pct": lim}
                )
        else:
            # Find latest available trade day for query_all_stock
            all_df = pd.DataFrame()
            for back in range(0, 10):
                probe_day = (target_end_dt - timedelta(days=back)).strftime("%Y-%m-%d")
                all_df = _fetch_bs_table(bs.query_all_stock(day=probe_day))
                if not all_df.empty:
                    break
            if all_df.empty:
                raise RuntimeError("Baostock 无法获取全市场股票列表（请稍后重试）")

            meta_rows = []
            for _, r in all_df.iterrows():
                bc = str(r.get("code", ""))
                if not is_a_share_equity(bc):
                    continue
                short_c = bc.split(".", 1)[1]
                board, lim = classify_board_and_limit(short_c)
                ind_name, ind = ind_map.get(bc, ("", ""))
                name = str(r.get("code_name", "")) or ind_name
                meta_rows.append(
                    {"code": short_c, "bs_code": bc, "name": name, "industry": ind, "board": board, "limit_pct": lim}
                )

        meta_df = pd.DataFrame(meta_rows).drop_duplicates(subset=["code"])
        upsert_stock_meta(meta_df, db_path=db_path)

        checkpoints = load_sync_checkpoints(db_path=db_path)
        report.total_stocks = len(meta_df)

        fields = "date,code,open,high,low,close,preclose,volume,amount,turn,pctChg,isST,tradestatus"
        batch_frames: list[pd.DataFrame] = []
        batch_cps: list[tuple[str, str, int]] = []

        for idx, row in enumerate(meta_df.itertuples(index=False), start=1):
            short_c = str(row.code)
            bc = str(row.bs_code)
            last_done = checkpoints.get(short_c, "")
            if last_done >= end_ymd:
                report.skipped_stocks += 1
                if progress_cb and (idx % 100 == 0 or idx == report.total_stocks):
                    progress_cb(idx, report.total_stocks, f"跳过已最新 {short_c}")
                continue

            # Fetch with 15-day overlap so lianban streaks stay continuous across incremental syncs
            if last_done:
                inc_start = (datetime.strptime(last_done, "%Y%m%d") - timedelta(days=20)).strftime("%Y-%m-%d")
            else:
                inc_start = start_dash

            if progress_cb and (idx % 10 == 0 or idx == 1 or idx == report.total_stocks):
                progress_cb(idx, report.total_stocks, f"拉取 {short_c} {row.name}")

            rs = bs.query_history_k_data_plus(
                bc,
                fields,
                start_date=inc_start,
                end_date=end_dash,
                frequency="d",
                adjustflag="3",  # unadjusted prices needed for exact limit-up/down checks
            )
            if rs.error_code != "0":
                report.errors.append(f"{bc}: {rs.error_msg}")
                continue

            raw = _fetch_bs_table(rs)
            if raw.empty:
                batch_cps.append((short_c, end_ymd, 0))
                continue

            norm = pd.DataFrame(
                {
                    "trade_date": raw["date"].astype(str).str.replace("-", "", regex=False),
                    "code": short_c,
                    "open": raw["open"],
                    "high": raw["high"],
                    "low": raw["low"],
                    "close": raw["close"],
                    "preclose": raw["preclose"],
                    "volume": raw["volume"],
                    "amount": raw["amount"],
                    "turnover": raw["turn"],
                    "pct_chg": raw["pctChg"],
                    "is_st": raw["isST"],
                    "tradestatus": raw["tradestatus"],
                }
            )
            annotated = annotate_bars_limit_and_lianban(norm)
            batch_frames.append(annotated)
            max_td = str(annotated["trade_date"].max())
            batch_cps.append((short_c, max(max_td, end_ymd), len(annotated)))
            report.synced_stocks += 1

            if len(batch_frames) >= batch_size:
                merged = pd.concat(batch_frames, ignore_index=True)
                report.bars_written += upsert_daily_bars(merged, db_path=db_path)
                update_sync_checkpoints(batch_cps, db_path=db_path)
                batch_frames.clear()
                batch_cps.clear()

        if batch_frames:
            merged = pd.concat(batch_frames, ignore_index=True)
            report.bars_written += upsert_daily_bars(merged, db_path=db_path)
        if batch_cps:
            update_sync_checkpoints(batch_cps, db_path=db_path)

    finally:
        bs.logout()

    if rebuild:
        report.rebuilt_days = rebuild_historical_emotion(db_path=db_path)

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="同步 A 股历史日线到 DuckDB 并重建历史情绪与板块热度")
    parser.add_argument("--years", type=int, default=3, help="回溯年数（默认 3 年）")
    parser.add_argument("--codes", type=str, default="", help="仅同步指定股票代码（逗号分隔，如 000158,000766）")
    parser.add_argument("--trades-only", action="store_true", help="仅同步本地交割单中涉及的股票日线（秒级完成）")
    parser.add_argument("--rebuild-only", action="store_true", help="不拉新行情，仅重新计算历史情绪与板块热度")
    args = parser.parse_args()

    if args.rebuild_only:
        days = rebuild_historical_emotion()
        print(f"已重建 {days} 个交易日的历史情绪与行业热度。")
        return

    code_list: list[str] | None = None
    if args.trades_only:
        from src.db import load_trade_executions

        exec_df = load_trade_executions()
        code_list = sorted(set(exec_df["code"].dropna().astype(str).tolist())) if not exec_df.empty else []
        if not code_list:
            print("本地暂无交割单记录，无需同步。")
            return
        print(f"即将同步交割单涉及的 {len(code_list)} 只股票近 {args.years} 年日线...")
    elif args.codes.strip():
        code_list = [c.strip() for c in args.codes.split(",") if c.strip()]

    def _cb(idx: int, total: int, msg: str) -> None:
        print(f"[{idx}/{total}] {msg}", flush=True)

    rep = sync_baostock_history(
        years=args.years,
        codes=code_list,
        rebuild=(code_list is None),
        progress_cb=_cb,
    )
    print(
        f"同步完成: 总计 {rep.total_stocks} 只 | 新增/更新 {rep.synced_stocks} 只 | 跳过 {rep.skipped_stocks} 只 | "
        f"写入日线 {rep.bars_written} 条 | 重建市场情绪 {rep.rebuilt_days} 天 | 错误 {len(rep.errors)}"
    )
    if rep.errors:
        print("前 5 条错误:", rep.errors[:5])

    from src.trade_analytics import refresh_trade_round_trips

    trips = refresh_trade_round_trips()
    print(f"已自动刷新 {trips} 笔交割单回合的自动归因。")


if __name__ == "__main__":
    main()
