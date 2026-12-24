"""Explicit local event and watch-list commands. No clock workers or network on reads."""
from __future__ import annotations

from datetime import date, datetime, timezone, timedelta
from uuid import uuid4
import re

from src.experience_workspace import require, version, WorkspaceError
from src.review_files import review_path, write_json, read_json
from src.sync_jobs import _lock_stores

FILENAME = "event-calendar.json"
CST = timezone(timedelta(hours=8))


def _text(value, size, *, optional=False):
    require(type(value) is str and value.isprintable() and len(value) <= size)
    require((optional or value) and value.strip() == value)


def _validate(book):
    require(type(book) is dict and set(book) == {"events", "watches", "days"})
    require(type(book["days"]) is int and 0 <= book["days"] <= 60)
    events, watches = book["events"], book["watches"]
    require(type(events) is list and len(events) <= 300 and type(watches) is list and len(watches) <= 60)
    ids, terms = set(), set()
    for event in events:
        require(type(event) is dict and set(event) == {"key", "day", "title", "note"})
        key = event["key"]
        require(type(key) is str and re.fullmatch("[a-f0-9]{32}", key) and key not in ids)
        ids.add(key)
        day = event["day"]
        require(type(day) is str and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day))
        try:
            require(date.fromisoformat(day).isoformat() == day)
        except ValueError:
            raise WorkspaceError("invalid") from None
        _text(event["title"], 120)
        _text(event["note"], 300, optional=True)
    for watch in watches:
        require(type(watch) is dict and set(watch) == {"term", "focus"})
        _text(watch["term"], 60)
        _text(watch["focus"], 100)
        term = watch["term"].casefold()
        require(term not in terms)
        terms.add(term)


def _local(api, args, write):
    path = review_path(api.config, FILENAME)
    try:
        book = read_json(path)
        if book is None:
            book = dict(events=[], watches=[], days=7)
        _validate(book)
    except (WorkspaceError, ValueError, RecursionError):
        raise WorkspaceError("calendar_invalid", 409) from None
    if write:
        require(args.get("revision") == version(book), "changed", 409)
        action = args.get("op")
        if action == "add":
            require(set(args) == {"op", "revision", "day", "title", "note"})
            require(not any(all(row[k] == args[k] for k in ("day", "title", "note")) for row in book["events"]),
                    "calendar_duplicate", 409)
            book["events"].append(dict(key=uuid4().hex, day=args["day"], title=args["title"], note=args["note"]))
        elif action == "remove":
            require(set(args) == {"op", "revision", "key"})
            rows = [row for row in book["events"] if row["key"] != args["key"]]
            require(len(rows) + 1 == len(book["events"]), "changed", 409)
            book["events"] = rows
        else:
            require(action == "watch" and set(args) == {"op", "revision", "watches", "days"})
            book.update(watches=args["watches"], days=args["days"])
        _validate(book)
        book["events"].sort(key=lambda r: r["day"])
        write_json(review_path(api.config, FILENAME), book)
    return dict(**book, today=datetime.now(CST).date().isoformat(), revision=version(book))


def calendar(api, action, args):
    if action == "calendar-fed":
        from src.fed_events import refresh
        require(args == {"fetch": True} and args["fetch"] is True)
        return refresh(datetime.now(timezone.utc))
    api.check_write()
    try:
        if action == "calendar-save":
            with _lock_stores(review_path(api.config, FILENAME)):
                return _local(api, args, True)
        require(action == "calendar" and not args)
        return _local(api, args, False)
    except (ValueError, OSError):
        raise WorkspaceError("calendar_unverified", 409) from None
