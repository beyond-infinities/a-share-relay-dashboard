"""FIFO round-trip trade matching, automated BS diagnosis, and market emotion/sector attribution."""

from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Any

import pandas as pd

from src.common.stock_codes import is_etf_code as _is_etf_code
from src.db import (
    DEFAULT_DB_PATH,
    load_market_context_for_dates,
    load_trade_executions,
    replace_round_trips,
)
from src.history_store import (
    DEFAULT_HISTORY_DB_PATH,
    load_hist_context_for_trades,
    get_history_connection,
)


def _tier_label(is_zt: int, lianban: int) -> str:
    if not is_zt:
        return "非涨停买入"
    if lianban <= 1:
        return "首板"
    if lianban == 2:
        return "2板"
    return "3板+高标"


def _holding_days(entry_date: str, exit_date: str) -> int:
    if not entry_date or not exit_date:
        return 0
    try:
        d1 = pd.to_datetime(entry_date)
        d2 = pd.to_datetime(exit_date)
        return max(0, int((d2 - d1).days))
    except Exception:
        return 0


def diagnose_entry_bs(
    *,
    code: str = "",
    entry_is_zt: int,
    entry_lianban: int,
    entry_sector_rank: int | None,
    entry_bar: dict[str, Any] | None,
    entry_amount_ratio: float | None,
) -> str:
    """Generate an automatic entry-point (B) behavioral diagnosis combining sector heat & bar action."""
    if entry_sector_rank is not None:
        if entry_sector_rank <= 3:
            sector_tag = "主线前排"
        elif entry_sector_rank <= 10:
            sector_tag = "次主线"
        else:
            sector_tag = "非主线"
    else:
        sector_tag = ""

    touched_zt = int(entry_bar.get("touched_zt") or 0) if entry_bar else 0
    pct_chg = float(entry_bar["pct_chg"]) if (entry_bar and pd.notna(entry_bar.get("pct_chg"))) else None
    preclose = float(entry_bar["preclose"]) if (entry_bar and pd.notna(entry_bar.get("preclose"))) else 0.0
    open_px = float(entry_bar["open"]) if (entry_bar and pd.notna(entry_bar.get("open"))) else 0.0
    open_gap = ((open_px - preclose) / preclose * 100.0) if (preclose > 0 and open_px > 0) else None

    if entry_is_zt == 1 and entry_lianban >= 2:
        action = "连板接力封板"
    elif entry_is_zt == 1:
        action = "首板启动封板"
    elif touched_zt == 1:
        action = "打板炸板分歧"
    elif open_gap is not None and pct_chg is not None:
        if open_gap >= 2.0 and pct_chg >= 3.0:
            action = "高开弱转强"
        elif open_gap <= -2.0 and pct_chg >= 0.0:
            action = "低开分歧强承接"
        elif open_gap <= -2.0 and pct_chg < 0.0:
            action = "低吸试错承接弱"
        elif pct_chg <= -5.0:
            action = "大跌抄底/接飞刀"
        else:
            action = "震荡换手介入"
    elif _is_etf_code(code):
        action = "ETF波段介入"
    else:
        action = "常规介入(待补历史日线)"

    vol_suffix = ""
    if entry_amount_ratio is not None:
        if entry_amount_ratio >= 1.15:
            vol_suffix = "(放量)"
        elif entry_amount_ratio <= 0.85:
            vol_suffix = "(缩量)"

    prefix = f"{sector_tag}·" if sector_tag else ""
    return f"{prefix}{action}{vol_suffix}"


def diagnose_exit_bs(
    *,
    status: str,
    return_pct: float,
    exit_emotion_phase: str,
    post_exit_3d_max_pct: float | None,
) -> str:
    """Generate an automatic exit-point (S) diagnosis including 3-day post-exit follow-through."""
    if status != "CLOSED":
        return "持仓中"

    if return_pct > 0.2:
        if post_exit_3d_max_pct is not None and post_exit_3d_max_pct >= 12.0:
            return f"盈利卖飞(后3日+{post_exit_3d_max_pct:.1f}%)"
        if "高潮" in (exit_emotion_phase or ""):
            return "高潮兑现止盈"
        return "正常止盈兑现"

    if return_pct < -0.2:
        if post_exit_3d_max_pct is not None and post_exit_3d_max_pct >= 10.0:
            return f"止损倒在黎明前(后3日+{post_exit_3d_max_pct:.1f}%)"
        if post_exit_3d_max_pct is not None and post_exit_3d_max_pct <= 2.0:
            return "及时止损避坑"
        return "分歧走弱止损"

    return "平盘换仓"


def _build_trip_record(
    *,
    seq: int,
    code: str,
    name: str,
    entry_date: str,
    exit_date: str,
    status: str,
    buy_qty: int,
    sell_qty: int,
    buy_amount: float,
    sell_amount: float,
    total_fees: float,
    summary_map: dict[str, dict[str, Any]],
    zt_map: dict[tuple[str, str], dict[str, Any]],
    hist_market_map: dict[str, dict[str, Any]] | None = None,
    hist_bar_map: dict[tuple[str, str], dict[str, Any]] | None = None,
    hist_ind_map: dict[tuple[str, str], dict[str, Any]] | None = None,
    post_exit_max_map: dict[tuple[str, str, float], float] | None = None,
) -> dict[str, Any]:
    avg_buy = round(buy_amount / buy_qty, 4) if buy_qty > 0 else 0.0
    avg_sell = round(sell_amount / sell_qty, 4) if sell_qty > 0 else None

    if status == "CLOSED":
        net_pnl = round(sell_amount - buy_amount - total_fees, 2)
        cost_basis = buy_amount + total_fees
        ret_pct = round(net_pnl / cost_basis * 100.0, 2) if cost_basis > 0 else 0.0
        h_days = _holding_days(entry_date, exit_date)
    else:
        net_pnl = 0.0
        ret_pct = 0.0
        h_days = 0

    h_mkt = hist_market_map or {}
    h_bar = hist_bar_map or {}
    h_ind = hist_ind_map or {}

    entry_sum = summary_map.get(entry_date) or h_mkt.get(entry_date) or {}
    exit_sum = (summary_map.get(exit_date) or h_mkt.get(exit_date) or {}) if exit_date else {}
    zt_info = zt_map.get((entry_date, code))
    bar_info = h_bar.get((entry_date, code))

    if zt_info:
        entry_is_zt = 1
        entry_lianban = int(zt_info["lianban_count"])
        entry_industry = str(zt_info.get("industry") or "")
    elif bar_info:
        entry_is_zt = int(bar_info.get("is_zt") or 0)
        entry_lianban = int(bar_info.get("lianban_count") or 0)
        entry_industry = str(bar_info.get("industry") or "")
    else:
        entry_is_zt = 0
        entry_lianban = 0
        entry_industry = ""

    # Capital volume ratio from historical DuckDB market summary if available
    hist_entry_mkt = h_mkt.get(entry_date, {})
    entry_amount_ratio = hist_entry_mkt.get("amount_ratio_ma5")
    if entry_amount_ratio is not None and pd.notna(entry_amount_ratio):
        entry_amount_ratio = round(float(entry_amount_ratio), 2)
    else:
        entry_amount_ratio = None

    entry_sector_rank: int | None = None
    # Match against DuckDB hist_industry_daily using Baostock CSRC industry first (avoid Eastmoney vs CSRC naming mismatch)
    rank_ind_key = (str(bar_info.get("industry") or "") if bar_info else "") or entry_industry
    if rank_ind_key and (entry_date, rank_ind_key) in h_ind:
        rank_val = h_ind[(entry_date, rank_ind_key)].get("rank_by_zt")
        if rank_val is not None and pd.notna(rank_val):
            entry_sector_rank = int(rank_val)

    post_exit_3d_max_pct: float | None = None
    if status == "CLOSED" and avg_sell and exit_date and post_exit_max_map:
        post_exit_3d_max_pct = post_exit_max_map.get((code, exit_date, avg_sell))

    exit_phase = str(exit_sum.get("emotion_phase") or "")
    entry_bs = diagnose_entry_bs(
        code=code,
        entry_is_zt=entry_is_zt,
        entry_lianban=entry_lianban,
        entry_sector_rank=entry_sector_rank,
        entry_bar=bar_info,
        entry_amount_ratio=entry_amount_ratio,
    )
    exit_bs = diagnose_exit_bs(
        status=status,
        return_pct=ret_pct,
        exit_emotion_phase=exit_phase,
        post_exit_3d_max_pct=post_exit_3d_max_pct,
    )

    return {
        "trip_key": f"{code}|{entry_date}|{seq}",
        "code": code,
        "name": name or (str(bar_info.get("meta_name") or "") if bar_info else ""),
        "entry_date": entry_date,
        "exit_date": exit_date,
        "status": status,
        "buy_qty": int(buy_qty),
        "sell_qty": int(sell_qty),
        "avg_buy_price": avg_buy,
        "avg_sell_price": avg_sell,
        "buy_amount": round(buy_amount, 2),
        "sell_amount": round(sell_amount, 2),
        "total_fees": round(total_fees, 2),
        "net_pnl": net_pnl,
        "return_pct": ret_pct,
        "holding_days": h_days,
        "entry_emotion_score": entry_sum.get("emotion_score"),
        "entry_emotion_phase": entry_sum.get("emotion_phase") or "未同步",
        "entry_max_height": entry_sum.get("max_height"),
        "entry_is_zt": entry_is_zt,
        "entry_lianban": entry_lianban,
        "entry_tier_label": _tier_label(entry_is_zt, entry_lianban),
        "entry_industry": entry_industry,
        "exit_emotion_phase": exit_phase,
        "entry_amount_ratio": entry_amount_ratio,
        "entry_sector_rank": entry_sector_rank,
        "entry_bs_diagnosis": entry_bs,
        "exit_bs_diagnosis": exit_bs,
        "post_exit_3d_max_pct": post_exit_3d_max_pct,
        "strategy_tag": "",
        "mistake_tag": "",
        "review_note": "",
    }


def match_round_trips(
    executions_df: pd.DataFrame,
    summary_map: dict[str, dict[str, Any]] | None = None,
    zt_map: dict[tuple[str, str], dict[str, Any]] | None = None,
    hist_market_map: dict[str, dict[str, Any]] | None = None,
    hist_bar_map: dict[tuple[str, str], dict[str, Any]] | None = None,
    hist_ind_map: dict[tuple[str, str], dict[str, Any]] | None = None,
    post_exit_max_map: dict[tuple[str, str, float], float] | None = None,
    *, memberships: dict[str, list[int]] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate execution rows per stock into FIFO closed/open round trips with market context."""
    if executions_df.empty:
        return []

    s_map = summary_map or {}
    z_map = zt_map or {}
    ordered = executions_df.sort_values(["trade_date", "trade_time", "id"], ascending=True)
    trips: list[dict[str, Any]] = []

    for code, group in ordered.groupby("code", sort=False):
        code_str = str(code)
        seq = 0
        member_ids = []
        open_lots: deque[dict[str, Any]] = deque()
        cur_entry_date = ""
        cur_name = ""
        cur_buy_qty = 0
        cur_sell_qty = 0
        cur_buy_amt = 0.0
        cur_sell_amt = 0.0
        cur_fees = 0.0

        for _, row in group.iterrows():
            side = str(row["side"]).upper()
            qty = int(row["quantity"])
            amt = float(row["amount"])
            fees = (
                float(row.get("commission") or 0.0)
                + float(row.get("stamp_duty") or 0.0)
                + float(row.get("transfer_fee") or 0.0)
            )
            td = str(row["trade_date"])
            if row.get("name"):
                cur_name = str(row["name"])

            if memberships is not None and (side == "BUY" or cur_buy_qty > cur_sell_qty):
                member_ids.append(int(row["id"]))

            if side == "BUY":
                if not cur_entry_date:
                    cur_entry_date = td
                open_lots.append({"qty": qty, "date": td})
                cur_buy_qty += qty
                cur_buy_amt += amt
                cur_fees += fees
                continue

            if cur_buy_qty <= cur_sell_qty:
                continue

            remaining_to_sell = qty
            sell_unit_amt = amt / qty if qty > 0 else 0.0
            sell_unit_fee = fees / qty if qty > 0 else 0.0

            while remaining_to_sell > 0 and open_lots:
                lot = open_lots[0]
                matched = min(remaining_to_sell, lot["qty"])
                lot["qty"] -= matched
                remaining_to_sell -= matched
                cur_sell_qty += matched
                cur_sell_amt += matched * sell_unit_amt
                cur_fees += matched * sell_unit_fee
                if lot["qty"] == 0:
                    open_lots.popleft()

            if not open_lots and cur_buy_qty > 0:
                seq += 1
                trips.append(
                    _build_trip_record(
                        seq=seq,
                        code=code_str,
                        name=cur_name,
                        entry_date=cur_entry_date,
                        exit_date=td,
                        status="CLOSED",
                        buy_qty=cur_buy_qty,
                        sell_qty=cur_sell_qty,
                        buy_amount=cur_buy_amt,
                        sell_amount=cur_sell_amt,
                        total_fees=cur_fees,
                        summary_map=s_map,
                        zt_map=z_map,
                        hist_market_map=hist_market_map,
                        hist_bar_map=hist_bar_map,
                        hist_ind_map=hist_ind_map,
                        post_exit_max_map=post_exit_max_map,
                    )
                )
                if memberships is not None:
                    memberships[trips[-1]["trip_key"]] = member_ids
                    member_ids = []
                cur_entry_date = ""
                cur_buy_qty = 0
                cur_sell_qty = 0
                cur_buy_amt = 0.0
                cur_sell_amt = 0.0
                cur_fees = 0.0

        if open_lots and cur_buy_qty > cur_sell_qty:
            seq += 1
            trips.append(
                _build_trip_record(
                    seq=seq,
                    code=code_str,
                    name=cur_name,
                    entry_date=cur_entry_date,
                    exit_date="",
                    status="OPEN",
                    buy_qty=cur_buy_qty,
                    sell_qty=cur_sell_qty,
                    buy_amount=cur_buy_amt,
                    sell_amount=cur_sell_amt,
                    total_fees=cur_fees,
                    summary_map=s_map,
                    zt_map=z_map,
                    hist_market_map=hist_market_map,
                    hist_bar_map=hist_bar_map,
                    hist_ind_map=hist_ind_map,
                    post_exit_max_map=post_exit_max_map,
                )
            )

            if memberships is not None:
                memberships[trips[-1]["trip_key"]] = member_ids

    return trips


def summarize_round_trips(trips_df: pd.DataFrame) -> dict[str, Any]:
    """Compute portfolio-level trade KPIs from matched round trips."""
    if trips_df.empty:
        return {
            "closed_count": 0,
            "open_count": 0,
            "total_pnl": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "avg_return_pct": 0.0,
            "avg_win_pct": 0.0,
            "avg_loss_pct": 0.0,
            "max_win_pnl": 0.0,
            "max_loss_pnl": 0.0,
            "avg_holding_days": 0.0,
            "total_fees": 0.0,
        }

    closed = trips_df[trips_df["status"] == "CLOSED"]
    open_cnt = int((trips_df["status"] == "OPEN").sum())
    if closed.empty:
        return {
            "closed_count": 0,
            "open_count": open_cnt,
            "total_pnl": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "avg_return_pct": 0.0,
            "avg_win_pct": 0.0,
            "avg_loss_pct": 0.0,
            "max_win_pnl": 0.0,
            "max_loss_pnl": 0.0,
            "avg_holding_days": 0.0,
            "total_fees": round(float(trips_df["total_fees"].sum()), 2),
        }

    wins = closed[closed["net_pnl"] > 0]
    losses = closed[closed["net_pnl"] < 0]
    gross_profit = float(wins["net_pnl"].sum()) if not wins.empty else 0.0
    gross_loss = abs(float(losses["net_pnl"].sum())) if not losses.empty else 0.0
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    return {
        "closed_count": int(len(closed)),
        "open_count": open_cnt,
        "total_pnl": round(float(closed["net_pnl"].sum()), 2),
        "win_rate": round(float((closed["net_pnl"] > 0).mean() * 100.0), 1),
        "profit_factor": profit_factor,
        "avg_return_pct": round(float(closed["return_pct"].mean()), 2),
        "avg_win_pct": round(float(wins["return_pct"].mean()), 2) if not wins.empty else 0.0,
        "avg_loss_pct": round(float(losses["return_pct"].mean()), 2) if not losses.empty else 0.0,
        "max_win_pnl": round(float(closed["net_pnl"].max()), 2),
        "max_loss_pnl": round(float(closed["net_pnl"].min()), 2),
        "avg_holding_days": round(float(closed["holding_days"].mean()), 1),
        "total_fees": round(float(trips_df["total_fees"].sum()), 2),
    }


def compute_attribution_breakdown(trips_df: pd.DataFrame, group_col: str) -> pd.DataFrame:
    """Group closed round trips by emotion phase, board tier, BS diagnosis, or strategy tag."""
    if trips_df.empty or group_col not in trips_df.columns:
        return pd.DataFrame()
    closed = trips_df[trips_df["status"] == "CLOSED"].copy()
    if closed.empty:
        return pd.DataFrame()
    closed[group_col] = closed[group_col].fillna("").replace("", "未标注")
    grouped = (
        closed.groupby(group_col, as_index=False)
        .agg(
            交易笔数=("net_pnl", "count"),
            胜率=("net_pnl", lambda s: round(float((s > 0).mean() * 100.0), 1)),
            总盈亏=("net_pnl", lambda s: round(float(s.sum()), 2)),
            平均收益率=("return_pct", lambda s: round(float(s.mean()), 2)),
            平均持有天数=("holding_days", lambda s: round(float(s.mean()), 1)),
        )
        .sort_values("总盈亏", ascending=False)
    )
    return grouped


def refresh_trade_round_trips(
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> int:
    """Recompute FIFO round trips and attach market emotion, sector heat, and BS diagnosis."""
    exec_df = load_trade_executions(db_path=db_path)
    if exec_df.empty:
        replace_round_trips([], db_path=db_path)
        return 0

    dates = sorted(set(exec_df["trade_date"].dropna().astype(str).tolist()))
    summary_map, zt_map = load_market_context_for_dates(dates, db_path=db_path)
    trips = _enrich_trips(exec_df, summary_map, zt_map, history_db_path)
    replace_round_trips(trips, db_path=db_path)
    return len(trips)


def _enrich_trips(exec_df, summary_map, zt_map, history_db_path, memberships=None):
    dates = sorted(set(exec_df["trade_date"].dropna().astype(str)))
    codes = sorted(set(exec_df["code"].dropna().astype(str)))
    hist_mkt_map, hist_bar_map, hist_ind_map = load_hist_context_for_trades(
        codes, dates, db_path=history_db_path
    )

    # First pass to identify closed (code, exit_date, avg_sell_price) tuples for 3-day post-exit check
    prelim = match_round_trips(
        exec_df,
        summary_map=summary_map,
        zt_map=zt_map,
        hist_market_map=hist_mkt_map,
        hist_bar_map=hist_bar_map,
        hist_ind_map=hist_ind_map,
    )
    post_exit_max_map: dict[tuple[str, str, float], float] = {}
    closed = [(t["code"], t["exit_date"], float(t["avg_sell_price"])) for t in prelim
              if t["status"] == "CLOSED" and t["exit_date"] and t["avg_sell_price"]]
    if closed and Path(history_db_path).is_file():
        exits = pd.DataFrame(sorted({(c, d) for c, d, _ in closed}), columns=["code", "exit_date"])
        with get_history_connection(history_db_path, read_only=True) as conn:
            conn.register("trade_exits", exits)
            rows = conn.execute("""
                SELECT e.code, e.exit_date, MAX(b.high)
                FROM trade_exits e CROSS JOIN LATERAL (
                    SELECT high FROM daily_bars
                    WHERE code=e.code AND trade_date>e.exit_date ORDER BY trade_date LIMIT 3
                ) b GROUP BY e.code, e.exit_date
            """).fetchall()
        highs = {(c, d): float(h) for c, d, h in rows if pd.notna(h)}
        for code, day, price in closed:
            if (code, day) in highs:
                post_exit_max_map[code, day, price] = round((highs[code, day] - price) / price * 100, 2)

    trips = match_round_trips(
        exec_df,
        summary_map=summary_map,
        zt_map=zt_map,
        hist_market_map=hist_mkt_map,
        hist_bar_map=hist_bar_map,
        hist_ind_map=hist_ind_map,
        post_exit_max_map=post_exit_max_map, memberships=memberships,
    )
    return trips
