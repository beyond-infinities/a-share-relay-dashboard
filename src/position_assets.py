"""Compute long-only exposure from a self-contained statement, never from fills."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
import re

from src.experience_workspace import require
from src.position_fields import _clock, _identity, _text, effective_plan


def _money(value):
    require(type(value) in (int, Decimal) and 0 <= value <= 10**16
            and Decimal(value).as_tuple().exponent >= -2)
    return Decimal(value)


def _rounded(value):
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _positions(rows):
    require(isinstance(rows, list))
    holdings = {}
    for row in rows:
        require(type(row) is dict and set(row) == {"code", "value", "groups"})
        code = _text(row["code"])
        require(re.fullmatch("[0-9]{6}", code) and code not in holdings)
        value = _money(row["value"])
        require(value > 0 and isinstance(row["groups"], list))
        holdings[code] = (value, sorted({_text(label, 64) for label in row["groups"]}))
    return holdings


def _ratio_delta(exposure, key):
    return None if key is None else _rounded(exposure - Decimal(str(key)))


def _compute(equity, total, positions, plan, prior):
    if equity <= 0 or total > equity or total != sum(v for v, _ in positions.values()):
        return None, None
    ratio = total * 100 / equity
    weights = {}
    stocks = []
    amounts = defaultdict(Decimal)
    for code, (value, labels) in sorted(positions.items()):
        stocks.append(dict(code=code, pct=_rounded(value * 100 / equity), groups=labels))
        for label in labels:
            amounts[label] += value
    covered = all(labels for _, labels in positions.values())
    previous = prior[1] if covered and prior and prior[1] is not None else None
    groups = []
    for label in sorted(set(amounts) | set(previous or {})):
        value = amounts.get(label, Decimal(0))
        weight = value * 100 / equity
        if value:
            weights[label] = weight
        groups.append(dict(label=label, equity_pct=_rounded(weight),
                           stock_pct=_rounded(value * 100 / total) if total else None,
                           change=None if previous is None else _rounded(weight - previous.get(label, 0))))
    target = plan["target"] if plan else None
    cap = plan["cap"] if plan else None
    cap_diff = _ratio_delta(ratio, cap)
    result = dict(actual=_rounded(ratio), target_delta=_ratio_delta(ratio, target),
                  cap_delta=cap_diff, excess=None if cap is None else max(0, cap_diff),
                  over_cap=None if cap is None else ratio > Decimal(str(cap)),
                  change=_rounded(ratio - prior[0]) if prior else None, stocks=stocks, groups=groups,
                  unassigned=sum(not labels for _, labels in positions.values()))
    return result, (ratio, weights if covered else None)


def build_snapshots(book, plans, as_of):
    snapshots = book.get("snapshots", [])
    require(isinstance(snapshots, list))
    ordered = {}
    for item in snapshots:
        require(type(item) is dict and set(item) == {"date", "account", "currency", "at", "kind", "event_at",
                                                     "source", "scope", "complete", "equity", "stock_value", "positions"})
        _identity(item, book)
        at = _clock(item["at"])
        require(at not in ordered and type(item["complete"]) is bool)
        kind = item["kind"]
        require(kind in ("收盘", "成交前", "成交后"))
        if kind == "收盘":
            require(at == "15:00:00" and item["event_at"] is None)
        else:
            trade = _clock(item["event_at"])
            require(at < trade if kind == "成交前" else at > trade)
        # Reject malformed supplied evidence even if it cannot establish coverage.
        positions = _positions(item["positions"]) if item["positions"] is not None else None
        total = _money(item["stock_value"]) if item["stock_value"] is not None else None
        equity = item["equity"]
        if equity is not None:
            require(type(equity) in (int, Decimal))
            equity = _money(abs(equity)) * (-1 if equity < 0 else 1)
        _text(item["source"], 80)
        _text(item["scope"], 80)
        ordered[at] = item, positions, total, equity

    results = []
    prior = None
    for at, (item, positions, total, equity) in sorted(ordered.items()):
        if at > as_of or (item["event_at"] and item["event_at"] > as_of):
            continue
        plan = effective_plan(plans, at)
        metrics = None
        if (item["scope"] == "普通股票多头" and item["complete"] and equity is not None
                and positions is not None and total is not None):
            metrics, prior = _compute(equity, total, positions, plan, prior)
        else:
            prior = None
        results.append(dict(at=at, kind=item["kind"], event_at=item["event_at"], plan=plan,
                            source=item["source"], metrics=metrics))
    return results
