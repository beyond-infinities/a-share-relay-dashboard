"""Theme wave state machine, Top-3 leader pruning, and pruned 5-minute VWAP initiative scoring."""

from __future__ import annotations

import argparse
import json
import socket
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from src.history_store import (
    DEFAULT_HISTORY_DB_PATH,
    get_history_connection,
    init_history_db,
    load_bars_5m,
    upsert_bars_5m,
)
from src.history_sync import to_bs_code


@dataclass
class Sync5mReport:
    target_pairs: int = 0
    unique_stocks: int = 0
    bars_written: int = 0
    rescored_rows: int = 0
    errors: list[str] = field(default_factory=list)


def compute_5m_vwap_metrics(
    bars_5m_df: pd.DataFrame,
    peer_preclose_map: dict[str, float],
    peer_limit_up_map: dict[str, float],
) -> dict[str, dict[str, Any]]:
    """Compute intraday VWAP, divergence-to-ZT, least-drop, and first-mover rank for peer stocks on one day.

    Expects `bars_5m_df` containing rows for 1+ core candidate stocks on a single `trade_date`.
    Returns {code: {intraday_5m_score, close_above_vwap, above_vwap_ratio, intraday_div_to_zt, first_mover_rank, tags}}.
    """
    if bars_5m_df.empty:
        return {}

    per_stock: dict[str, dict[str, Any]] = {}
    mover_times: list[tuple[str, str]] = []  # (first_move_time, code)
    close_pcts: dict[str, float] = {}

    for code, grp in bars_5m_df.groupby("code"):
        code_str = str(code).zfill(6)
        g = grp.sort_values("bar_time").copy()
        for col in ("open", "high", "low", "close", "volume", "amount"):
            g[col] = pd.to_numeric(g[col], errors="coerce").fillna(0.0)
        if g.empty:
            continue

        cum_amt = g["amount"].cumsum()
        cum_vol = g["volume"].cumsum()
        vwap = np.where(cum_vol > 0, cum_amt / cum_vol, g["close"])
        g["vwap"] = vwap

        pre = float(peer_preclose_map.get(code_str) or g["open"].iloc[0] or 0.0)
        lim_up = float(peer_limit_up_map.get(code_str) or 0.0)
        g["pct"] = ((g["close"] - pre) / pre * 100.0) if pre > 0 else 0.0

        last_close = float(g["close"].iloc[-1])
        last_vwap = float(g["vwap"].iloc[-1])
        close_above_vwap = 1 if (last_vwap > 0 and last_close >= last_vwap - 1e-4) else 0
        above_ratio = round(float((g["close"] >= g["vwap"] - 1e-4).mean()), 3)
        close_pct = ((last_close - pre) / pre * 100.0) if pre > 0 else 0.0
        close_pcts[code_str] = close_pct

        is_zt_close = lim_up > 0 and last_close >= lim_up - 0.005
        # Intraday divergence before sealing ZT: dipped below VWAP or below preclose after 09:40, or broke ZT mid-day
        after_open = g.iloc[1:] if len(g) > 1 else g
        had_dip = bool(((after_open["low"] < after_open["vwap"] * 0.995) | (after_open["low"] < pre * 0.995)).any()) if pre > 0 else False
        intraday_div_to_zt = 1 if (is_zt_close and had_dip) else 0

        # First-mover trigger timestamp: earliest bar reaching ZT, OR earliest bar breaking > VWAP with pct >= +3% and holding close_above_vwap
        zt_bars = g[g["close"] >= lim_up - 0.005] if lim_up > 0 else pd.DataFrame()
        if not zt_bars.empty and is_zt_close:
            first_move_time = str(zt_bars["bar_time"].iloc[0])
            mover_times.append((first_move_time, code_str))
        elif close_above_vwap == 1:
            strong_bars = g[(g["close"] >= g["vwap"]) & (g["pct"] >= 3.0)]
            if not strong_bars.empty:
                first_move_time = str(strong_bars["bar_time"].iloc[0])
                mover_times.append((first_move_time, code_str))

        per_stock[code_str] = {
            "close_above_vwap": close_above_vwap,
            "above_vwap_ratio": above_ratio,
            "intraday_div_to_zt": intraday_div_to_zt,
            "first_mover_rank": None,
            "close_pct": round(close_pct, 2),
            "is_zt_close": is_zt_close,
            "tags": [],
        }

    # Rank first movers chronologically
    mover_times.sort(key=lambda x: x[0])
    for rank_idx, (_, c) in enumerate(mover_times, start=1):
        per_stock[c]["first_mover_rank"] = rank_idx

    # Determine peer leader on down/divergence day (least drop while holding VWAP)
    any_zt = any(v["is_zt_close"] for v in per_stock.values())
    best_non_zt_code = None
    if not any_zt and per_stock:
        above_peers = [(v["close_pct"], c) for c, v in per_stock.items() if v["close_above_vwap"] == 1]
        if above_peers:
            above_peers.sort(reverse=True)
            best_non_zt_code = above_peers[0][1]

    # Compute final 0-40 intraday initiative score + readable tags
    for c, info in per_stock.items():
        score = 0.0
        tags: list[str] = []
        if info["close_above_vwap"] == 1:
            score += 10.0
            tags.append("收盘站稳均价线")
        if info["above_vwap_ratio"] >= 0.70:
            score += 8.0
            tags.append(f"均价线上{int(info['above_vwap_ratio']*100)}%")
        if info["intraday_div_to_zt"] == 1:
            score += 12.0
            tags.append("日内分歧转一致上板")
        if info["first_mover_rank"] == 1:
            score += 10.0
            tags.append("最先拉起带动#1")
        elif info["first_mover_rank"] == 2:
            score += 5.0
            tags.append("率先拉起#2")
        if best_non_zt_code == c:
            score += 8.0
            tags.append("分歧最抗跌且稳均价线")

        info["intraday_5m_score"] = round(min(40.0, score), 1)
        info["tags"] = tags

    return per_stock


def build_theme_waves_and_dragons(
    *,
    lookback_days: int = 400,
    min_launch_zt: int = 2,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[int, int]:
    """Run Theme Wave State Machine over concept_daily and score pruned Top-3 dragon candidates.

    Uses `concept_daily` + `stock_concepts` when concepts are synced.
    Returns (wave_count, dragon_candidate_row_count).
    """
    init_history_db(db_path)
    with get_history_connection(db_path, read_only=True) as conn:
        dates_rows = conn.execute(
            "SELECT trade_date FROM hist_market_daily ORDER BY trade_date DESC LIMIT ?",
            [int(lookback_days)],
        ).fetchall()
        if not dates_rows:
            return 0, 0
        valid_dates = sorted(str(r[0]) for r in dates_rows)
        min_date = valid_dates[0]

        cd_df = conn.execute(
            "SELECT * FROM concept_daily WHERE trade_date >= ? ORDER BY concept_code ASC, trade_date ASC",
            [min_date],
        ).df()
        if cd_df.empty:
            return 0, 0

        mkt_df = conn.execute(
            """
            SELECT trade_date, emotion_score, emotion_phase, zb_rate,
                   LAG(emotion_score) OVER (ORDER BY trade_date) AS prev_emotion_score
            FROM hist_market_daily
            WHERE trade_date >= ?
            ORDER BY trade_date ASC
            """,
            [min_date],
        ).df()
        sc_df = conn.execute("SELECT concept_code, code FROM stock_concepts").df()

        # Load relevant daily bars in window
        bars_df = conn.execute(
            """
            SELECT b.trade_date, b.code, COALESCE(m.name, '') AS name, COALESCE(m.limit_pct, 10.0) AS limit_pct,
                   b.open, b.high, b.low, b.close, b.preclose, b.pct_chg, b.turnover, b.amount,
                   b.is_st, b.is_zt, b.is_dt, b.touched_zt, b.lianban_count
            FROM daily_bars b
            LEFT JOIN stock_meta m ON b.code = m.code
            WHERE b.trade_date >= ? AND b.tradestatus = 1 AND b.is_st = 0
            """,
            [min_date],
        ).df()

        # Preload cached 5-minute bars once (avoids opening DuckDB per wave-day inside loop)
        all_5m_df = conn.execute(
            "SELECT trade_date, bar_time, code, open, high, low, close, volume, amount FROM bars_5m WHERE trade_date >= ?",
            [min_date],
        ).df()

    mkt_map = {str(r["trade_date"]): r.to_dict() for _, r in mkt_df.iterrows()}
    concept_members: dict[str, set[str]] = (
        sc_df.groupby("concept_code")["code"].apply(lambda s: set(s.astype(str))).to_dict()
        if not sc_df.empty
        else {}
    )

    # Index bars by trade_date and preloaded 5m bars by trade_date for fast in-memory slicing
    bars_by_date: dict[str, pd.DataFrame] = {
        str(td): grp for td, grp in bars_df.groupby("trade_date", sort=False)
    }
    bars_5m_by_date: dict[str, pd.DataFrame] = (
        {str(td): grp for td, grp in all_5m_df.groupby("trade_date", sort=False)}
        if not all_5m_df.empty
        else {}
    )

    # --- Stage 1: Theme Wave State Machine ---
    waves: list[dict[str, Any]] = []
    wave_days_map: dict[str, list[dict[str, Any]]] = {}

    for c_code, grp in cd_df.groupby("concept_code", sort=False):
        g = grp.sort_values("trade_date").reset_index(drop=True)
        c_name = str(g["concept_name"].iloc[0])
        mem_cnt = int(g["member_count"].iloc[0])
        req_zt = max(min_launch_zt, 3 if mem_cnt > 80 else 2)

        active: dict[str, Any] | None = None
        active_days: list[dict[str, Any]] = []
        quiet_streak = 0

        for i in range(len(g)):
            row = g.iloc[i]
            td = str(row["trade_date"])
            zt_c = int(row["zt_count"])
            avg_pct = float(row["avg_pct"] or 0.0)
            up_ratio = float(row["up_ratio"] or 0.0)
            has_res = int(row["has_resonance"] or 0)
            zb_rate = float(row["zb_rate"] or 0.0)
            max_h = int(row["max_height"] or 0)

            if active is None:
                # Check prior 3 days quietness
                prev_slice = g.iloc[max(0, i - 3) : i]
                prev_avg_zt = float(prev_slice["zt_count"].mean()) if not prev_slice.empty else 0.0
                linkage_ok = (avg_pct >= 2.0) or (up_ratio >= 0.65) or (zt_c >= req_zt + 1)
                if prev_avg_zt <= 1.5 and zt_c >= req_zt and linkage_ok:
                    launch_score = round(
                        min(zt_c, 10) * 6.0
                        + max(0.0, min(25.0, avg_pct * 5.0))
                        + (20.0 if has_res == 1 else 0.0),
                        1,
                    )
                    wid = f"{c_code}_{td}"
                    active = {
                        "wave_id": wid,
                        "concept_code": str(c_code),
                        "concept_name": c_name,
                        "launch_date": td,
                        "end_date": td,
                        "status": "LAUNCH",
                        "duration_days": 1,
                        "sustained_3d": 0,
                        "launch_score": launch_score,
                        "has_launch_resonance": has_res,
                        "peak_zt_count": zt_c,
                        "peak_max_height": max_h,
                        "divergence_dates": [],
                    }
                    active_days = [
                        {
                            "trade_date": td,
                            "wave_day_num": 1,
                            "zt_count": zt_c,
                            "avg_pct": avg_pct,
                            "zb_rate": zb_rate,
                            "is_divergence": 0,
                        }
                    ]
                    quiet_streak = 0
                continue

            # Inside an active wave
            prev_day = active_days[-1]
            day_num = len(active_days) + 1
            mkt = mkt_map.get(td, {})
            mkt_emo = float(mkt.get("emotion_score") or 50.0)
            mkt_prev = float(mkt.get("prev_emotion_score") or mkt_emo)
            mkt_zb = float(mkt.get("zb_rate") or 0.0)

            theme_div = (
                (prev_day["zt_count"] >= 2 and zt_c <= prev_day["zt_count"] * 0.6)
                or (zb_rate >= 35.0)
                or (prev_day["avg_pct"] > 0.5 and avg_pct <= 0.0)
            )
            mkt_div = ((mkt_prev - mkt_emo) >= 8.0) or (mkt_zb >= 38.0)
            is_div = 1 if (day_num >= 2 and (theme_div or mkt_div)) else 0

            active["end_date"] = td
            active["duration_days"] = day_num
            active["peak_zt_count"] = max(active["peak_zt_count"], zt_c)
            active["peak_max_height"] = max(active["peak_max_height"], max_h)
            if is_div:
                active["divergence_dates"].append(td)

            active_days.append(
                {
                    "trade_date": td,
                    "wave_day_num": day_num,
                    "zt_count": zt_c,
                    "avg_pct": avg_pct,
                    "zb_rate": zb_rate,
                    "is_divergence": is_div,
                }
            )

            # 3-day sustainability confirmation: >= 3 days, >= 2 days with ZT, peak height >= 2
            zt_active_days = sum(1 for d in active_days if d["zt_count"] >= 1)
            if day_num >= 3 and zt_active_days >= 2 and active["peak_max_height"] >= 2:
                active["sustained_3d"] = 1
                active["status"] = "DIVERGENCE" if is_div else "SUSTAINED"

            # Quiet streak check to terminate faded wave
            if zt_c == 0 or (zt_c <= 1 and avg_pct < 0):
                quiet_streak += 1
            else:
                quiet_streak = 0

            if quiet_streak >= 3 or day_num >= 25:
                active["status"] = "ENDED"
                waves.append(active)
                wave_days_map[active["wave_id"]] = active_days
                active = None
                active_days = []
                quiet_streak = 0

        # Keep still-active wave at the latest date
        if active is not None:
            waves.append(active)
            wave_days_map[active["wave_id"]] = active_days

    if not waves:
        return 0, 0

    # --- Stage 2: Prune to Core Candidates (Top-3 Gain + Highest Board) & Score ---
    candidate_rows: list[dict[str, Any]] = []
    for w in waves:
        # Keep waves that either passed 3-day sustainability OR are currently still active (day >= 2)
        if w["sustained_3d"] == 0 and w["status"] == "ENDED":
            continue
        wid = w["wave_id"]
        members = concept_members.get(w["concept_code"], set())
        if not members:
            continue

        launch_td = w["launch_date"]
        launch_bars = bars_by_date.get(launch_td, pd.DataFrame())
        if launch_bars.empty:
            continue
        launch_sub = launch_bars[launch_bars["code"].isin(members)]
        base_price_map = dict(zip(launch_sub["code"].astype(str), pd.to_numeric(launch_sub["preclose"], errors="coerce")))

        for d_info in wave_days_map[wid]:
            if d_info["wave_day_num"] < 2:
                continue
            td = d_info["trade_date"]
            day_bars = bars_by_date.get(td, pd.DataFrame())
            if day_bars.empty:
                continue
            sub = day_bars[day_bars["code"].isin(members)].copy()
            if sub.empty:
                continue

            sub["base_px"] = sub["code"].astype(str).map(base_price_map)
            sub = sub[sub["base_px"].notna() & (sub["base_px"] > 0)].copy()
            if sub.empty:
                continue
            sub["cum_ret"] = ((sub["close"] / sub["base_px"] - 1.0) * 100.0).round(2)
            sub = sub.sort_values(["cum_ret", "lianban_count", "amount"], ascending=[False, False, False]).reset_index(drop=True)
            sub["gain_rank"] = np.arange(1, len(sub) + 1)

            day_max_h = int(sub["lianban_count"].max())
            # PRUNING: Keep Top-3 cumulative gainers + highest consecutive board leaders (max 5 stocks)
            pruned = sub[(sub["gain_rank"] <= 3) | ((day_max_h >= 2) & (sub["lianban_count"] == day_max_h))].head(5)

            # Check if 5-minute bars are already cached for this (wave, day)
            pruned_codes = set(pruned["code"].astype(str).tolist())
            day_5m = bars_5m_by_date.get(td)
            bars_5m_df = (
                day_5m[day_5m["code"].astype(str).isin(pruned_codes)]
                if (d_info["is_divergence"] and day_5m is not None)
                else pd.DataFrame()
            )
            vwap_results: dict[str, dict[str, Any]] = {}
            if not bars_5m_df.empty:
                pre_map = dict(zip(pruned["code"].astype(str), pruned["preclose"].astype(float)))
                lim_map = {
                    str(r["code"]): round(float(r["preclose"]) * (1.0 + float(r["limit_pct"]) / 100.0), 2)
                    for _, r in pruned.iterrows()
                }
                vwap_results = compute_5m_vwap_metrics(bars_5m_df, pre_map, lim_map)

            for _, r in pruned.iterrows():
                code_s = str(r["code"])
                g_rank = int(r["gain_rank"])
                lb = int(r["lianban_count"])
                is_zt = int(r["is_zt"])
                pct = float(r["pct_chg"] or 0.0)
                pre = float(r["preclose"] or 0.0)
                low_px = float(r["low"] or 0.0)
                is_div = int(d_info["is_divergence"])

                # Daily-bar initiative score (0-60)
                daily_score = 0.0
                tags: list[str] = [f"波段涨幅#{g_rank}({r['cum_ret']:+.1f}%)"]
                if g_rank == 1:
                    daily_score += 20.0
                elif g_rank == 2:
                    daily_score += 14.0
                elif g_rank == 3:
                    daily_score += 9.0
                else:
                    daily_score += 5.0

                if lb >= 2 and lb == day_max_h:
                    daily_score += 12.0
                    tags.append(f"板块最高{lb}板")
                elif lb >= 2:
                    daily_score += 6.0
                    tags.append(f"{lb}连板")

                if w["has_launch_resonance"] == 1:
                    daily_score += 5.0
                    tags.append("20+10共振题材")

                if is_div == 1:
                    if is_zt == 1:
                        daily_score += 18.0
                        tags.append("分歧日逆势涨停")
                    elif (pct - d_info["avg_pct"]) >= 5.0 and pct >= 0:
                        daily_score += 10.0
                        tags.append("分歧日强于板块")
                    if pre > 0 and low_px <= pre * 0.98 and pct >= 4.0:
                        daily_score += 8.0
                        tags.append("深水反核拉升")

                daily_score = round(min(60.0, daily_score), 1)

                v_info = vwap_results.get(code_s)
                if v_info:
                    m5_score = float(v_info["intraday_5m_score"])
                    tags.extend(v_info["tags"])
                    total_score = round(min(100.0, daily_score + m5_score), 1)
                else:
                    m5_score = None
                    # Scale daily score (0-60) cleanly when 5m bars not yet fetched
                    total_score = round(daily_score, 1)

                candidate_rows.append(
                    {
                        "wave_id": wid,
                        "trade_date": td,
                        "code": code_s,
                        "concept_code": w["concept_code"],
                        "concept_name": w["concept_name"],
                        "name": str(r["name"] or ""),
                        "wave_day_num": int(d_info["wave_day_num"]),
                        "cum_ret_since_launch": float(r["cum_ret"]),
                        "gain_rank_in_theme": g_rank,
                        "lianban_count": lb,
                        "is_divergence_day": is_div,
                        "daily_initiative_score": daily_score,
                        "intraday_5m_score": m5_score,
                        "total_dragon_score": total_score,
                        "evidence_tags": " | ".join(tags),
                        "close_above_vwap": v_info["close_above_vwap"] if v_info else None,
                        "above_vwap_ratio": v_info["above_vwap_ratio"] if v_info else None,
                        "intraday_div_to_zt": v_info["intraday_div_to_zt"] if v_info else None,
                        "first_mover_rank": v_info["first_mover_rank"] if v_info else None,
                    }
                )

    wave_df = pd.DataFrame(
        [
            {
                "wave_id": w["wave_id"],
                "concept_code": w["concept_code"],
                "concept_name": w["concept_name"],
                "launch_date": w["launch_date"],
                "end_date": w["end_date"],
                "status": w["status"],
                "duration_days": int(w["duration_days"]),
                "sustained_3d": int(w["sustained_3d"]),
                "launch_score": float(w["launch_score"]),
                "has_launch_resonance": int(w["has_launch_resonance"]),
                "peak_zt_count": int(w["peak_zt_count"]),
                "peak_max_height": int(w["peak_max_height"]),
                "divergence_dates_json": json.dumps(w["divergence_dates"], ensure_ascii=False),
            }
            for w in waves
        ]
    )
    cand_df = pd.DataFrame(candidate_rows)

    with get_history_connection(db_path) as conn:
        conn.execute("DELETE FROM theme_waves")
        conn.register("tmp_w", wave_df)
        conn.execute("INSERT INTO theme_waves SELECT * FROM tmp_w")
        conn.unregister("tmp_w")

        conn.execute("DELETE FROM dragon_candidates")
        if not cand_df.empty:
            conn.register("tmp_dc", cand_df)
            conn.execute("INSERT INTO dragon_candidates SELECT * FROM tmp_dc")
            conn.unregister("tmp_dc")

    return len(wave_df), len(cand_df)


def sync_pruned_5m_bars(
    *,
    lookback_days: int = 180,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> Sync5mReport:
    """Fetch Baostock 5-minute bars ONLY for pruned (code, divergence_date) pairs in sustained waves."""
    import baostock as bs

    init_history_db(db_path)
    report = Sync5mReport()

    with get_history_connection(db_path, read_only=True) as conn:
        max_td = conn.execute("SELECT MAX(trade_date) FROM hist_market_daily").fetchone()[0]
        if not max_td:
            return report
        cutoff = (datetime.strptime(str(max_td), "%Y%m%d") - timedelta(days=int(lookback_days * 1.5))).strftime("%Y%m%d")

        # Pruned target pairs: core candidates on divergence days inside 3-day sustained waves, not yet in bars_5m
        pairs_df = conn.execute(
            """
            SELECT DISTINCT dc.code, dc.trade_date
            FROM dragon_candidates dc
            INNER JOIN theme_waves w ON dc.wave_id = w.wave_id
            LEFT JOIN (SELECT DISTINCT code, trade_date FROM bars_5m) b5
              ON dc.code = b5.code AND dc.trade_date = b5.trade_date
            WHERE dc.is_divergence_day = 1
              AND (w.sustained_3d = 1 OR w.status != 'ENDED')
              AND dc.trade_date >= ?
              AND b5.code IS NULL
            ORDER BY dc.code ASC, dc.trade_date ASC
            """,
            [cutoff],
        ).df()

    if pairs_df.empty:
        # Still re-score in case waves were rebuilt on existing cached 5m bars
        _, report.rescored_rows = build_theme_waves_and_dragons(db_path=db_path)
        return report

    report.target_pairs = len(pairs_df)
    grouped = pairs_df.groupby("code")["trade_date"].apply(list).to_dict()
    report.unique_stocks = len(grouped)

    old_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(20.0)
    lg = bs.login()
    if lg.error_code != "0":
        socket.setdefaulttimeout(old_timeout)
        raise RuntimeError(f"Baostock 登录失败: {lg.error_code} {lg.error_msg}")

    try:
        fields = "date,time,code,open,high,low,close,volume,amount"
        batch_frames: list[pd.DataFrame] = []
        for idx, (code, date_list) in enumerate(grouped.items(), start=1):
            code_str = str(code).zfill(6)
            bs_code = to_bs_code(code_str)
            target_set = set(date_list)
            d_min = f"{min(date_list)[:4]}-{min(date_list)[4:6]}-{min(date_list)[6:]}"
            d_max = f"{max(date_list)[:4]}-{max(date_list)[4:6]}-{max(date_list)[6:]}"

            if progress_cb:
                progress_cb(idx, report.unique_stocks, f"拉取剪枝5分钟线 {code_str} ({len(date_list)}个分歧日)")

            rows = []
            fetch_ok = False
            for attempt in range(2):
                try:
                    rs = bs.query_history_k_data_plus(
                        bs_code,
                        fields,
                        start_date=d_min,
                        end_date=d_max,
                        frequency="5",
                        adjustflag="3",
                    )
                    if rs.error_code != "0":
                        raise RuntimeError(f"{rs.error_code} {rs.error_msg}")
                    rows = []
                    while rs.error_code == "0" and rs.next():
                        rows.append(rs.get_row_data())
                    fetch_ok = True
                    break
                except Exception as exc:
                    if attempt == 0:
                        try:
                            bs.logout()
                        except Exception:
                            pass
                        bs.login()
                    else:
                        report.errors.append(f"{bs_code}: {exc}")
            if not fetch_ok or not rows:
                continue

            raw = pd.DataFrame(rows, columns=rs.fields)
            raw["trade_date"] = raw["date"].astype(str).str.replace("-", "", regex=False)
            raw = raw[raw["trade_date"].isin(target_set)].copy()
            if raw.empty:
                continue

            # Baostock 5m `time` format is YYYYMMDDHHMMSSsss -> extract HH:MM
            t_str = raw["time"].astype(str).str.slice(8, 12)
            norm = pd.DataFrame(
                {
                    "trade_date": raw["trade_date"],
                    "bar_time": t_str.str.slice(0, 2) + ":" + t_str.str.slice(2, 4),
                    "code": code_str,
                    "open": pd.to_numeric(raw["open"], errors="coerce"),
                    "high": pd.to_numeric(raw["high"], errors="coerce"),
                    "low": pd.to_numeric(raw["low"], errors="coerce"),
                    "close": pd.to_numeric(raw["close"], errors="coerce"),
                    "volume": pd.to_numeric(raw["volume"], errors="coerce"),
                    "amount": pd.to_numeric(raw["amount"], errors="coerce"),
                }
            )
            batch_frames.append(norm)
            if len(batch_frames) >= 20:
                report.bars_written += upsert_bars_5m(pd.concat(batch_frames, ignore_index=True), db_path=db_path)
                batch_frames.clear()

        if batch_frames:
            report.bars_written += upsert_bars_5m(pd.concat(batch_frames, ignore_index=True), db_path=db_path)
    finally:
        try:
            bs.logout()
        except Exception:
            pass
        socket.setdefaulttimeout(old_timeout)

    _, report.rescored_rows = build_theme_waves_and_dragons(db_path=db_path)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="剪枝同步核心题材分歧日 5 分钟 K 线并计算 VWAP 龙头主动性")
    parser.add_argument("--days", type=int, default=180, help="回溯最近多少个交易日的分歧日（默认 180 天）")
    parser.add_argument("--rebuild-only", action="store_true", help="不拉新 5m K 线，仅重算题材波段与龙头评分")
    args = parser.parse_args()

    if args.rebuild_only:
        w, c = build_theme_waves_and_dragons()
        print(f"已重建波段 {w} 个 | 龙头候选记录 {c:,} 条。")
        return

    def _cb(idx: int, total: int, msg: str) -> None:
        print(f"[{idx}/{total}] {msg}", flush=True)

    rep = sync_pruned_5m_bars(lookback_days=args.days, progress_cb=_cb)
    print(
        f"剪枝5分钟线同步完成: 命中分歧日组合 {rep.target_pairs} 个（涉及 {rep.unique_stocks} 只核心股） | "
        f"写入 5m K线 {rep.bars_written:,} 条 | 重算龙头评分 {rep.rescored_rows:,} 条 | 错误 {len(rep.errors)}"
    )
    if rep.errors:
        print("前 5 条错误:", rep.errors[:5])


if __name__ == "__main__":
    main()
