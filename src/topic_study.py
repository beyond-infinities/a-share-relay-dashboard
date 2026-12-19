"""Single-day exploratory cohorts. Inputs are point-in-time market records only."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from math import isfinite
from statistics import mean
import re

CST = timezone(timedelta(hours=8))


def _timestamp(value, day):
    if not isinstance(value, str) or not re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", value):
        return None
    try:
        dt = datetime.fromisoformat(value)
        local = dt.astimezone(CST) if dt.tzinfo else dt.replace(tzinfo=CST)
        return local if local.strftime("%Y%m%d") == day else None
    except (ValueError, OverflowError):
        return None


def closed_snapshot(value, day):
    stamp = _timestamp(value, day)
    return stamp is not None and stamp.hour >= 15


def _usable(row, day):
    evidence = _timestamp(row.get("evidence_time"), day)
    stored = _timestamp(row.get("updated_at"), day)
    if (row.get("trade_date") != day or not evidence or not stored or stored < evidence
            or row.get("source_status") not in ("available", "post_close")
            or row.get("corrected_at") or row.get("user_correction")
            or row.get("correction_history_json") != "[]" or not row.get("source_name")):
        return False
    source_time = row.get("source_time")
    if row["source_status"] == "post_close" and evidence.hour < 15:
        return False
    if source_time == f"{day} 盘后":
        return row["source_status"] == "post_close"
    if not source_time:
        return True
    if re.fullmatch(r"\d{2}:\d{2}(:\d{2})?", source_time):
        source_time = evidence.date().isoformat() + " " + source_time
    published = _timestamp(source_time, day)
    return bool(published and published <= evidence)


def _positive(value):
    return type(value) in (int, float) and isfinite(value) and value > 0


def exposures(day, pool, evidence):
    """Build support sets before any outcome is joined. Merge equal sets within a stock."""
    members = defaultdict(set)
    labels = defaultdict(set)
    codes = {p["code"] for p in pool}
    for record in evidence:
        code, topic = record["code"], (record["topic"] or "").strip()
        if code in codes and topic and _usable(record, day):
            members[topic].add(code)
            labels[code].add(topic)
    rows = []
    for stock in sorted(pool, key=lambda p: p["code"]):
        code = stock["code"]
        groups = defaultdict(list)
        for topic in sorted(labels[code]):
            peers = tuple(sorted(members[topic] - {code}))
            if peers:
                groups[peers].append(topic)
        tier, size = stock["lianban_count"], stock["float_mv"]
        rows.append(dict(code=code, tier=tier if type(tier) is int and tier > 0 else None,
                         size=size if _positive(size) else None,
                         count=len(groups) if labels[code] else None,
                         support=[dict(labels=topics, peers=list(peers)) for peers, topics in groups.items()]))
    return rows


def _match(rows):
    singles = [r for r in rows if r["count"] == 1 and r["size"] and r["tier"]]
    multiple = [r for r in rows if (r["count"] or 0) >= 2 and r["size"] and r["tier"]]
    pairs = []
    for left in sorted(multiple, key=lambda r: (r["tier"], r["size"], r["code"])):
        same = [r for r in singles if r["tier"] == left["tier"]]
        if same:
            right = min(same, key=lambda r: (abs(r["size"] - left["size"]), r["code"]))
            singles.remove(right)
            pairs.append((left, right))
    return pairs


def _outcome(row, outcome):
    row.update(promoted=None, turnover=None)
    if (not outcome or not row["tier"] or row["tier"] != outcome["yesterday_lianban"]
            or not _positive(outcome["amount"])):
        return
    flag = outcome["today_promoted"]
    expected = row["tier"] + 1 if flag else 0
    if flag in (0, 1) and outcome["today_lianban"] == outcome["pool_tier"] == expected:
        row["promoted"] = flag
    if _positive(outcome["turnover_rate"]):
        row["turnover"] = outcome["turnover_rate"]


def analyze(rows, outcomes, mode):
    """Match without replacement, then use metric-specific complete pairs."""
    pairs = _match(rows) if mode == "paired" else []
    for row in rows:
        _outcome(row, outcomes.get(row["code"]))
    groups = []
    if mode == "paired":
        for index, label in enumerate(("多题材", "单题材")):
            complete = lambda key: [p[index][key] for p in pairs if all(r[key] is not None for r in p)]
            flags, rates = complete("promoted"), complete("turnover")
            groups.append(dict(label=label, count=len(pairs), promoted=sum(flags), known=len(flags),
                               turnover=mean(rates) if rates else None, measured=len(rates)))
    else:
        buckets = defaultdict(list)
        for row in rows:
            row.pop("turnover")
            if row["tier"] and row["count"] is not None:
                buckets[row["tier"], row["count"]].append(row["promoted"])
        for (tier, count), values in sorted(buckets.items()):
            flags = [flag for flag in values if flag is not None]
            groups.append(dict(label=f"{tier} 板 · {count} 组", count=len(values),
                               promoted=sum(flags), known=len(flags)))
    return dict(rows=rows, groups=groups, pairs=[[a["code"], b["code"]] for a, b in pairs],
                missing=sum(row["count"] is None for row in rows))
