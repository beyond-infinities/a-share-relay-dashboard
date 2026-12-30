"""Evidence for EOD selection inputs. Never a confidence score for fills or returns."""

from __future__ import annotations

import json
from datetime import datetime

import numpy as np
import pandas as pd

from src.storage import availability
from src.storage.derived_state import market_totals


LABELS = {"supported": "当日证据支持", "reconstructed": "近似重建", "insufficient": "证据不足"}
SCOPE = "盘后选股依据"
_INDUSTRY = {"relay_main_theme", "freeze_reversal", "first_yin_pullback"}


def inspect_coverage(conn, dates, floor, start, end):
    """Audit the union without introducing extra days into the simulation."""
    if not floor or end < floor:
        if not dates:
            return pd.DataFrame(), {}
        return availability.market_coverage(conn, pd.DataFrame({"trade_date": dates}), floor), {}

    # Include the prefix even for a one-day probe. A known roster without any
    # prices also breaks a chain, even if both derived daily tables are missing.
    sessions = conn.execute("""
        SELECT trade_date, bool_or(has_emotion) FROM (
            SELECT DISTINCT trade_date, false AS has_emotion FROM daily_bars WHERE trade_date BETWEEN ? AND ?
            UNION ALL SELECT trade_date, true FROM hist_market_daily WHERE trade_date BETWEEN ? AND ?
            UNION ALL SELECT roster_date, false FROM observation_batches WHERE roster_date BETWEEN ? AND ?
                      AND roster_date=strftime(observed_at, '%Y%m%d')
        ) GROUP BY trade_date
    """, [floor, end] * 3).fetchall()
    days = sorted(set(dates).union(r[0] for r in sessions))
    if not days:
        return pd.DataFrame(), {}
    # The amount mean uses five stored rows. For emotion (including yesterday's)
    # also keep the last active non-limit anchor before the prior session.
    # With no such trade start at the first stored row: a suspension also
    # resets the streak, even if all observed trades have been limit-ups.
    first = next((i for i, d in enumerate(days) if d >= start), len(days))
    if first > 5:
        oldest = _history_start(conn, days[first - 5], days[first - 1], floor, end)
        days = [d for d in days if d >= oldest]
    full = availability.market_coverage(conn, pd.DataFrame({"trade_date": days}), floor)
    # A roster-only day is absent from the model's LAG window. It still
    # disproves a claim that a two-sessions-old score belongs to yesterday.
    no_score = {day for day, present in sessions if not present}
    full["previous_emotion_missing"] = full.trade_date.shift().isin(no_score)
    selected = full.loc[full.trade_date.between(start, end)]
    verified = (full.roster_size > 0) & (full.missing_bars == 0) & (full.outside_roster == 0) & (full.unverified_bars == 0)
    if not verified.loc[selected.index].any():
        return selected, {}
    checks = _check_derivations(conn, days, full.loc[verified, "trade_date"].tolist())
    return selected, {td: row for td, row in checks.items() if td >= start}


def _history_start(conn, oldest, prior_session, floor, end):
    """A cached flag can suggest a replay boundary, but cannot certify it."""
    from src.history_sync import annotate_bars_limit_and_lianban

    candidates = conn.execute("""
        WITH origins AS (
            SELECT code, min(trade_date) AS first_day,
                   max(trade_date) FILTER (WHERE trade_date < ? AND tradestatus=1 AND is_zt=0) AS anchor
            FROM daily_bars WHERE trade_date BETWEEN ? AND ?
            GROUP BY code HAVING max(trade_date) FILTER (WHERE tradestatus=1)>=?
        )
        SELECT b.*, o.first_day FROM origins o JOIN daily_bars b
          ON b.code=o.code AND b.trade_date=coalesce(o.anchor, o.first_day)
    """, [prior_session, floor, end, prior_session]).df()
    if candidates.empty:
        return oldest
    replay = annotate_bars_limit_and_lianban(candidates)
    origins = replay.trade_date.where(replay.is_zt.eq(0), replay.first_day)
    return min(oldest, origins.min())


def _check_derivations(conn, days, verified):
    """Replay the recorded inputs using the writer's own formulas, never its mutable receipt."""
    from src.history_sync import annotate_bars_limit_and_lianban, summarize_traded_bars

    bars = conn.execute("""
        SELECT b.*, coalesce(nullif(m.industry,''),'未分类') AS industry,
               m.meta_source, m.name
        FROM daily_bars b JOIN (SELECT unnest(?) AS trade_date) d USING (trade_date)
        LEFT JOIN dated_stocks m ON b.code=m.code AND b.trade_date>=m.valid_from AND b.trade_date<m.valid_to
        ORDER BY b.code,b.trade_date
    """, [verified]).df()
    if bars.empty:
        return {}
    active = bars.tradestatus.eq(1)
    prices = bars[["open", "low", "high", "close", "preclose", "amount", "volume"]]
    valid = (bars.tradestatus.isin([0, 1]) & bars.is_st.isin([0, 1]) &
             (~active | ((np.isfinite(prices) & prices.gt(0)).all(axis=1)
                         & np.isfinite(bars.pct_chg) & np.isfinite(bars.turnover))))
    invalid = set(bars.loc[~valid, "trade_date"])
    bars = bars.loc[~bars.trade_date.isin(invalid)].reset_index(drop=True)
    checks = {td: {"invalid": True} for td in invalid}
    if bars.empty:
        return checks

    # Require an observed non-limit row as the anchor of every streak.
    # A missing session or a missing security resets that proof. Suspensions
    # are stored rows for the five-bar mean, but not prior traded emotion rows.
    index = {day: i for i, day in enumerate(days)}
    pos = bars.trade_date.map(index)
    block = (bars.code.ne(bars.code.shift()) | pos.diff().ne(1)).cumsum()
    replay = annotate_bars_limit_and_lianban(bars)
    known = replay.is_zt.eq(0).groupby(block).cummax()
    flags = ["is_zt", "is_dt", "touched_zt"]
    agrees = replay[flags].eq(bars[flags]).all(axis=1) & (~known | replay.lianban_count.eq(bars.lianban_count))
    valid_chain = known & agrees
    traded = bars.loc[bars.tradestatus.eq(1)].copy()
    if traded.empty:
        return checks
    active_block = block.loc[traded.index]
    prior = valid_chain.loc[traded.index].groupby(active_block).shift(1, fill_value=False)
    trade_conflict = (~agrees.loc[traded.index]).groupby(active_block).shift(1, fill_value=False)
    stored_conflict = (~agrees).groupby(block).shift(1, fill_value=False)
    history = valid_chain.loc[traded.index] & prior
    metadata = (~traded.meta_source.fillna("").str.strip().isin(["", "local_baseline"])
                & ~traded.industry.str.strip().isin(["", "未分类"]) & traded.name.fillna("").str.strip().ne(""))
    missing_amounts = (~np.isfinite(bars.amount)).groupby(block).cumsum()
    volume = missing_amounts.groupby(block).shift(1).eq(missing_amounts.groupby(block).shift(6, fill_value=0))
    volume &= bars.groupby(block).cumcount().ge(5)
    facts = pd.DataFrame(dict(day=traded.trade_date, history=history, directory=metadata,
                              volume=volume.loc[traded.index])).groupby("day").all()
    market, industries = summarize_traded_bars(traded, {})
    actual = conn.execute("""
        SELECT trade_date, emotion_score FROM hist_market_daily
        WHERE trade_date IN (SELECT unnest(?))
    """, [verified]).df().set_index("trade_date")
    # Signal scores use both the actual sector rank and its limit-up count.
    keys = ["trade_date", "industry"]
    fields = ["rank_by_zt", "zt_count"]
    ranks = conn.execute("""
        SELECT trade_date, industry, rank_by_zt, zt_count FROM hist_industry_daily
        WHERE trade_date IN (SELECT unnest(?))
    """, [verified]).df().set_index(keys)
    expected = industries.set_index(keys)[fields]
    matches = expected.eq(ranks.reindex(expected.index)).all(axis=1).groupby(level=0).all()
    scores = market.set_index("trade_date").emotion_score
    matched = scores.eq(actual.emotion_score.reindex(scores.index))
    conflicts = set(bars.loc[~agrees, "trade_date"])
    prior_conflicts = set(traded.loc[trade_conflict, "trade_date"])
    stored_conflicts = set(traded.loc[stored_conflict.loc[traded.index], "trade_date"])
    for day, row in facts.iterrows():
        checks[day] = dict(history=bool(row.history), directory=bool(row.directory),
                           volume=bool(row.volume), invalid=day in conflicts,
                           prior_conflict=day in prior_conflicts, stored_conflict=day in stored_conflicts,
                           score=bool(matched.loc[day]), ranks=bool(matches.loc[day]))
    for day in facts.index:
        i = index[day]
        prev = checks.get(days[i - 1], {}) if i else {}
        checks[day]["previous"] = bool(prev.get("history") and prev.get("score") and not prev["invalid"])
        checks[day]["previous_conflict"] = bool(prev.get("invalid") or prev.get("prior_conflict")
                                                 or (prev.get("history") and not prev.get("score")))
    return checks


def _dragon_missing(strategy, params, day, bars, market):
    observations = bars["dragon_confirmation_known"].dropna()
    if observations.empty:
        return "没有可核的龙头观察"
    if bars.joined_dragons.sum() != market["expected_dragons"]:
        return "龙头观察关联缺行"
    if params.get("require_sustained_3d", True) and not observations.all():
        return "波段日序无法确认"
    if params.get("require_vwap_hold"):
        eligible = strategy.select_candidates(day, bars, market, dict(params, require_vwap_hold=False))
        if not eligible.empty and bars.loc[bars.code.isin(eligible.code), "dragon_close_above_vwap"].isna().any():
            return "缺少所需均价线证据"
    return None


def _complete_inputs(bars, active, model):
    """Check the actual selector inputs even when their timestamps are unavailable."""
    if not bars.tradestatus.isin([0, 1]).all():
        return False
    required = ["is_st", "is_zt", "is_dt", "touched_zt", "lianban_count", "pct_chg", "amount", "close"]
    if model in {"relay_main_theme", "freeze_reversal"}:
        required.extend(["high", "low", "turnover"])
    return np.isfinite(active[required].to_numpy(dtype=float, na_value=np.nan)).all()


def assess_day(strategy, params, day, bars, market, coverage, checks):
    """Grade what could support the selection, irrespective of signal count or P&L."""
    missing, approximate = [], []
    if not market or not 0 <= market.get("emotion_score", np.nan) <= 100:
        missing.append("缺少有效的当日情绪")
    if bars.empty:
        missing.append("缺少当日日线")
    if not coverage.get("inputs_tracked"):
        approximate.append("早于本机留存期")
    elif not coverage.get("roster_size"):
        approximate.append("没有当日留存的来源名单")
    for field, label in (("missing_bars", "名单内缺行"), ("outside_roster", "名单外日线"),
                         ("unverified_bars", "日线或更正版本当日不可核")):
        if coverage.get(field):
            missing.append(f"{label} {int(coverage[field])} 股")
    if not missing and "industry_rank_known" in bars:
        active = bars.loc[bars.tradestatus == 1]
        if active.empty:
            missing.append("无可交易行")
        elif not _complete_inputs(bars, active, strategy.name):
            missing.append("日线必需字段缺失或无效")
        elif any(market.get(k) != v for k, v in market_totals(active).items()):
            missing.append("日线与市场汇总不符")
        if strategy.name == "dragon_initiative":
            problem = _dragon_missing(strategy, params, day, bars, market)
            if problem:
                missing.append(problem)
            approximate.append("历史波段覆盖和分钟数据时点未留证")
        elif strategy.name in _INDUSTRY:
            if not active.industry_rank_known.all():
                missing.append("缺少行业排名")
        else:
            approximate.append("未核对该模型的输入依赖")
        rebound = strategy.name == "freeze_reversal" and params.get("require_rebound")
        if rebound and (coverage.get("previous_emotion_missing")
                        or not 0 <= market.get("prev_emotion_score", np.nan) <= 100):
            missing.append("缺少有效的前一日情绪")
        if not approximate or checks:
            if checks.get("invalid"):
                missing.append("日线字段或判板复算异常")
            elif not checks:
                approximate.append("前置输入未核实")
            else:
                if checks["prior_conflict"] or (strategy.name == "first_yin_pullback" and checks["stored_conflict"]):
                    missing.append("前置判板或连板复算不符")
                elif not checks["history"]:
                    approximate.append("前次交易或连板起点未留证")
                elif not checks["score"]:
                    missing.append("当日情绪复算不符")
                if strategy.name in _INDUSTRY:
                    if not checks["directory"]:
                        approximate.append("历史证券或行业目录待核")
                    elif not checks["ranks"]:
                        missing.append("行业排名或涨停数复算不符")
                if strategy.name == "freeze_reversal":
                    if not checks["volume"]:
                        approximate.append("前五条成交额记录未完整留证")
                    if rebound and checks["previous_conflict"]:
                        missing.append("前一日情绪复算不符")
                    elif rebound and not checks["previous"]:
                        approximate.append("前一日情绪依据待核")
    elif not missing:
        approximate.append("缺少分级所需的面板字段")
    grade = "insufficient" if missing else "reconstructed" if approximate else "supported"
    return dict(date=day, grade=grade, label=LABELS[grade], reasons=missing + approximate)


def summarize(days):
    counts = {key: 0 for key in LABELS}
    for row in days:
        counts[row["grade"]] += 1
    grade = next((key for key in reversed(LABELS) if counts[key]), "insufficient")
    return dict(version=1, grade=grade, label=LABELS[grade], counts=counts, days=days)


def describe(evidence):
    if not evidence:
        return f"{SCOPE}未分级。"
    days = evidence["days"]
    if not days:
        return f"{SCOPE}证据不足，区间内无可核样本。"
    if len(days) == 1:
        reasons = "、".join(days[0]["reasons"])
        detail = f"（{reasons}）" if reasons else ""
    else:
        detail = "（按最低等级，" + "、".join(
            f"{LABELS[key]} {evidence['counts'][key]} 日" for key in LABELS
        ) + "）"
    return f"{SCOPE}为{evidence['label']}{detail}。仅核本地日终输入，成交与收益均为模拟。"


def saved_summary(params_json):
    """Read the archived assessment only. Never infer an old grade from today's DB."""
    try:
        data = json.loads(params_json)
        saved = data["evidence"]
        if (type(saved["version"]) is not int or saved["version"] != 1
                or not isinstance(saved["days"], list) or not saved["days"]
                or any(type(saved["counts"][key]) is not int for key in LABELS)):
            return "未分级"
        for boundary in (data["start_date"], data["end_date"]):
            if not isinstance(boundary, str) or len(boundary) != 8 or not boundary.isdigit():
                return "未分级"
            datetime.strptime(boundary, "%Y%m%d")
        previous = ""
        for row in saved["days"]:
            day, reasons = row["date"], row["reasons"]
            if (not isinstance(day, str) or len(day) != 8 or not day.isdigit() or day <= previous
                    or not data["start_date"] <= day <= data["end_date"]
                    or row["label"] != LABELS[row["grade"]]
                    or not isinstance(reasons, list) or not all(isinstance(v, str) and v for v in reasons)
                    or bool(reasons) != (row["grade"] != "supported")):
                return "未分级"
            datetime.strptime(day, "%Y%m%d")
            previous = day
        expected = summarize(saved["days"])
        if (expected["counts"] != saved["counts"] or expected["grade"] != saved["grade"]
                or expected["label"] != saved["label"]):
            return "未分级"
        return expected["label"]
    except (KeyError, TypeError, ValueError, RecursionError):
        return "未分级"
