"""Ephemeral, user-supplied context. This reader never touches a file or ledger."""
from __future__ import annotations

from decimal import Decimal
import json
import re

from src.experience_workspace import WorkspaceError, require
from src.position_assets import build_snapshots
from src.position_fields import _text, _clock, _identity, effective_plan
from src.position_review import check_day


def _unique(pairs):
    obj = dict(pairs)
    require(len(pairs) == len(obj))
    return obj


def _ratio(value):
    if value is None:
        return None
    require(type(value) in (int, Decimal) and 0 <= value <= 100 and Decimal(value).as_tuple().exponent >= -2)
    return float(value)


def _plans(book):
    require(isinstance(book["plans"], list))
    result = []
    for item in book["plans"]:
        require(type(item) is dict and set(item) == {"date", "account", "currency", "at", "version",
                                                     "source", "target", "cap", "reason"})
        _identity(item, book)
        source = item["source"]
        require(source in ("当时计划", "事后回忆", "模型建议"))
        target, cap = _ratio(item["target"]), _ratio(item["cap"])
        require(target is not None or cap is not None)
        require(target is None or cap is None or target <= cap)
        result.append(dict(at=_clock(item["at"]), version=_text(item["version"], 32),
                           source=source, target=target, cap=cap, reason=_text(item["reason"])))
    require(len({r["version"] for r in result}) == len(result))
    active = [r["at"] for r in result if r["source"] == "当时计划"]
    require(len(set(active)) == len(active))
    return sorted(result, key=lambda r: r["at"])


def _decisions(book):
    result = []
    require(isinstance(book["decisions"], list))
    for item in book["decisions"]:
        require(type(item) is dict and set(item) == {"date", "account", "currency", "at", "code", "role",
                                                     "reason", "invalidation", "intent", "thesis"})
        _identity(item, book)
        require(item["role"] in ("原仓", "新交易") and item["intent"] in ("主动集中", "分散", "待核"))
        require(re.fullmatch("[0-9]{6}", _text(item["code"])))
        result.append(dict(at=_clock(item["at"]), code=item["code"], role=item["role"], intent=item["intent"],
                           reason=_text(item["reason"]), invalidation=_text(item["invalidation"]),
                           thesis=_text(item["thesis"])))
    return sorted(result, key=lambda r: r["at"])


def _parse(book, day):
    fields = {"version", "date", "account", "currency", "as_of", "plans", "decisions"}
    require(type(book) is dict and set(book) in (fields, fields | {"snapshots"}))
    require(type(book["version"]) is int and book["version"] == 1 and book["date"] == day)
    account = _text(book["account"], 40)
    require(book["currency"] == "CNY")
    at = _clock(book["as_of"])
    plans = [p for p in _plans(book) if p["at"] <= at]
    decisions = [d for d in _decisions(book) if d["at"] <= at]
    snapshots = build_snapshots(book, plans, at)
    require(plans or decisions or snapshots)
    return dict(read_only=True, date=day, account=account, currency="CNY", as_of=at, plans=plans,
                decisions=decisions, effective=effective_plan(plans, at), snapshots=snapshots)


def read_evidence(args):
    require(set(args) == {"date", "text"})
    day = check_day(args["date"])
    raw = args["text"]
    require(type(raw) is str and 0 < len(raw) <= 100_000)
    try:
        raw.encode()
        book = json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique,
                          parse_constant=lambda _: require(False))
        return _parse(book, day)
    except (ValueError, OverflowError, TypeError, ArithmeticError, KeyError, RecursionError):
        raise WorkspaceError("invalid", 400) from None
