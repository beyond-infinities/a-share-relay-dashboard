"""Validate and replay the separate, append-only discussion for one review draft."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import re

from src.config import load_local_config
from src.review_report import (
    DISCUSSION_LIMIT, SECTION_TITLES, ReviewReport, _read_local_file, _unique_fields, _valid_date, load_review_report,
)

TRADE_SOURCES = {
    "unverified": "账本尚未核对，成交情况待核",
    "screenshot": "仅有截图线索，委托与实际成交待核",
    "checked": "成交资料已核对，以报告列明的范围为准",
}
DECISIONS = {"report": "报告定稿", "principles": "修改交易原则", "plan": "采纳次日预案"}
DISPOSITIONS = {
    "resolved": "已解决",
    "deferred": "转待验证",
    "skipped": "暂不处理",
    "duplicate": "并入其他问题",
}
THREAD = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass
class ReviewDiscussion:
    status: str
    revision: str = ""
    draft: str = ""
    trade_date: str = ""
    source: str = ""
    thread: str = ""
    questions: list[dict] = field(default_factory=list)
    decisions: list[dict] = field(default_factory=list)
    current: str | None = None
    next_question: str | None = None
    omissions: list[str] = field(default_factory=list)
    stage_end: dict | None = None
    events: list[dict] = field(default_factory=list, repr=False)


def _require(valid: bool) -> None:
    if not valid:
        raise ValueError("Invalid discussion")


def _text(value: object, *, optional: bool = False) -> None:
    _require(isinstance(value, str) and "\x00" not in value and (optional or bool(value.strip())))
    value.encode("utf-8")


def _priority(value: object) -> None:
    _require(type(value) is int and value > 0)


def _add(index: dict, question: dict, thread: str) -> None:
    _require(isinstance(question, dict) and question.keys() == {"id", "section", "title", "priority"})
    key = question["id"]
    _require(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,36}", key) and key not in index)
    _require(question["section"] in SECTION_TITLES)
    _text(question["title"])
    _priority(question["priority"])
    index[key] = dict(question, minutes=[], thread=thread, pending=None, disposition=None, disposition_reason="")


def _active(item: dict) -> bool:
    return item["disposition"] is None


def _needs_work(item: dict) -> bool:
    return _active(item) and (not item["minutes"] or item["pending"])


def _omissions(index: dict) -> list[str]:
    return [key for key, item in index.items() if _needs_work(item)]


def _next_question(index: dict, current: str | None) -> str | None:
    if current and current in index and _needs_work(index[current]):
        return current
    for key, item in sorted(index.items(), key=lambda pair: pair[1]["priority"]):
        if _needs_work(item):
            return key
    return None


def _refresh_progress(state: ReviewDiscussion, index: dict) -> None:
    state.omissions = _omissions(index)
    state.next_question = _next_question(index, state.current)


def _replay(events: list[dict], revision: str) -> ReviewDiscussion:
    _require(isinstance(events, list) and bool(events))
    state = ReviewDiscussion("ready", revision, events=events)
    index = {}
    for pos, event in enumerate(events):
        _require(isinstance(event, dict) and event.keys() == {"thread", "change"})
        thread, change = event["thread"], event["change"]
        _require(isinstance(thread, str) and (not thread or THREAD.fullmatch(thread) is not None))
        _require(isinstance(change, dict))
        op = change["op"]
        if pos == 0:
            _require(op == "start" and change.keys() == {"op", "source", "questions"})
            _require(change["source"] in TRADE_SOURCES and isinstance(change["questions"], list))
            state.source, state.thread = change["source"], thread
            for question in change["questions"]:
                _add(index, question, thread)
        elif op == "add":
            _require(change.keys() == {"op", "question"})
            _add(index, change["question"], thread or state.thread)
            state.stage_end = None
        elif op == "focus":
            _require(change.keys() == {"op", "id"})
            key = change["id"]
            _require(key is None or (isinstance(key, str) and key in index and _needs_work(index[key])))
            state.current = key
            state.stage_end = None
        elif op == "source":
            _require(change.keys() == {"op", "source"} and change["source"] in TRADE_SOURCES)
            state.source = change["source"]
            # Restoring the source alone cannot revalidate an earlier conclusion.
            if state.source != "checked":
                for item in index.values():
                    if item["section"] == "trades" and item["minutes"]:
                        item["pending"] = True
            state.stage_end = None
        elif op == "confirm":
            _require(change.keys() == {"op", "target", "decision"} and change["target"] in DECISIONS)
            _text(change["decision"])
            state.decisions.append(change)
            state.stage_end = None
        elif op == "priority":
            _require(change.keys() == {"op", "id", "priority"})
            _priority(change["priority"])
            index[change["id"]]["priority"] = change["priority"]
            state.stage_end = None
        elif op == "minute":
            _require(change.keys() == {"op", "id", "section", "summary", "disagreement", "pending"})
            item = index[change["id"]]
            _require(item["section"] == change["section"] and type(change["pending"]) is bool)
            _text(change["summary"])
            _text(change["disagreement"], optional=True)
            if item["section"] == "trades" and state.source != "checked":
                _require(change["pending"])
            _require(not item["minutes"] or item["minutes"][-1] != change)
            item["minutes"].append(change)
            item["pending"] = change["pending"]
            item["thread"] = thread or item["thread"]
            state.current = _next_question(index, change["id"])
            state.stage_end = None
        elif op == "resolve":
            _require(change.keys() == {"op", "id", "status", "reason"})
            key, disposition = change["id"], change["status"]
            _require(key in index and disposition in DISPOSITIONS)
            _text(change["reason"])
            index[key]["disposition"] = disposition
            index[key]["disposition_reason"] = change["reason"]
            if state.current == key:
                state.current = None
            state.stage_end = None
        elif op == "stage_end":
            _require(change.keys() == {"op", "omissions", "next", "can_switch"})
            expected_omissions = _omissions(index)
            expected_next = _next_question(index, state.current)
            _require(change["omissions"] == expected_omissions)
            _require(change["next"] == expected_next)
            _require(type(change["can_switch"]) is bool
                     and change["can_switch"] == (not expected_omissions))
            state.current = None
            state.stage_end = dict(omissions=expected_omissions, next=expected_next,
                                   can_switch=change["can_switch"])
        else:
            raise ValueError("Unknown change")
    state.questions = sorted(index.values(), key=lambda q: q["priority"])
    _refresh_progress(state, index)
    if state.stage_end:
        state.next_question = state.stage_end["next"]
    return state


def load_review_discussion(day: str, report: ReviewReport | None = None, *,
                           data_dir: Path | None = None) -> ReviewDiscussion:
    """A missing sidecar can be initialized. A stale or unreadable one cannot."""
    if not _valid_date(day) or (report is not None and (
            report.status != "ready" or not report.revision or report.trade_date != day)):
        return ReviewDiscussion("invalid")
    try:
        root = data_dir if data_dir is not None else load_local_config().data_dir
        raw = _read_local_file(root, day, discussion=True)
        _require(len(raw) <= DISCUSSION_LIMIT)
        if report is None:
            # The landing page needs no report read until a discussion exists.
            report = load_review_report(day, data_dir=root)
        _require(report.status == "ready")
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
        _require(isinstance(doc, dict) and doc.keys() == {"schema_version", "trade_date", "draft", "events"})
        _require(type(doc["schema_version"]) is int and doc["schema_version"] == 1)
        if doc["trade_date"] != day or doc["draft"] != report.revision:
            return ReviewDiscussion("stale")
        state = _replay(doc["events"], sha256(raw).hexdigest())
        state.draft = report.revision
        state.trade_date = day
        return state
    except FileNotFoundError:
        draft = report.revision if report else ""
        return ReviewDiscussion("missing", revision=draft, draft=draft, trade_date=day)
    except OSError:
        return ReviewDiscussion("unreadable")
    except (KeyError, ValueError, TypeError, RecursionError):
        return ReviewDiscussion("invalid")


def append_change(day: str, draft: str, state: ReviewDiscussion, change: dict, *,
                  thread: str, by_user: bool = False) -> bytes:
    """Validate the full next version before touching disk. Confirmation is an isolated action."""
    _require(state.status in ("missing", "ready") and isinstance(change, dict))
    _require(_valid_date(day) and state.trade_date == day and bool(draft) and state.draft == draft)
    _require((change.get("op") == "confirm") == by_user)
    events = [*state.events, {"thread": thread, "change": change}]
    _replay(events, "")
    doc = dict(schema_version=1, trade_date=day, draft=draft, events=events)
    raw = json.dumps(doc, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    _require(len(raw) <= DISCUSSION_LIMIT)
    return raw
