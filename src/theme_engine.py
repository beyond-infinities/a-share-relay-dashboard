"""Theme wave state machine, Top-3 leader pruning, and pruned 5-minute VWAP initiative scoring."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from src.common.baostock_client import baostock_session, reconnect_baostock
from src.common.stock_codes import to_bs_code
from src.storage import availability
from src.storage.derived_state import MARKET_WITH_PREVIOUS, WaveRefresh, derived_transaction, wave_window
from src.theme_wave_state import replay_waves, replacement_plan
from src.history_store import (
    DEFAULT_HISTORY_DB_PATH,
    get_history_connection,
    init_history_db,
    load_bars_5m,
    upsert_bars_5m,
)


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
    facts = {}
    for code, grp in bars_5m_df.groupby("code"):
        key = str(code).zfill(6)
        facts[key] = _stock_intraday(grp, peer_preclose_map.get(key), peer_limit_up_map.get(key))
    return _score_peers(facts)


def _stock_intraday(grp, preclose, limit_up):
    """Compute each stock's time series once; ranks depend on its peers."""
    g = grp.sort_values("bar_time")
    close, low, amount, volume = (
        pd.to_numeric(g[col], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        for col in ("close", "low", "amount", "volume")
    )
    cum_vol = volume.cumsum()
    vwap = np.divide(amount.cumsum(), cum_vol, out=close.copy(), where=cum_vol > 0)
    pre = float(preclose or pd.to_numeric(g["open"], errors="coerce").fillna(0.0).iloc[0])
    limit = float(limit_up or 0.0)
    pct = (close - pre) / pre * 100.0 if pre > 0 else np.zeros_like(close)
    above = int(vwap[-1] > 0 and close[-1] >= vwap[-1] - 1e-4)
    sealed = bool(limit > 0 and close[-1] >= limit - 0.005)
    offset = 1 if len(g) > 1 else 0
    dip = pre > 0 and ((low[offset:] < vwap[offset:] * 0.995) | (low[offset:] < pre * 0.995)).any()
    first = None
    if sealed or above:
        moves = np.flatnonzero(close >= limit - 0.005 if sealed else (close >= vwap) & (pct >= 3.0))
        if moves.size:
            first = str(g["bar_time"].iloc[moves[0]])
    return {
        "close_above_vwap": above,
        "above_vwap_ratio": round(float((close >= vwap - 1e-4).mean()), 3),
        "intraday_div_to_zt": int(sealed and dip),
        "first_move": first,
        "close_pct": round(float(pct[-1]), 2),
        "is_zt_close": sealed,
    }


def _score_peers(facts):
    per_stock = {}
    mover_times = []
    # Same tie break as groupby(code) above. Never mutate the shared facts.
    for code in sorted(facts):
        info = dict(facts[code], first_mover_rank=None)
        first = info.pop("first_move")
        if first is not None:
            mover_times.append((first, code))
        per_stock[code] = info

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
    incremental_days: int | None = None,
    min_launch_zt: int = 2,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[int, int]:
    """Run Theme Wave State Machine over concept_daily and score pruned Top-3 dragon candidates.

    Replay the same state horizon in both modes. Incremental runs only load
    stock-level evidence for the affected waves, including their launch days.
    Returns total (wave_count, dragon_candidate_row_count) stored in DuckDB.
    """
    init_history_db(db_path)
    with get_history_connection(db_path) as conn:
        existing_w_cnt, previous_end = conn.execute("SELECT count(*), max(end_date) FROM theme_waves").fetchone()
        incremental = incremental_days is not None and int(incremental_days) > 0
        fetch_limit = max(int(lookback_days), int(incremental_days or 0))

        dates_rows = conn.execute(
            "SELECT trade_date FROM hist_market_daily ORDER BY trade_date DESC LIMIT ?",
            [fetch_limit],
        ).fetchall()
        if not dates_rows:
            if existing_w_cnt or conn.execute("SELECT 1 FROM dragon_candidates LIMIT 1").fetchone():
                raise ValueError("缺少历史情绪日历，保留已有波段和评分。")
            return 0, 0
        valid_dates = sorted(str(r[0]) for r in dates_rows)
        requested_cutoff = (
            valid_dates[-min(int(incremental_days), len(valid_dates))]
            if incremental and existing_w_cnt
            else None
        )
        plan = WaveRefresh.plan(conn, valid_dates, requested_cutoff, previous_end, resume=incremental)
        min_date, merge_cutoff = plan.start, plan.cutoff
        # The output window can slide. Its left edge must not become a new
        # launch or erase the preceding quiet days of a surviving wave.
        origin = conn.execute("SELECT min(trade_date) FROM hist_market_daily").fetchone()[0]
        receipt = wave_window(origin, requested_cutoff or min_date, min_launch_zt)
        inputs = receipt.inputs(conn)
        if merge_cutoff and not plan.interrupted and receipt.matches(conn, inputs):
            return existing_w_cnt, conn.execute("SELECT count(*) FROM dragon_candidates").fetchone()[0]
        run_id = plan.begin(conn)

        cd_df = conn.execute(
            """
            SELECT trade_date, concept_code, concept_name, member_count,
                   zt_count, avg_pct, up_ratio, has_resonance, zb_rate, max_height
            FROM concept_daily
            WHERE trade_date BETWEEN ? AND ?
            ORDER BY concept_code ASC, trade_date ASC
            """,
            [origin, valid_dates[-1]],
        ).df()
        # An empty active concept set is also a result. Apply the same
        # transaction below so older waves cannot survive a valid clear.
        mkt_df = conn.execute(
            f"""SELECT trade_date, emotion_score, emotion_phase, zb_rate, prev_emotion_score
                FROM ({MARKET_WITH_PREVIOUS}) WHERE trade_date >= ? ORDER BY trade_date""",
            [valid_dates[-1], valid_dates[-1], origin],
        ).df()
        waves, wave_days_map = replay_waves(cd_df, mkt_df, min_launch_zt)
        waves = [w for w in waves if w["end_date"] >= min_date]
        if merge_cutoff is not None:
            existing = conn.execute("""
                SELECT wave_id, concept_code, launch_date, end_date, status FROM theme_waves
                WHERE end_date >= ? ORDER BY concept_code, launch_date
            """, [min_date]).fetchall()
            obsolete, waves = replacement_plan(existing, waves, merge_cutoff)

        score_from = min((w["launch_date"] for w in waves), default="99999999")
        availability.install_views(conn)

        # Joining by wave session avoids loading a whole market month for an
        # isolated repair in just one theme. Keep non-noise membership semantics.
        sessions = pd.DataFrame([
            (w["concept_code"], d["trade_date"], w["launch_date"]) for w in waves
            for d in wave_days_map[w["wave_id"]]
        ], columns=["concept_code", "trade_date", "launch_date"], dtype="string")
        conn.register("wave_sessions", sessions)
        # Keep the member lists once per version, not once per session.
        conn.execute("""
            CREATE TEMP TABLE member_versions AS
            SELECT concept_code, valid_from, valid_to, list(code ORDER BY code) AS codes
            FROM dated_members SEMI JOIN wave_sessions USING (concept_code)
            GROUP BY concept_code, valid_from, valid_to
        """)
        conn.execute("""
            CREATE TEMP TABLE session_versions AS
            SELECT s.*, m.valid_from FROM wave_sessions s JOIN member_versions m USING (concept_code)
            WHERE s.trade_date >= m.valid_from AND s.trade_date < m.valid_to
        """)
        versions = {(cc, start): codes for cc, start, codes in conn.execute(
            "SELECT concept_code, valid_from, codes FROM member_versions"
        ).fetchall()}
        concept_members = {(cc, day): versions[cc, start] for cc, day, start in conn.execute(
            "SELECT concept_code, trade_date, valid_from FROM session_versions"
        ).fetchall()}
        bars_df = conn.execute(
            """
            SELECT b.trade_date, b.code, COALESCE(m.name, '') AS name, COALESCE(m.limit_pct, 10.0) AS limit_pct,
                   b.low, b.close, b.preclose, b.pct_chg, b.amount, b.is_zt, b.lianban_count
            FROM daily_bars b
            SEMI JOIN (
                SELECT unnest([s.trade_date, s.launch_date]) AS trade_date, m.code
                FROM session_versions s JOIN dated_members m USING (concept_code, valid_from)
            ) needed ON b.trade_date=needed.trade_date AND b.code=needed.code
            LEFT JOIN dated_stocks m ON b.code = m.code
                AND b.trade_date >= m.valid_from AND b.trade_date < m.valid_to
            WHERE b.trade_date >= ? AND b.tradestatus = 1 AND b.is_st = 0
            """,
            [score_from],
        ).df()

        # Preload cached 5-minute bars once (avoids opening DuckDB per wave-day inside loop)
        all_5m_df = conn.execute(
            "SELECT trade_date, bar_time, code, open, high, low, close, volume, amount FROM bars_5m WHERE trade_date >= ?",
            [score_from],
        ).df()
        conn.unregister("wave_sessions")

    # Index bars as {trade_date: {code: (name, limit_pct, low, close, preclose, pct_chg, amount, is_zt, lianban_count)}}
    # Using zip over column lists is ~4-5x faster than pandas itertuples()
    bars_by_date: dict[str, dict[str, tuple]] = {}
    if not bars_df.empty:
        col_td = bars_df["trade_date"].astype(str).tolist()
        col_code = bars_df["code"].astype(str).tolist()
        col_name = bars_df["name"].fillna("").astype(str).tolist()
        col_lim = bars_df["limit_pct"].fillna(10.0).astype(float).tolist()
        col_low = bars_df["low"].fillna(0.0).astype(float).tolist()
        col_cls = bars_df["close"].fillna(0.0).astype(float).tolist()
        col_pre = bars_df["preclose"].fillna(0.0).astype(float).tolist()
        col_pct = bars_df["pct_chg"].fillna(0.0).astype(float).tolist()
        col_amt = bars_df["amount"].fillna(0.0).astype(float).tolist()
        col_zt = bars_df["is_zt"].fillna(0).astype(int).tolist()
        col_lb = bars_df["lianban_count"].fillna(0).astype(int).tolist()
        for td_s, code_s, nm, lim_v, low_v, cls_v, pre_v, pct_v, amt_v, zt_v, lb_v in zip(
            col_td, col_code, col_name, col_lim, col_low, col_cls, col_pre, col_pct, col_amt, col_zt, col_lb
        ):
            d_map = bars_by_date.get(td_s)
            if d_map is None:
                d_map = {}
                bars_by_date[td_s] = d_map
            d_map[code_s] = (nm, lim_v, low_v, cls_v, pre_v, pct_v, amt_v, zt_v, lb_v)

    minute_groups = all_5m_df.groupby(["trade_date", "code"], sort=False).indices
    intraday_cache = {}

    # --- Stage 2: Prune to Core Candidates (Top-3 Gain + Highest Board) & Score ---
    candidate_rows: list[dict[str, Any]] = []
    for w in waves:
        wid = w["wave_id"]
        launch_td = w["launch_date"]
        launch_day_dict = bars_by_date.get(launch_td)
        if not launch_day_dict:
            continue

        for d_info in wave_days_map[wid]:
            if d_info["wave_day_num"] < 2 or not d_info["observable"]:
                continue
            td = d_info["trade_date"]
            day_dict = bars_by_date.get(td)
            if not day_dict:
                continue

            matched: list[tuple[float, int, float, str, tuple]] = []
            day_max_h = 0
            for c in concept_members.get((w["concept_code"], td), ()):
                launch = launch_day_dict.get(c)
                if launch is None or launch[4] <= 0:
                    continue
                base_px = launch[4]
                rec = day_dict.get(c)
                if rec is None:
                    continue
                cum_ret = round((rec[3] / base_px - 1.0) * 100.0, 2)
                lb = rec[8]
                if lb > day_max_h:
                    day_max_h = lb
                matched.append((cum_ret, lb, rec[6], c, rec))

            if not matched:
                continue

            # Preserve the business priorities. Resolve exact ties by code,
            # independent of DuckDB storage order and parallel scan order.
            matched.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3]))

            # PRUNING: Keep Top-3 cumulative gainers + highest consecutive board leaders (max 5 stocks)
            pruned: list[tuple[int, float, str, tuple]] = []
            for rank_idx, (cum_ret, lb, _, code_s, rec) in enumerate(matched, start=1):
                if rank_idx <= 3 or (day_max_h >= 2 and lb == day_max_h):
                    pruned.append((rank_idx, cum_ret, code_s, rec))
                    if len(pruned) >= 5:
                        break

            # Check if 5-minute bars are already cached for this (wave, day)
            vwap_results: dict[str, dict[str, Any]] = {}
            is_div = int(d_info["is_divergence"])
            if is_div == 1:
                peers = {}
                for _, _, code, rec in pruned:
                    key = (td, code)
                    if key not in minute_groups:
                        continue
                    if key not in intraday_cache:
                        intraday_cache[key] = _stock_intraday(
                            all_5m_df.iloc[minute_groups[key]], rec[4], round(rec[4] * (1 + rec[1] / 100), 2)
                        )
                    peers[code] = intraday_cache[key]
                vwap_results = _score_peers(peers)

            for g_rank, cum_ret, code_s, rec in pruned:
                name_s, _, low_px, _, pre, pct, _, is_zt, lb = rec

                # Daily-bar initiative score (0-60)
                daily_score = 0.0
                tags: list[str] = [f"波段涨幅#{g_rank}({cum_ret:+.1f}%)"]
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
                    total_score = round(daily_score, 1)

                candidate_rows.append(
                    {
                        "wave_id": wid,
                        "trade_date": td,
                        "code": code_s,
                        "concept_code": w["concept_code"],
                        "concept_name": d_info["concept_name"],
                        "name": name_s,
                        "wave_day_num": int(d_info["wave_day_num"]),
                        "cum_ret_since_launch": float(cum_ret),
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

    with derived_transaction(db_path) as conn:
        receipt.require_current(conn, inputs)
        if merge_cutoff is not None:
            # An existing wave may now extend across the cutoff. Replace
            # all its scores, including members that dropped out before it.
            conn.execute(
                """
                DELETE FROM dragon_candidates
                WHERE trade_date >= ? OR wave_id IN (SELECT unnest(?::VARCHAR[]))
                """,
                [merge_cutoff, obsolete + [w["wave_id"] for w in waves]],
            )
            conn.execute("DELETE FROM theme_waves WHERE wave_id IN (SELECT unnest(?::VARCHAR[]))", [obsolete])
        else:
            conn.execute("DELETE FROM theme_waves")
            conn.execute("DELETE FROM dragon_candidates")

        if not wave_df.empty:
            conn.register("tmp_w", wave_df)
            conn.execute("INSERT OR REPLACE INTO theme_waves SELECT * FROM tmp_w")
            conn.unregister("tmp_w")

        if not cand_df.empty:
            conn.register("tmp_dc", cand_df)
            conn.execute("INSERT OR REPLACE INTO dragon_candidates SELECT * FROM tmp_dc")
            conn.unregister("tmp_dc")

        if merge_cutoff:
            receipt.remember(conn, inputs)
        else:
            conn.execute("DELETE FROM derived_refresh_state WHERE stage='waves'")
        plan.finish(conn, run_id, valid_dates[-1])
        total_waves = int(conn.execute("SELECT COUNT(*) FROM theme_waves").fetchone()[0] or 0)
        total_cands = int(conn.execute("SELECT COUNT(*) FROM dragon_candidates").fetchone()[0] or 0)

    return total_waves, total_cands


def sync_pruned_5m_bars(
    *,
    lookback_days: int = 180,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> Sync5mReport:
    """Fetch Baostock 5-minute bars ONLY for pruned (code, divergence_date) pairs in sustained waves."""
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
        # Still re-score the recent window in case waves were rebuilt on existing cached 5m bars
        _, report.rescored_rows = build_theme_waves_and_dragons(
            db_path=db_path, incremental_days=max(30, int(lookback_days))
        )
        return report

    report.target_pairs = len(pairs_df)
    grouped = pairs_df.groupby("code")["trade_date"].apply(list).to_dict()
    report.unique_stocks = len(grouped)

    with baostock_session(timeout=20.0) as bs:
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
                        reconnect_baostock(bs)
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

    _, report.rescored_rows = build_theme_waves_and_dragons(
        db_path=db_path, incremental_days=max(30, int(lookback_days))
    )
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
