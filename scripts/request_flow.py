"""Pure rules for local requests. Revalidate the history before adding any event."""
import re


SOURCES = ("product", "review", "sync", "engineer")
PLANNERS = ("product", "engineer")
KINDS = ("BUG", "FEATURE", "ENHANCEMENT", "DATA", "RESEARCH", "TECH")
PRIORITIES = ("P0", "P1", "P2", "P3")
BLOCKING = ("none", "partial", "full")
CHOICES = {"kind": KINDS, "priority": PRIORITIES, "blocking": BLOCKING}
FIELDS = (*CHOICES, "steps", "expected", "criteria")
REPLIES = ("active", "deferred", "verify", "done")
FROM = {
    "proposed": {"pending", "proposed", "ready", "deferred", "duplicate"},
    "ready": {"proposed"},
    "active": {"ready", "verify", "returned"},
    "verify": {"active"},
    "accepted": {"verify"},
    "returned": {"verify"},
    "done": {"verify", "accepted"},
    "deferred": {"pending", "proposed", "ready", "active", "verify", "returned"},
    "duplicate": {"pending", "proposed", "deferred"},
}


class Invalid(ValueError):
    """Messages contain only public field names, never request data."""


def check(condition, message):
    if not condition:
        raise Invalid(message)


def text_fields(obj, *fields):
    check(isinstance(obj, dict) and all(isinstance(obj.get(k), str) and obj[k].strip()
                                      for k in fields), "missing text or blank field")


def valid_id(key):
    return isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key) is not None


def validate_details(values, *, complete):
    for field in FIELDS:
        value = values.get(field)
        check(isinstance(value, str), f"invalid {field}")
        if field in CHOICES and (complete or value):
            check(value in CHOICES[field], f"missing or unknown {field}")
    if complete:
        text_fields(values, "target", "expected", "criteria")
        if values["kind"] == "BUG":
            text_fields(values, "steps")
        links = values.get("related")
        check(isinstance(links, list) and all(map(valid_id, links)), "invalid related id")


def intake(args, key, actor, created):
    text_fields(vars(args), "summary")
    details = {f: getattr(args, f) or "" for f in FIELDS}
    return dict(version=2, id=key, role=args.role, proposer=actor, summary=args.summary,
                created=created, **details)


def event(args, row, actor, updated):
    stage = {"triage": "proposed", "confirm": "ready", "duplicate": "duplicate"}.get(
        args.command, getattr(args, "status", None))
    entry = dict(status=stage, role=getattr(args, "role", "engineer"), actor=actor,
                 note=args.note, updated=updated, by_user=args.by_user)
    if getattr(args, "delegate_review", False):
        entry["delegate_review"] = True
    if getattr(args, "manual", False):
        entry["manual"] = True
    # Supplied by the guarded controller, never by reply CLI.
    for field in ("candidate", "review", "validation"):
        if getattr(args, field, None) is not None:
            entry[field] = getattr(args, field)
    if stage == "proposed":
        # An edit starts from the last proposal, not the original suggestion.
        old = row["plan"]
        plan = {f: getattr(args, f) if getattr(args, f) is not None else old[f]
                for f in (*FIELDS, "target")}
        plan["related"] = old["related"] if args.related is None else list(dict.fromkeys(args.related))
        entry["plan"] = plan
    if stage == "duplicate":
        entry["duplicate_of"] = args.primary
    return entry


def delegation(previous, entry):
    """Only a current, explicitly confirmed proposal can delegate sign-off."""
    if entry["status"] == "ready":
        return entry.get("delegate_review") is True
    if entry.get("manual") or entry["status"] in ("proposed", "deferred", "returned", "accepted", "done"):
        return False
    return previous


def delegated(journal):
    allowed = False
    for entry in journal["events"]:
        allowed = delegation(allowed, entry)
    return allowed


def test_summary(stamp):
    if "plan" in stamp:
        plan = stamp["plan"]
        source = f", reused preview {stamp['reusedFrom']}" if stamp["reusedFrom"] else ""
        return (f"pytest {plan['risk']} {plan['suite']} {stamp['passed']} passed, 0 warnings "
                f"(run {stamp['runId']}{source})")
    return f"pytest {stamp['passed']} passed, 0 warnings (run {stamp['runId']})"


def _validation_fields(stamp):
    legacy = {"runId", "candidate", "passed", "elapsedMs"}
    if set(stamp) == legacy:
        return True
    if set(stamp) != legacy | {"plan", "reusedFrom", "verifiedState"}:
        return False
    plan, reused, state = stamp["plan"], stamp["reusedFrom"], stamp["verifiedState"]
    if not isinstance(plan, dict) or set(plan) != {"risk", "reason", "suite", "tests", "frontend"}:
        return False
    tests = plan["tests"]
    if not (type(plan["frontend"]) is bool and isinstance(tests, list)
            and all(isinstance(p, str) and re.fullmatch(r"tests/test_[A-Za-z0-9_]+\.py", p) for p in tests)
            and tests == sorted(set(tests)) and isinstance(plan["reason"], str)
            and re.fullmatch("[a-z_]+", plan["reason"])
            and (state is None or isinstance(state, str) and re.fullmatch("[0-9a-f]{64}", state))):
        return False
    if plan["suite"] == "full":
        return plan["risk"] == "L3" and not tests and reused is None
    return (plan["suite"] == "targeted" and plan["risk"] in ("L0", "L1", "L2") and bool(tests)
            and (reused is None or valid_id(reused) and reused != stamp["runId"]))


def replay(item, journal):
    """Produce the current view without touching the immutable request or the journal."""
    text_fields(item, "role", "summary", "created")
    check(item["role"] in SOURCES and item.get("version") in (1, 2), "invalid request")
    if item["version"] == 2:
        text_fields(item, "proposer")
        validate_details(item, complete=False)
    else:
        check(not any(field in item for field in FIELDS), "mixed request versions")
    plan = {f: item.get(f, "") for f in FIELDS}
    plan.update(target="", related=[])
    receipt = {"status": "pending"}
    old = journal["legacy"]
    if old is not None:
        text_fields(old, "status", "note", "owner", "updated")
        check(item["version"] == 1 and old.get("version") == 1 and old.get("id") == item["id"]
              and old["status"] in ("active", "deferred", "done"), "invalid legacy receipt")
        receipt = {**old, "legacy": True}
    history = journal["events"]
    check(isinstance(history, list), "invalid history")
    allowed = False
    for entry in history:
        text_fields(entry, "status", "role", "actor", "updated", "note")
        previous, stage = receipt["status"], entry["status"]
        if receipt.get("legacy") and previous == "active":
            previous = "deferred"
        check(previous in FROM.get(stage, ()), "invalid stage transition")
        roles = ("engineer",) if stage in REPLIES else PLANNERS
        if stage in ("accepted", "returned"):
            roles = ("product",)
        check(entry["role"] in roles, "role cannot change this stage")
        if "delegate_review" in entry:
            check(stage == "ready" and entry["role"] == "engineer"
                  and entry["delegate_review"] is True, "invalid review delegation")
        if "manual" in entry:
            check(stage == "verify" and entry["manual"] is True, "invalid manual verdict flag")
        if "candidate" in entry:
            check(stage == "verify" and isinstance(entry["candidate"], str)
                  and re.fullmatch("[0-9a-f]{64}", entry["candidate"]), "invalid candidate")
        if "validation" in entry:
            stamp = entry["validation"]
            check(stage == "verify" and isinstance(stamp, dict)
                  and _validation_fields(stamp)
                  and valid_id(stamp["runId"]) and "candidate" in entry
                  and stamp["candidate"] == entry["candidate"]
                  and type(stamp["passed"]) is int and stamp["passed"] > 0
                  and type(stamp["elapsedMs"]) is int and stamp["elapsedMs"] >= 0,
                  "invalid validation evidence")
        if "review" in entry:
            review = entry["review"]
            check(allowed and stage == "done" and previous == "verify", "review not delegated")
            text_fields(review, "candidate", "reviewer", "evidence", "tests")
            check(review.get("review_result") == review.get("test_result") == "passed",
                  "independent review and tests must both pass")
            check(set(review) == {"candidate", "reviewer", "evidence", "tests", "review_result", "test_result"}
                  and review["candidate"] == receipt.get("candidate"), "review candidate changed")
            if "validation" in receipt:
                check(review["tests"] == test_summary(receipt["validation"]), "test evidence changed")
        decision = stage in ("ready", "accepted", "returned") or (
            stage == "done" and previous == "verify" and "review" not in entry)
        check(entry.get("by_user") is decision, "use --by-user only for an explicit user decision")
        allowed = delegation(allowed, entry)
        if stage == "proposed":
            plan = entry.get("plan")
            check(isinstance(plan, dict), "invalid proposal")
            validate_details(plan, complete=True)
            check(item["id"] not in plan["related"], "self reference")
            check(entry["role"] == "product" or plan["kind"] in ("BUG", "DATA", "TECH"),
                  "product review required")
        elif stage == "ready":
            check(plan["target"].strip().lower() != "backlog", "choose a target before confirming")
        elif stage == "duplicate":
            key = entry.get("duplicate_of")
            check(valid_id(key) and key != item["id"], "invalid primary")
        receipt = entry
    return {**item, "plan": plan, "receipt": receipt}
