"""Single-session terminal events, observable without waking a model at every stage."""

from __future__ import annotations

import re
import subprocess
import time
import uuid

from scripts import agent_coordination as desk


# The CLI returns one event inline. A reconnecting caller can wait for a new event ID.
OUTCOMES = {
    "previewed": ("completed", "continue_in_session"),
    "review_ready": ("completed", "independent_review"),
    "unchanged": ("completed", "continue_in_session"),
    "independent_review": ("completed", "independent_review"),
    "user_verdict": ("decision", "user_verdict"),
    "closed": ("completed", "select_ready_request"),
    "failed": ("failed", "inspect_receipt"),
}


def _name(key):
    desk.require(desk.flow.valid_id(key), "invalid request id")
    return key + ".signal.json"


def emit(args, outcome, ticket):
    event_id = uuid.uuid4().hex
    name = _name(args.id)
    data = dict(requestId=args.id, eventId=event_id, revision=args.expect, ticket=ticket, outcome=outcome)
    with desk.exclusive():
        desk.owner(args)
        desk.check_location(desk.file(name), desk.write_config())
        desk.require(desk.request_view(args.id)[0]["ticket"] == ticket, "event receipt changed")
        desk.save(name, desk.encode(data))
    return event_id


def dispatch(args, operation):
    """The operation owns its receipt. Failure to save a hint cannot undo a receipt."""
    try:
        result = operation(args)
    except (desk.Denied, OSError, ValueError, TypeError, KeyError, RecursionError, subprocess.SubprocessError):
        if args.command not in ("preview", "validate"):
            raise
        try:
            emit(args, "failed", args.ticket)
        except (desk.Denied, OSError, ValueError, subprocess.SubprocessError):
            pass
        raise
    outcome = result["result"]
    if outcome == "verified":
        outcome = result["next"]
    if outcome == "previewed" and result["next"] == "independent_review":
        outcome = "review_ready"
    if outcome in OUTCOMES:
        try:
            result["eventId"] = emit(args, outcome, result["ticket"])
            result["event"] = OUTCOMES[outcome][0]
        except (desk.Denied, OSError, ValueError, subprocess.SubprocessError):
            result["event"] = "unavailable"
    return result


def _latest(key):
    try:
        raw = desk.file(_name(key)).read_bytes()
    except FileNotFoundError:
        return None
    obj = desk.parse(raw, ("requestId", "eventId", "revision", "ticket", "outcome"))
    desk.require(set(obj) == {"version", "requestId", "eventId", "revision", "ticket", "outcome"}
                 and raw == desk.encode(obj) and obj["requestId"] == key
                 and desk.flow.valid_id(obj["eventId"]) and obj["outcome"] in OUTCOMES
                 and all(re.fullmatch("[0-9a-f]{64}", obj[k]) for k in ("revision", "ticket")),
                 "invalid local event")
    return obj


def receive(args):
    """Bounded local wait. No controller lock, Git calls in the loop or background service."""
    desk.require(0 <= args.wait <= 1800 and (args.after is None or desk.flow.valid_id(args.after)),
                 "invalid event cursor or wait")
    desk.owner(args)
    deadline = time.monotonic() + args.wait
    while True:
        obj = _latest(args.id)
        if obj and obj["eventId"] != args.after:
            desk.owner(args)
            row, history = desk.request_view(args.id)
            stage = row["receipt"]["status"]
            expected = {"active": {"previewed", "review_ready", "unchanged", "failed"}, "done": {"closed"},
                        "verify": {"independent_review" if desk.flow.delegated(history) else "user_verdict"}}
            if (obj["revision"] != args.expect or row["ticket"] != obj["ticket"]
                    or obj["outcome"] not in expected.get(stage, set())):
                return dict(event="stale", eventId=obj["eventId"], next="inspect_receipt")
            event, action = OUTCOMES[obj["outcome"]]
            return dict(event=event, eventId=obj["eventId"], next=action, requestId=args.id, ticket=obj["ticket"])
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"event": "timeout" if args.wait else "none"}
        time.sleep(min(remaining, 0.5))
