"""Rolling scenarios for the read-only anomaly view. Never infer a regulatory event."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from math import isclose, isfinite
from typing import Any

import numpy as np

from src.anomaly_monitor import _build_dividend_adjusted_closes


def _line(bases: list[tuple[float, float]], index: float, window: int) -> float | None:
    if len(bases) < window:
        return None
    offset = 1 if window == 10 else 2
    return min(price * (offset + index / ref) for price, ref in bases[-window:])


def _below(price: float, line: float) -> bool:
    return price < line and not isclose(price, line, rel_tol=1e-12)


def _board(bases: list[tuple[float, float]], index: float, rate: float) -> dict[str, Any]:
    prev = bases[-1][0]
    price = float((Decimal(str(prev)) * (1 + Decimal(str(rate)) / 100)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP,
    ))
    short = _line(bases, index, 10)
    long = _line(bases, index, 30)
    assert short is not None and long is not None
    return {
        "preclose": prev, "limit_price": price, "line_10": round(short, 6), "line_30": round(long, 6),
        "headroom_pct": round((min(short, long) / prev - 1) * 100, 4),
        "below": _below(price, min(short, long)),
    }


_ENDS = [f"{minute // 60:02}:{minute % 60:02}" for minute in (
    *range(575, 691, 5), *range(785, 901, 5),
)]


def _valid_minutes(rows: list, close: float) -> bool:
    return ([row[0] for row in rows] == _ENDS and rows[-1][2] == close
            and all(h and c and isfinite(h) and isfinite(c) and h >= c > 0 for _, h, c in rows))


def _pullbacks(close: float, high: float | None, minutes: list) -> dict:
    """Stock-only evidence remains usable when the benchmark is unavailable."""
    if not high or not isfinite(high) or high < close:
        return {}
    result = {"close_pullback_pct": round((1 - close / high) * 100, 4)}
    if not _valid_minutes(minutes, close) or max(h for _, h, _ in minutes) != high:
        return result
    peak = drawdown = 0.0
    for _, h, c in minutes[:-1]:
        peak = max(peak, h)
        drawdown = max(drawdown, (1 - c / peak) * 100)
    result["intraday_pullback_pct"] = round(drawdown, 4)
    return result


def project_space(bars: list[tuple], indices: list[tuple], date: str, rate: float | None,
                  *, minutes=None, index_minutes=None) -> dict[str, Any]:
    """Use only the contiguous, traded suffix ending on date, without closing gaps.

    bars: (day, close, high, preclose, pct_chg, tradestatus), indices: (day, close).
    Both are chronological. The waiting price and future benchmark stay flat.
    """
    pending = {"data_status": "pending", "evidence": "日线或基准缺失、停牌或未对齐"}
    if not bars or bars[-1][0] != date:
        return pending
    _, close, high, _, _, traded = bars[-1]
    if traded != 1 or not close or not isfinite(close) or close <= 0:
        return pending
    result = pending | _pullbacks(close, high, minutes or [])
    if not indices or indices[-1][0] != date:
        return result
    prices, refs, changes, levels = [], [], [], []
    for (day, price, _, ref, change, traded), (idx_day, idx) in zip(reversed(bars), reversed(indices)):
        if (day != idx_day or traded != 1 or not price or not idx or
                not isfinite(price) or price <= 0 or not isfinite(idx) or idx <= 0):
            break
        prices.append(price)
        levels.append(idx)
        refs.append(ref)
        changes.append(change)
        if not (ref and isfinite(ref) and ref > 0) and not (
            change is not None and isfinite(change) and change > -100
        ):
            break  # this base is usable, but cannot bridge the preceding return
    if not prices:
        return result
    index = levels[0]
    adjusted = _build_dividend_adjusted_closes(
        *[np.asarray(series[::-1], dtype=float) for series in (prices, refs, changes)]
    )
    if not np.all(np.isfinite(adjusted) & (adjusted > 0)):
        return result
    bases = list(zip(adjusted.tolist(), reversed(levels)))
    if len(bases) >= 31 and "intraday_pullback_pct" in result and _valid_minutes(index_minutes or [], index):
        distances = []
        for (_, _, c), (_, _, idx) in zip(minutes[:-1], index_minutes[:-1]):
            line = min(_line(bases[:-1], idx, window) for window in (10, 30))
            distances.append((line / c - 1) * 100)
        result["intraday_distance_pct"] = round(min(distances), 4)
    lines = []
    for window in (10, 30):
        line = _line(bases[:-1], index, window)
        if line is None:
            result["evidence"] = f"仅有 {len(bases)} 个连续对齐样本，{window} 日窗口待核"
            return result
        lines.append(line)
        result[f"dev_{window}d"] = round(max(
            (close / p - index / i) * 100 for p, i in bases[-window - 1:-1]
        ), 2)
        result[f"triggered_{window}d"] = not _below(close, line)
    distance = (min(lines) / close - 1) * 100
    result["close_distance_pct"] = round(distance, 4)
    if rate not in (5, 10, 20):
        result["evidence"] = "适用涨停幅度待核"
        return result

    paths = []
    for start in range(1, 6):
        first = _board(bases, index, rate)
        second = None
        if start < 5:
            second = _board(bases + [(first["limit_price"], index)], index, rate)
        paths.append({
            "start": start, "first": first, "second": second,
            "release_pp": round(first["headroom_pct"] - distance, 4),
            "both_below": first["below"] and second["below"] if second else None,
        })
        bases.append((close, index))
    return {
        **result, "data_status": "ready", "paths": paths, "limit_pct": rate,
        "t1_trigger_headroom_pct": paths[0]["first"]["headroom_pct"],
        "evidence": "基准及等待期股价收平，涨停幅度不变，第二板以前一板收盘重算",
    }
