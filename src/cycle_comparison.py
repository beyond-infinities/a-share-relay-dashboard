"""Same-day diagnostics for two independent D16d sources. Never update either."""
from __future__ import annotations

from collections import Counter, defaultdict
from math import isfinite
from pathlib import Path
import re

import duckdb
import pandas as pd

from src.analytics import compute_emotion_score_and_phase, emotion_score_components
from src.common.price_limits import limit_prices
from src.common.stock_codes import classify_board_and_limit, is_a_share_equity_code
from src.relay_market_sample import _previous_candidate
from src.storage.duckdb_core import get_history_connection

POOLS = {"zt": "is_zt", "dt": "is_dt", "zb": "touched_zt"}
FACTORS = ("max_height", "zt_count", "dt_count", "prev_lb_avg_pct", "promo_lb_rate", "zb_rate")
SUMMARY_FIELDS = ("trade_date", "emotion_score", "emotion_phase", "zb_count", "prev_lb_count", *FACTORS)
BAR_FIELDS = ("trade_date", "code", "tradestatus", "is_st", "preclose", "close", "high", *POOLS.values())


def _select(conn, table, fields, dates):
    """Fixed field lists only. Older schemas may lack an individual input."""
    columns = {r[0] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema='main' AND table_name=?",
        [table]).fetchall()}
    if "trade_date" not in columns:
        return []
    selected = [key for key in fields if key in columns]
    rows = conn.execute(f"SELECT {', '.join(selected)} FROM {table} WHERE trade_date IN (?, ?)", dates)
    return [dict(zip(selected, row)) for row in rows.fetchall()]


def _history(path, dates):
    summaries, bars = defaultdict(list), defaultdict(list)
    if not path or not Path(path).is_file():
        return summaries, bars
    try:
        with get_history_connection(path, read_only=True) as conn:
            conn.execute("BEGIN TRANSACTION")
            for row in _select(conn, "hist_market_daily", SUMMARY_FIELDS, dates):
                summaries[row["trade_date"]].append(row)
            for row in _select(conn, "daily_bars", BAR_FIELDS, dates):
                bars[row["trade_date"]].append(row)
    except (OSError, duckdb.Error):
        # An unavailable detail table need not erase an already read daily score.
        pass
    return summaries, bars


def _number(value):
    return value if type(value) in (int, float) and isfinite(value) else None


def _count(value):
    return int(value) if _number(value) is not None and value >= 0 and value % 1 == 0 else None


def _score(row):
    value = _number(row.get("emotion_score"))
    return value if value is not None and 0 <= value <= 100 else None


def _points(row, snapshot):
    """Do not explain an imputed yesterday premium as actual relay performance."""
    if any(_number(row.get(k)) is None for k in FACTORS):
        return None
    if snapshot and (not _count(row.get("prev_lb_count"))
                     or row.get("prev_lb_sample_status", "ready") != "ready"):
        return None
    if (any(_count(row[k]) is None for k in FACTORS[:3])
            or not 0 <= row["promo_lb_rate"] <= 100 or not 0 <= row["zb_rate"] <= 100):
        return None
    if compute_emotion_score_and_phase(row)[0] != _score(row):
        return None
    return emotion_score_components(row)


def _side(source, today, yesterday):
    score, prior = _score(today), _score(yesterday)
    delta = round(score - prior, 1) if None not in (score, prior) else None
    direction = "待核" if delta is None else "上升" if delta > 0 else "下降" if delta < 0 else "持平"
    phase = today.get("emotion_phase")
    result = dict(source=source, score_version=None, score=score, prior_score=prior,
                  phase=phase if isinstance(phase, str) and phase.strip() else None,
                  delta=delta, direction=direction, contributions=None, residual=None)
    if delta is not None:
        current, before = (_points(row, source == "daily_summary") for row in (today, yesterday))
        if current and before:
            changes = {k: round(current[k] - before[k], 3) for k in current}
            result.update(contributions=changes, residual=round(delta - sum(changes.values()), 3))
    return result


def _valid_code(code):
    return isinstance(code, str) and bool(re.fullmatch("[0-9]{6}", code)) and is_a_share_equity_code(code)


def _snapshot_members(frame, day):
    if not isinstance(frame, pd.DataFrame) or "code" not in frame:
        return None
    if "trade_date" in frame and not frame["trade_date"].eq(day).fillna(False).all():
        return None
    codes = frame["code"].tolist()
    if not all(map(_valid_code, codes)) or len(codes) != len(set(codes)):
        return None
    return set(codes)


def _rebuild(bars):
    """Recompute only ordinary-limit references on identifiable, tradable bars."""
    counts = Counter(r.get("code") for r in bars if _valid_code(r.get("code")))
    active, priced, rates, st = {}, {}, [], set()
    suspended = 0
    for row in bars:
        code = row.get("code")
        if not _valid_code(code) or counts[code] != 1:
            continue
        if row.get("tradestatus") == 0:
            suspended += 1
            continue
        if row.get("tradestatus") != 1:
            continue
        active[code] = row
        if row.get("is_st") not in (0, 1) or not all(
                (_number(row.get(key)) or 0) > 0 for key in ("preclose", "close")):
            continue
        if row["is_st"]:
            st.add(code)
        rate = classify_board_and_limit(code)[1]
        rates.append(5 if code in st and rate == 10 else rate)
        priced[code] = row
    upper, lower = limit_prices([r["preclose"] for r in priced.values()], rates)
    flags = {k: {} for k in POOLS}
    for (code, row), up, down in zip(priced.items(), upper, lower):
        close = row["close"]
        flags["zt"][code] = close >= up
        flags["dt"][code] = close <= down
        high = _number(row.get("high"))
        if high is not None and high >= close:
            flags["zb"][code] = close < up <= high
    return active, suspended, st, flags


def _pool(key, old, fresh, st, members, snapshot_count, history_count):
    flag = POOLS[key]
    known = {k for k, r in old.items() if r.get(flag) in (0, 1)}
    stored = {k for k in known if old[k][flag] == 1}
    comparable = known.intersection(fresh)
    before = stored & comparable
    after = {k for k in comparable if fresh[k]}
    filtered = after - st
    # The removed ST group is a counterfactual, not an assertion about vendor filters.
    result = dict(snapshot_total=_count(snapshot_count), history_total=_count(history_count),
                  snapshot_rows=len(members) if members is not None else None,
                  stored=len(stored) if known else None, marked=len(known), comparable=len(comparable),
                  before=len(before) if comparable else None, after=len(after) if comparable else None,
                  added=sorted(after - before), removed=sorted(before - after),
                  excluded_st=sorted(after & st), non_st=len(filtered) if comparable else None,
                  common=None, snapshot_only=None, history_only=None, unknown=None)
    # Missing detail rows must not turn into apparent exclusions on the other side.
    if (members is not None and comparable and result["snapshot_total"] == len(members)
            and result["history_total"] == len(stored)):
        result.update(common=len(members & filtered), snapshot_only=sorted((members & comparable) - filtered),
                      history_only=sorted(filtered - members), unknown=sorted(members - comparable))
    return result


def _day(day, snapshot, history, data, bars):
    active, suspended, st, flags = _rebuild(bars)
    pools = {}
    for key in POOLS:
        members = _snapshot_members(data.get(key + "_pool"), day) if snapshot else None
        pools[key] = _pool(key, active, flags[key], st, members,
                           snapshot.get(key + "_count"), history.get(key + "_count"))
    return dict(date=day, bars=len(bars), active=len(active), suspended=suspended,
                unresolved=len(bars) - len(active) - suspended, pools=pools)


def compare_sources(day, display, data, history_path):
    """Return an additive panel without changing the original market or cycle payload."""
    previous = _previous_candidate(day)
    prior = data.get("comparison_prior") or {}
    prior_row = prior.get("summary") or {}
    series = data.get("cycle_history")
    if not prior_row and previous and isinstance(series, pd.DataFrame) and "trade_date" in series:
        matches = series[series["trade_date"] == previous]
        if len(matches) == 1:
            prior_row = matches.to_dict(orient="records")[0]
    if not previous or prior_row.get("trade_date") != previous:
        prior_row = {}
    history, bars = _history(history_path, [day, previous])
    current = history[day][0] if len(history[day]) == 1 else {}
    old = history[previous][0] if previous and len(history[previous]) == 1 else {}
    snapshot = _side("daily_summary", display, prior_row)
    rebuilt = _side("hist_market_daily", current, old)
    a, b = snapshot["delta"], rebuilt["delta"]
    relation = ("待核" if a is None or b is None else "方向相反" if a * b < 0 else
                "方向一致" if snapshot["direction"] == rebuilt["direction"] else "一侧持平")
    days = [_day(day, display, current, data, bars[day])]
    if previous:
        days.append(_day(previous, prior_row, old, prior, bars[previous]))
    return dict(version=1, as_of=day, prior_date=previous, relation=relation,
                snapshot=snapshot, history=rebuilt, days=days)
