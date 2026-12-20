"""Parallel evidence for D16d. Keep original phases and confirmation intact."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from math import isfinite
from pathlib import Path

import duckdb

from src.market_breadth import load_market_breadth
from src.relay_market_sample import _previous_candidate
from src.storage.sqlite_market import effective_source_status


def _finite(value):
    return value if type(value) in (int, float) and isfinite(value) else None


def _band(score):
    if score is None or not 0 <= score <= 100:
        return "待核"
    for boundary, name in ((22, "冰点"), (40, "低位"), (60, "中位"), (78, "强势")):
        if score < boundary:
            return name
    return "过热"


def _feedback(row, previous, history):
    score = _finite(row.get("emotion_score"))
    old = _finite(previous.get("emotion_score"))
    delta = None if "待核" in (_band(score), _band(old)) else round(score - old, 1)
    days = 0
    cursor = row["trade_date"]
    while cursor in history and _band(_finite(history[cursor].get("emotion_score"))) in ("强势", "过热"):
        days += 1
        cursor = _previous_candidate(cursor)
    avg = _finite(row.get("prev_lb_avg_pct"))
    red = _finite(row.get("prev_lb_win_rate"))
    # Rebuilt history falls back to all limit-ups without a relay cohort.
    # A missing promotion rate marks that fallback. Never treat it as a positive premium.
    status = row.get("prev_lb_sample_status")
    if (status not in (None, "ready") or row.get("prev_lb_count") == 0
            or (status is None and _finite(row.get("promo_lb_rate")) is None)):
        avg = red = None
    risks = []
    for key, title, unit in (("dt_count", "跌停", "家"), ("zb_rate", "炸板率", "%")):
        value = _finite(row.get(key))
        if value is not None and value > 0:
            risks.append(f"{title} {value:g}{unit}")
    if avg is not None and avg < 0:
        risks.append("昨日连板平均为负")
    if delta is None:
        change = "变化待核"
    elif delta < 0:
        change = "走弱 · 修复未证实"
    elif not delta:
        change = "持平 · 修复未证实"
    elif score < 60 or old < 40:
        change = "修复观察" if avg is not None and avg > 0 else "分数回升 · 修复待核"
    else:
        change = "增强"
    return dict(score=score, band=_band(score), delta=delta, change=change, strong_days=days,
                premium=avg, red=red, risks=risks, limit_down=_finite(row.get("dt_count")),
                broken=_finite(row.get("zb_rate")))


def _environment(row, previous, path):
    amount = _finite(row.get("total_amount"))
    before = _finite(previous.get("total_amount"))
    change = round((amount / before - 1) * 100, 2) if (amount or 0) > 0 and (before or 0) > 0 else None
    up = down = None
    if path and Path(path).is_file():
        try:
            day = load_market_breadth(row["trade_date"], db_path=path)
            if day.sample_count:
                up, down = len(day.advances), len(day.declines)
        except (duckdb.Error, OSError, ValueError, TypeError):
            pass
    return dict(index_pct=_finite(row.get("sh_index_pct")), amount_change=change,
                advances=up, declines=down)


def _timely(record, date):
    if record.get("trade_date") != date or effective_source_status(record) != "available":
        return False
    if record.get("user_correction") or record.get("corrected_at"):
        return False
    try:
        def stamp_for(key):
            raw = str(record.get(key))
            if ":" not in raw:
                raise ValueError
            value = datetime.fromisoformat(raw)
            if value.strftime("%Y%m%d") != date or value.tzinfo is not None:
                raise ValueError
            return value

        recorded = stamp_for("evidence_time")
        if stamp_for("updated_at") < recorded:
            return False
        source = str(record.get("source_time") or "").strip()
        if len(source) > 8:
            return stamp_for("source_time") <= recorded
        return not source or datetime.strptime(source, "%H:%M:%S").time() <= recorded.time()
    except ValueError:
        return False


def _themes(scopes, date, yesterday, evidence, outcomes):
    # Match original prior-day source labels to the selected day's visible stages only.
    by_name = defaultdict(set)
    stages = []
    for key, label in (("old_cycle", "老方向"), ("new_cycle_candidates", "新候选"), ("unknown", "阶段待核")):
        for theme in scopes.get(key, []):
            name = str(theme.get("concept_name") or "").strip()
            if not name or theme.get("trade_date") != date:
                continue
            by_name[name].add(label)
            stages.append({"name": name, "scope": label, "stage": theme.get("stage") or "待核"})
    labels = defaultdict(set)
    for item in evidence:
        if yesterday and _timely(item, yesterday):
            name = str(item.get("topic") or "").strip()
            if name:
                labels[item.get("code")].update(by_name.get(name) or {"其他或待核"})
    counts = defaultdict(lambda: dict(total=0, comparable=0, negative=0, front=0, front_negative=0))
    for item in outcomes:
        if item.get("trade_date") != date:
            continue
        group = labels.get(item.get("code"), set())
        key = "重叠" if len(group) > 1 else next(iter(group), "缺归因")
        row = counts[key]
        row["total"] += 1
        pct = _finite(item.get("pct_chg"))
        if pct is None:
            continue
        row["comparable"] += 1
        row["negative"] += int(pct < 0)
        if (_finite(item.get("yesterday_lianban")) or 0) >= 2:
            row["front"] += 1
            row["front_negative"] += int(pct < 0)
    return dict(stages=stages, outcomes=[dict(scope=k, **v) for k, v in sorted(counts.items())])


def cycle_axes(observation, baseline, path=None, evidence=(), outcomes=()):
    date = observation["trade_date"]
    history = {r["trade_date"]: r for r in observation["rows"] if r["trade_date"] <= date}
    if date not in history:
        return None
    row = history[date]
    prev = _previous_candidate(date)
    previous = history.get(prev, {})
    return dict(as_of=date, prior_date=prev if previous else None,
                background=baseline.get("phase") if previous else None,
                environment=_environment(row, previous, path), feedback=_feedback(row, previous, history),
                themes=_themes(observation["cycles"], date, prev if previous else None, evidence, outcomes))
