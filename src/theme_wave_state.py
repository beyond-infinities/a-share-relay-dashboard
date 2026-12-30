"""Replay the original theme state machine before selecting waves for scoring."""
from __future__ import annotations

from collections import defaultdict
from typing import Any

import pandas as pd


def replay_waves(cd_df: pd.DataFrame, mkt_df: pd.DataFrame, min_launch_zt: int):
    mkt_map: dict[str, tuple[float, float, float]] = {}
    for row in mkt_df.itertuples(index=False):
        emo = float(row.emotion_score) if pd.notna(row.emotion_score) else float("nan")
        prev_emo = float(row.prev_emotion_score) if pd.notna(row.prev_emotion_score) else float("nan")
        if not (0 <= emo <= 100 and 0 <= prev_emo <= 100):
            emo = prev_emo = 0.0  # No evidence of a drop. The independent break rate still applies.
        zb = float(row.zb_rate) if pd.notna(row.zb_rate) else 0.0
        mkt_map[str(row.trade_date)] = (emo, prev_emo, zb)

    # --- Stage 1: Theme Wave State Machine (fast Python tuple iteration) ---
    waves: list[dict[str, Any]] = []
    wave_days_map: dict[str, list[dict[str, Any]]] = {}

    for c_code, grp in cd_df.groupby("concept_code", sort=False):
        c_code_s = str(c_code)
        td_list = grp["trade_date"].astype(str).tolist()
        zt_list = grp["zt_count"].fillna(0).astype(int).tolist()
        avg_pct_list = grp["avg_pct"].fillna(0.0).astype(float).tolist()
        up_ratio_list = grp["up_ratio"].fillna(0.0).astype(float).tolist()
        has_res_list = grp["has_resonance"].fillna(0).astype(int).tolist()
        zb_rate_list = grp["zb_rate"].fillna(0.0).astype(float).tolist()
        max_h_list = grp["max_height"].fillna(0).astype(int).tolist()

        names = grp["concept_name"].astype(str).tolist()
        counts = grp["member_count"].astype(int).tolist()

        active: dict[str, Any] | None = None
        active_days: list[dict[str, Any]] = []
        quiet_streak = 0
        n_rows = len(td_list)

        for i in range(n_rows):
            td = td_list[i]
            zt_c = zt_list[i]
            avg_pct = avg_pct_list[i]
            up_ratio = up_ratio_list[i]
            has_res = has_res_list[i]
            zb_rate = zb_rate_list[i]
            max_h = max_h_list[i]

            if active is None:
                req_zt = max(min_launch_zt, 3 if counts[i] > 80 else 2)
                p_start = max(0, i - 3)
                prev_cnt = i - p_start
                prev_avg_zt = (sum(zt_list[p_start:i]) / prev_cnt) if prev_cnt > 0 else 0.0
                linkage_ok = (avg_pct >= 2.0) or (up_ratio >= 0.65) or (zt_c >= req_zt + 1)
                if prev_avg_zt <= 1.5 and zt_c >= req_zt and linkage_ok:
                    launch_score = round(
                        min(zt_c, 10) * 6.0
                        + max(0.0, min(25.0, avg_pct * 5.0))
                        + (20.0 if has_res == 1 else 0.0),
                        1,
                    )
                    wid = f"{c_code_s}_{td}"
                    active = {
                        "wave_id": wid,
                        "concept_code": c_code_s,
                        "concept_name": names[i],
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
            mkt_emo, mkt_prev, mkt_zb = mkt_map.get(td, (50.0, 50.0, 0.0))

            theme_div = (
                (prev_day["zt_count"] >= 2 and zt_c <= prev_day["zt_count"] * 0.6)
                or (zb_rate >= 35.0)
                or (prev_day["avg_pct"] > 0.5 and avg_pct <= 0.0)
            )
            mkt_div = ((mkt_prev - mkt_emo) >= 8.0) or (mkt_zb >= 38.0)
            is_div = 1 if (day_num >= 2 and (theme_div or mkt_div)) else 0

            active["end_date"] = td
            active["duration_days"] = day_num
            if zt_c > active["peak_zt_count"]:
                active["peak_zt_count"] = zt_c
            if max_h > active["peak_max_height"]:
                active["peak_max_height"] = max_h
            if is_div:
                active["divergence_dates"].append(td)

            active_days.append(
                {
                    "trade_date": td,
                    "wave_day_num": day_num,
                    "concept_name": names[i],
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

            ended_today = quiet_streak >= 3 or day_num >= 25
            active_days[-1]["observable"] = not ended_today or bool(active["sustained_3d"])
            if ended_today:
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
    return waves, wave_days_map


def replacement_plan(existing, waves, cutoff: str):
    """Move each theme's boundary left to include complete overlapping intervals.

    A shortened wave can end before the cutoff, and a new wave can start before
    it. Follow both sets of intervals until no retained row crosses the boundary.
    Also repair overlapping legacy intervals within the replay horizon.
    """
    boundaries = defaultdict(lambda: cutoff)
    spans = defaultdict(list)
    previous = {}
    for _, code, start, end, status in existing:  # ordered by theme and launch date
        # Yesterday's active wave still needs a decision even when its theme
        # vanished before today's cutoff. A missing interval cannot pull the
        # boundary back in the usual overlap pass.
        if status != "ENDED" and end < cutoff:
            boundaries[code] = min(boundaries[code], start)
        if code in previous and previous[code][1] >= start:
            boundaries[code] = min(boundaries[code], previous[code][0])
        previous[code] = start, end
        spans[code].append((start, end))
    for wave in waves:
        spans[wave["concept_code"]].append((wave["launch_date"], wave["end_date"]))
    for code, intervals in spans.items():
        for start, end in sorted(intervals, reverse=True):
            if start < boundaries[code] <= end:
                boundaries[code] = start
    obsolete = [wid for wid, code, _, end, _ in existing if end >= boundaries[code]]
    selected = [w for w in waves if w["end_date"] >= boundaries[w["concept_code"]]]
    return obsolete, selected
