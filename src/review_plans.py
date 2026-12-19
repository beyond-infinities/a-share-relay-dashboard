"""Append-only personal plans and separate next-session observations."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import re
from uuid import uuid4

from src.config import LocalConfig
from src.experience_context import navigation
from src.review_files import encode, read_json, review_path, write_json
from src.review_report import _valid_date
from src.sync_jobs import _lock_stores

CST = timezone(timedelta(hours=8))
PLAN = {"action", "subject", "market", "reason", "invalidation"}
OBSERVATION = {"judgment", "opportunity", "execution", "outcome"}


class PlanConflict(Exception):
    """The viewed record or the adjacent stored day changed."""


def _require(condition):
    if not condition:
        raise ValueError("invalid_plan")


def _fields(row, keys, *, optional=False):
    _require(isinstance(row, dict) and row.keys() == keys)
    for value in row.values():
        _require(isinstance(value, str) and len(value) <= 2000 and (optional or value.strip()))
        value.encode()


def _timestamp(value):
    _require(isinstance(value, str))
    stamp = datetime.fromisoformat(value)
    _require(stamp.tzinfo == CST)
    return stamp.strftime("%Y%m%d")


def _validate(book, day):
    _require(isinstance(book, dict) and book.keys() == {"schema_version", "date", "items"}
             and type(book["schema_version"]) is int and book["schema_version"] == 1
             and book["date"] == day and isinstance(book["items"], list))
    seen = set()
    for item in book["items"]:
        _require(isinstance(item, dict) and item.keys() == {"id", "at", "plan", "reviews"})
        _require(isinstance(item["id"], str) and re.fullmatch("[a-f0-9]{32}", item["id"])
                 and item["id"] not in seen)
        seen.add(item["id"])
        _require(_timestamp(item["at"]) >= day)
        _fields(item["plan"], PLAN)
        _require(item["plan"]["action"] in ("买入", "卖出", "空仓") and isinstance(item["reviews"], list))
        for entry in item["reviews"]:
            _require(isinstance(entry, dict) and entry.keys() == {"day", "at", "notes"})
            _require(_valid_date(entry["day"]) and day < entry["day"] <= _timestamp(entry["at"]))
            _fields(entry["notes"], OBSERVATION, optional=True)
            _require(any(s.strip() for s in entry["notes"].values()))


def _load(cfg, day):
    _require(_valid_date(day))
    path = review_path(cfg, day + ".plans.json")
    book = read_json(path)
    if book is None:
        book = {"schema_version": 1, "date": day, "items": []}
    _validate(book, day)
    return book, sha256(encode(book)).hexdigest()


def _view(cfg, day, next_day):
    book, revision = _load(cfg, day)
    return {**book, "revision": revision, "next": next_day}


def read_plans(cfg: LocalConfig, day: str) -> dict:
    nav = navigation(cfg.market_db_path, day)
    previous = nav["previous"]
    return {"today": _view(cfg, day, nav["next"]),
            "previous": _view(cfg, previous, day) if previous else None}


def append_plan(cfg: LocalConfig, day: str, source: str, revision: str, change: dict) -> dict:
    """Plans bind to their origin. A review explicitly attests to the next trading date."""
    _require(_valid_date(source) and _valid_date(day) and source <= day and isinstance(change, dict))
    path = review_path(cfg, source + ".plans.json")
    with _lock_stores(path):
        book, current = _load(cfg, source)
        if current != revision:
            raise PlanConflict
        now = datetime.now(CST)
        at = now.isoformat(timespec="seconds")
        _require(day <= now.strftime("%Y%m%d"))
        if source == day:
            _require(change.keys() == {"plan"})
            item = dict(id=uuid4().hex, at=at, plan=change["plan"], reviews=[])
            book["items"].append(item)
        else:
            _require(change.keys() == {"id", "next_confirmed", "notes"} and change["next_confirmed"] is True)
            if navigation(cfg.market_db_path, day)["previous"] != source:
                raise PlanConflict
            item = next((row for row in book["items"] if row["id"] == change["id"]), None)
            _require(item is not None)
            item["reviews"].append(dict(day=day, at=at, notes=change["notes"]))
        _validate(book, source)
        write_json(path, book)
        return {"status": "saved", "source": source, "id": item["id"], "revision": sha256(encode(book)).hexdigest()}
