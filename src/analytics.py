"""Short-term consecutive-board relay (连板接力) analytics and emotion scoring."""

from __future__ import annotations

import json
from numbers import Real
from typing import Any, Mapping

import pandas as pd

TIER_SPECS = (
    (1, "1进2 (首板→2板)"),
    (2, "2进3 (2板→3板)"),
    (3, "3进4 (3板→4板)"),
    (4, "4板+ (高标晋级)"),
)


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _safe_mean(series: pd.Series, default: float = 0.0) -> float:
    clean = pd.to_numeric(series, errors="coerce").dropna()
    return float(clean.mean()) if not clean.empty else default


def _safe_win_rate(series: pd.Series, default: float = 0.0) -> float:
    clean = pd.to_numeric(series, errors="coerce").dropna()
    if clean.empty:
        return default
    return float((clean > 0).mean() * 100.0)


def classify_board_shape(
    first_seal_time: str,
    bomb_count: int,
    turnover_rate: float | None,
) -> str:
    """Classify intraday limit-up sealing quality for relay decision-making."""
    t = (first_seal_time or "").strip()
    bombs = int(bomb_count or 0)
    turnover = float(turnover_rate) if pd.notna(turnover_rate) else 0.0

    if t and t <= "09:26:00":
        if bombs == 0 and turnover <= 2.0:
            return "一字板"
        return "T字板"
    if t and t <= "09:35:00" and bombs == 0:
        return "早盘秒板"
    if bombs >= 2:
        return "烂板回封"
    if bombs == 1:
        return "分歧回封"
    if t and t >= "14:30:00":
        return "尾盘偷袭"
    return "换手封板"


def enrich_zt_pool(zt_df: pd.DataFrame) -> pd.DataFrame:
    """Add relay helper columns (封单比, 成交额亿, 板型) to zt_pool DataFrame."""
    if zt_df.empty:
        return zt_df.copy()
    df = zt_df.copy()
    float_mv = pd.to_numeric(df["float_mv"], errors="coerce")
    seal_amt = pd.to_numeric(df["seal_amount"], errors="coerce")
    amount = pd.to_numeric(df["amount"], errors="coerce")

    df["seal_ratio_pct"] = ((seal_amt / float_mv) * 100.0).where(float_mv > 0, 0.0).round(2)
    df["amount_yi"] = (amount / 1e8).round(2)
    df["seal_yi"] = (seal_amt / 1e8).round(2)
    df["float_mv_yi"] = (float_mv / 1e8).round(2)
    df["board_shape"] = [
        classify_board_shape(t, b, tr)
        for t, b, tr in zip(df["first_seal_time"], df["bomb_count"], df["turnover_rate"])
    ]
    return df


def annotate_prev_zt_promotions(
    prev_zt_df: pd.DataFrame, zt_df: pd.DataFrame
) -> pd.DataFrame:
    """Mark yesterday's limit-up stocks with whether they promoted today and today's lianban count."""
    if prev_zt_df.empty:
        return prev_zt_df.copy()
    df = prev_zt_df.copy()
    if zt_df.empty:
        df["today_promoted"] = 0
        df["today_lianban"] = 0
        return df

    zt_map = dict(zip(zt_df["code"].astype(str), zt_df["lianban_count"].astype(int)))
    df["today_lianban"] = df["code"].astype(str).map(zt_map).fillna(0).astype(int)
    df["today_promoted"] = (df["today_lianban"] > 0).astype(int)
    return df


def compute_tier_promotions(prev_zt_df: pd.DataFrame) -> pd.DataFrame:
    """Compute tier-by-tier promotion rates and next-day premiums for 1进2, 2进3, 3进4, 4板+."""
    rows: list[dict[str, Any]] = []
    for tier_num, label in TIER_SPECS:
        if prev_zt_df.empty:
            subset = prev_zt_df
        elif tier_num < 4:
            subset = prev_zt_df[prev_zt_df["yesterday_lianban"] == tier_num]
        else:
            subset = prev_zt_df[prev_zt_df["yesterday_lianban"] >= 4]

        from_count = int(len(subset))
        if from_count == 0:
            rows.append(
                {
                    "from_tier": tier_num,
                    "tier_label": label,
                    "from_count": 0,
                    "promoted_count": 0,
                    "promotion_rate": 0.0,
                    "avg_pct": 0.0,
                    "win_rate": 0.0,
                    "promoted_stocks_json": "[]",
                }
            )
            continue

        promoted = subset[subset["today_promoted"] == 1].sort_values(
            ["today_lianban", "amount"], ascending=[False, False]
        )
        promoted_count = int(len(promoted))
        promo_list = [
            {
                "code": str(r["code"]),
                "name": str(r["name"]),
                "today_lianban": int(r["today_lianban"]),
                "industry": str(r.get("industry") or ""),
            }
            for _, r in promoted.iterrows()
        ]
        rows.append(
            {
                "from_tier": tier_num,
                "tier_label": label,
                "from_count": from_count,
                "promoted_count": promoted_count,
                "promotion_rate": round(promoted_count / from_count * 100.0, 1),
                "avg_pct": round(_safe_mean(subset["pct_chg"]), 2),
                "win_rate": round(_safe_win_rate(subset["pct_chg"]), 1),
                "promoted_stocks_json": json.dumps(promo_list, ensure_ascii=False),
            }
        )
    return pd.DataFrame(rows)


def emotion_score_components(metrics: Mapping[str, Any]) -> dict[str, float]:
    """Weighted points before rounding, in the original order of addition."""
    max_height = float(metrics.get("max_height") or 0)
    zt_count = float(metrics.get("zt_count") or 0)
    dt_count = float(metrics.get("dt_count") or 0)
    zb_rate = float(metrics.get("zb_rate") or 0)
    prev_lb_avg_pct = float(metrics.get("prev_lb_avg_pct") or 0)
    promo_lb_rate = metrics.get("promo_lb_rate")
    promo_1_to_2_rate = metrics.get("promo_1_to_2_rate")

    effective_promo = (
        float(promo_lb_rate)
        if promo_lb_rate is not None
        else (float(promo_1_to_2_rate) if promo_1_to_2_rate is not None else 15.0)
    )

    height_score = _clamp(max_height / 8.0 * 100.0)
    breadth_score = _clamp(zt_count - dt_count * 1.5)
    premium_score = _clamp((prev_lb_avg_pct + 4.0) / 10.0 * 100.0)
    promo_score = _clamp(effective_promo / 60.0 * 100.0)
    seal_score = _clamp(100.0 - zb_rate * 1.5)

    return dict(height=0.25 * height_score, breadth=0.20 * breadth_score,
                premium=0.25 * premium_score, promotion=0.15 * promo_score,
                seal=0.15 * seal_score)


def compute_emotion_score_and_phase(metrics: dict[str, Any]) -> tuple[float, str]:
    """Compute a 0-100 composite short-term relay emotion score and cycle phase label."""
    parts = emotion_score_components(metrics)
    score = round(parts["height"] + parts["breadth"] + parts["premium"]
                  + parts["promotion"] + parts["seal"], 1)

    if score < 22:
        phase = "冰点期"
    elif score < 40:
        phase = "弱修复 / 试错期"
    elif score < 60:
        phase = "震荡分歧期"
    elif score < 78:
        phase = "主升发酵期"
    else:
        phase = "高潮过热期"
    return score, phase


def build_daily_summary(
    zt_df: pd.DataFrame,
    prev_zt_df: pd.DataFrame,
    zb_df: pd.DataFrame,
    dt_df: pd.DataFrame,
    promotions_df: pd.DataFrame,
    index_info: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Aggregate daily summary KPIs for storage and dashboard rendering."""
    zt_count = int(len(zt_df))
    lianban_count = int((zt_df["lianban_count"] >= 2).sum()) if not zt_df.empty else 0
    dt_count = int(len(dt_df))
    zb_count = int(len(zb_df))
    denom = zt_count + zb_count
    zb_rate = round((zb_count / denom * 100.0), 1) if denom > 0 else 0.0
    max_height = int(zt_df["lianban_count"].max()) if not zt_df.empty else 0

    prev_zt_count = int(len(prev_zt_df))
    prev_zt_avg_pct = round(_safe_mean(prev_zt_df["pct_chg"]), 2) if not prev_zt_df.empty else 0.0
    prev_zt_win_rate = round(_safe_win_rate(prev_zt_df["pct_chg"]), 1) if not prev_zt_df.empty else 0.0

    prev_lb_df = (
        prev_zt_df[prev_zt_df["yesterday_lianban"] >= 2]
        if not prev_zt_df.empty
        else prev_zt_df
    )
    prev_lb_count = int(len(prev_lb_df))
    if prev_lb_count > 0:
        prev_lb_avg_pct = round(_safe_mean(prev_lb_df["pct_chg"]), 2)
        prev_lb_win_rate = round(_safe_win_rate(prev_lb_df["pct_chg"]), 1)
        promo_lb_rate = round(float((prev_lb_df["today_promoted"] == 1).mean() * 100.0), 1)
    else:
        prev_lb_avg_pct = prev_zt_avg_pct
        prev_lb_win_rate = prev_zt_win_rate
        promo_lb_rate = None

    promo_map = (
        dict(zip(promotions_df["from_tier"], promotions_df["promotion_rate"]))
        if not promotions_df.empty
        else {}
    )
    from_cnt_map = (
        dict(zip(promotions_df["from_tier"], promotions_df["from_count"]))
        if not promotions_df.empty
        else {}
    )
    promo_1_to_2 = promo_map.get(1) if from_cnt_map.get(1, 0) > 0 else None
    promo_2_to_3 = promo_map.get(2) if from_cnt_map.get(2, 0) > 0 else None

    idx = index_info or {}
    summary: dict[str, Any] = {
        "zt_count": zt_count,
        "lianban_count": lianban_count,
        "dt_count": dt_count,
        "zb_count": zb_count,
        "zb_rate": zb_rate,
        "max_height": max_height,
        "prev_zt_count": prev_zt_count,
        "prev_zt_avg_pct": prev_zt_avg_pct,
        "prev_zt_win_rate": prev_zt_win_rate,
        "prev_lb_count": prev_lb_count,
        "prev_lb_avg_pct": prev_lb_avg_pct,
        "prev_lb_win_rate": prev_lb_win_rate,
        "promo_1_to_2_rate": promo_1_to_2,
        "promo_2_to_3_rate": promo_2_to_3,
        "promo_lb_rate": promo_lb_rate,
        "sh_index_close": idx.get("sh_index_close"),
        "sh_index_pct": idx.get("sh_index_pct"),
        "total_amount": idx.get("total_amount"),
    }
    score, phase = compute_emotion_score_and_phase(summary)
    summary["emotion_score"] = score
    summary["emotion_phase"] = phase
    return summary


def prepare_prev_lianban_display(
    summary: Mapping[str, Any] | None,
    prev_zt_df: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Mark yesterday's consecutive-board evidence for presentation only.

    Stored summaries and scoring remain unchanged. When the source sample is empty
    or cannot be checked, dependent display metrics become missing instead of using
    the all-limit-up sample as a proxy.
    """
    display = dict(summary or {})
    sample_status = "pending"
    sample_count: int | None = None
    if prev_zt_df is not None:
        if prev_zt_df.empty:
            sample_status = "missing"
            sample_count = 0
        elif not {"yesterday_lianban", "pct_chg", "today_promoted"}.issubset(prev_zt_df.columns):
            sample_status = "pending"
        else:
            lianban = pd.to_numeric(prev_zt_df["yesterday_lianban"], errors="coerce")
            pct = pd.to_numeric(prev_zt_df["pct_chg"], errors="coerce")
            promoted = pd.to_numeric(prev_zt_df["today_promoted"], errors="coerce")
            valid_lianban = (
                lianban.notna()
                & lianban.ge(0)
                & lianban.mod(1).eq(0)
            ).fillna(False)
            sample_count = int(lianban.ge(2).fillna(False).sum())
            if not bool(valid_lianban.all()):
                sample_status = "pending"
                display["prev_lb_sample_status"] = sample_status
                display["prev_lb_sample_count"] = sample_count
                for key in (
                    "prev_lb_avg_pct",
                    "prev_lb_win_rate",
                    "promo_lb_rate",
                    "promo_1_to_2_rate",
                    "promo_2_to_3_rate",
                ):
                    display[key] = None
                return display
            pct_finite = pct.replace([float("inf"), float("-inf")], pd.NA).notna()
            valid_promoted = promoted.isin([0, 1])
            valid_pct_count = int(
                ((lianban >= 2) & pct_finite & valid_promoted).sum()
            )
            if sample_count == 0:
                sample_status = "missing"
            elif display.get("prev_lb_count") not in (None, sample_count):
                sample_status = "pending"
            elif valid_pct_count == sample_count:
                sample_status = "ready"
            else:
                sample_status = "pending"
    else:
        explicit_status = display.get("prev_lb_sample_status")
        if explicit_status in {"ready", "missing", "pending"}:
            sample_status = str(explicit_status)
            raw_explicit_count = display.get("prev_lb_sample_count", display.get("prev_lb_count"))
            try:
                sample_count = int(raw_explicit_count) if raw_explicit_count is not None else None
            except (OverflowError, TypeError, ValueError):
                sample_count = None
            display["prev_lb_sample_status"] = sample_status
            display["prev_lb_sample_count"] = sample_count
            if sample_status != "ready":
                for key in (
                    "prev_lb_avg_pct",
                    "prev_lb_win_rate",
                    "promo_lb_rate",
                    "promo_1_to_2_rate",
                    "promo_2_to_3_rate",
                ):
                    display[key] = None
            return display
        raw_count = display.get("prev_lb_count")
        try:
            if (
                raw_count is None
                or pd.isna(raw_count)
                or isinstance(raw_count, bool)
                or not isinstance(raw_count, Real)
                or not float(raw_count).is_integer()
                or float(raw_count) < 0
                or not pd.api.types.is_number(raw_count)
            ):
                raise ValueError
            sample_count = int(raw_count)
            sample_status = "ready" if sample_count > 0 else "missing"
        except (OverflowError, TypeError, ValueError):
            sample_status = "pending"
    display["prev_lb_sample_status"] = sample_status
    display["prev_lb_sample_count"] = sample_count
    if sample_status != "ready":
        for key in (
            "prev_lb_avg_pct",
            "prev_lb_win_rate",
            "promo_lb_rate",
            "promo_1_to_2_rate",
            "promo_2_to_3_rate",
        ):
            display[key] = None
    return display


def build_broken_high_boards(prev_zt_df: pd.DataFrame, min_yesterday_lb: int = 2) -> pd.DataFrame:
    """Return yesterday's consecutive-board stocks that failed to promote today, sorted by height & damage."""
    if prev_zt_df.empty or not {"yesterday_lianban", "today_promoted", "pct_chg"}.issubset(prev_zt_df.columns):
        return pd.DataFrame()
    lianban = pd.to_numeric(prev_zt_df["yesterday_lianban"], errors="coerce")
    promoted = pd.to_numeric(prev_zt_df["today_promoted"], errors="coerce")
    pct = pd.to_numeric(prev_zt_df["pct_chg"], errors="coerce")
    valid_lianban = (lianban.notna() & lianban.ge(0) & lianban.mod(1).eq(0)).fillna(False)
    valid_promoted = promoted.isin([0, 1])
    candidate = lianban.ge(min_yesterday_lb).fillna(False)
    valid_pct = pct.replace([float("inf"), float("-inf")], pd.NA).notna()
    if (
        not bool(valid_lianban.all())
        or not bool(valid_promoted[candidate].all())
        or not bool(valid_pct[candidate].all())
    ):
        return pd.DataFrame()
    failed = prev_zt_df[
        candidate
        & promoted.eq(0)
    ].copy()
    if failed.empty:
        return failed
    if "amount" in failed.columns:
        failed["amount_yi"] = (pd.to_numeric(failed["amount"], errors="coerce") / 1e8).round(2)
    else:
        failed["amount_yi"] = pd.NA
    return failed.sort_values(
        ["yesterday_lianban", "pct_chg"], ascending=[False, True]
    ).reset_index(drop=True)


def generate_daily_brief(
    trade_date: str,
    summary: dict[str, Any],
    zt_df: pd.DataFrame,
    promotions_df: pd.DataFrame,
    broken_high_df: pd.DataFrame,
    prev_zt_df: pd.DataFrame | None = None,
) -> str:
    """Generate a concise Markdown post-close relay brief for the daily journal."""
    if not summary:
        return ""
    display_summary = prepare_prev_lianban_display(summary, prev_zt_df)
    height = summary.get("max_height", 0)
    top_names = []
    if not zt_df.empty and height > 0:
        top_names = zt_df[zt_df["lianban_count"] == height]["name"].tolist()
    top_str = "、".join(top_names[:4]) if top_names else "无"

    promo_lines = []
    if display_summary["prev_lb_sample_status"] == "ready" and not promotions_df.empty:
        for _, r in promotions_df.iterrows():
            if int(r["from_count"]) > 0:
                promo_lines.append(
                    f"- {r['tier_label']}: **{int(r['promoted_count'])}/{int(r['from_count'])} ({r['promotion_rate']:.1f}%)** | 均幅 {r['avg_pct']:+.2f}%"
                )

    top_industries = ""
    if not zt_df.empty:
        ind_counts = (
            zt_df.groupby("industry")
            .agg(zt=("code", "count"), lb=("lianban_count", lambda s: int((s >= 2).sum())))
            .sort_values(["zt", "lb"], ascending=False)
            .head(3)
        )
        top_industries = "、".join(
            f"{ind}({int(row['zt'])}涨停/{int(row['lb'])}连板)"
            for ind, row in ind_counts.iterrows()
            if ind
        )

    nuclear_count = (
        int((broken_high_df["pct_chg"] <= -8.0).sum())
        if not broken_high_df.empty
        else 0
    )

    nuclear = "待核"
    if display_summary["prev_lb_sample_status"] == "ready":
        nuclear = f"{nuclear_count} 家"
        premium_line = (
            f"昨日连板均幅 **{float(display_summary.get('prev_lb_avg_pct') or 0):+.2f}%** "
            f"（红盘率 {float(display_summary.get('prev_lb_win_rate') or 0):.1f}%）"
        )
    else:
        premium_line = "昨日连板样本 **待核**（未用其他涨停样本替代）"
    lines = [
        f"### {trade_date} 盘后接力简报",
        f"- **情绪定位**: {summary.get('emotion_phase', '')}（评分 **{summary.get('emotion_score', 0):.1f}**）",
        f"- **空间高度**: **{height}板**（{top_str}）| 连板 **{summary.get('lianban_count', 0)}** 家 / 涨停 **{summary.get('zt_count', 0)}** 家 / 跌停 **{summary.get('dt_count', 0)}** 家",
        f"- **炸板与溢价**: 炸板率 **{summary.get('zb_rate', 0):.1f}%**（{summary.get('zb_count', 0)}家）| {premium_line}",
        f"- **核心行业**: {top_industries or '分散'}",
        f"- **高标断板重挫(≤-8%)**: {nuclear}",
        "",
        "**梯队晋级明细:**",
        *(promo_lines or (["- 昨日连板样本待核，未展示晋级表现"] if display_summary["prev_lb_sample_status"] != "ready" else ["- 昨日无涨停数据"])),
    ]
    return "\n".join(lines)
