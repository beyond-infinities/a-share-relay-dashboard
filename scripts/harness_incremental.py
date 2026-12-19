"""Opening snapshot and advisory review/test scope. Never supply acceptance evidence."""

from __future__ import annotations

import json
import re
import subprocess
import time
import uuid
from argparse import Namespace

from scripts import agent_coordination as desk
from scripts import harness_review as review
from scripts import harness_validation as validation


def prepare(args, binding):
    """Re-plan only a checked ready request. Carry existing changes, not all previous grants."""
    snapshot = review.candidate(args.expect, include_paths=True)
    paths = sorted({*args.paths, *snapshot["paths"], desk.NOTES["engineer"]})
    cfg = desk.write_config()
    desk.check_paths("engineer", paths, cfg)
    with desk.exclusive():
        state = desk.owner(args)
        row, _ = desk.request_view(args.id)
        desk.require(row["ticket"] == args.ticket and row["receipt"]["status"] == "ready",
                     "ready ticket changed")
        plan = Namespace(command="plan", expect=args.expect, task="harness " + args.id, paths=paths)
        args.expect = desk.register(plan)["revision"]
        new_state = desk.current(args)
        desk.require(all(state[k] == new_state[k] for k in ("branch", "head")), "Git baseline changed")
    # A crash from here on can resume via overview and start with the new revision.
    desk.run(Namespace(command="check", expect=args.expect, role="engineer", paths=paths))
    opening = dict(snapshot["manifest"], task=binding["taskId"], registration=args.expect)
    binding.update(opening=opening, openingCandidate=desk.digest(desk.encode(opening)))


def _baseline(binding, journal):
    if binding.get("previousTaskId"):
        history = iter(reversed(journal["events"]))
        next((e for e in history if e["status"] == "active"), None)
        previous = next((e for e in history if e["status"] == "verify"), None)
        if previous and (stamp := previous.get("validation")):
            raw = desk.file(f"validation-{stamp['runId']}/manifest.json").read_bytes()
            if desk.digest(raw) == stamp["candidate"]:
                manifest = json.loads(raw)
                if manifest["task"] == binding["previousTaskId"]:
                    return "previous_verify", stamp["candidate"], manifest
    elif binding.get("opening"):
        raw = desk.encode(binding["opening"])
        if (desk.digest(raw) == binding.get("openingCandidate")
                and binding["opening"]["task"] == binding["taskId"]):
            return "opening", binding["openingCandidate"], binding["opening"]
    return "workspace", None, None


def impact(snapshot, binding, journal):
    """A missing baseline or a changed index widens review. Include reverted paths."""
    result = dict(candidate=snapshot["candidate"], scope="workspace", paths=snapshot["paths"])
    try:
        basis, identity, old = _baseline(binding, journal)
        if not old:
            return result
        if old["registration"] != snapshot["manifest"]["registration"]:
            # A commit can make both the old and new dirty-file lists empty.
            return dict(result, requiresHistoryReview=True)
        before = {row[0]: row[1:] for row in old["files"]}
        after = {row[0]: row[1:] for row in snapshot["manifest"]["files"]}
        names = before.keys() | after.keys()
        allowed = set(desk.status()["state"]["paths"]) - {desk.NOTES["engineer"]}
        if not names <= allowed:
            return result
        if old["index"] != snapshot["manifest"]["index"]:
            return dict(result, paths=sorted(names))
        paths = sorted(p for p in names if before.get(p) != after.get(p))
        return dict(result, scope=basis, baseCandidate=identity, paths=paths)
    except (ValueError, TypeError, KeyError, IndexError, OSError, desk.Denied):
        return result


def select_tests(paths):
    """Return trusted project test paths. An empty tuple requests the complete suite."""
    chosen = set()
    for path in paths:
        if path.startswith("tests/test_") and path.endswith(".py"):
            chosen.add(path)
        elif path.startswith(("scripts/harness_", "scripts/agent_coordination.", "scripts/request_flow.")):
            chosen.update(("tests/test_agent_coordination.py", "tests/test_inbox_events.py"))
            chosen.update("tests/" + p.name for p in desk.local_path("tests").glob("test_harness_*.py"))
        elif path.endswith(".md"):
            chosen.add("tests/test_contracts.py")
        elif path.startswith(("src/", "ui/", "scripts/")) and path.endswith(".py"):
            chosen.add("tests/test_" + path.rsplit("/", 1)[-1])
        else:
            return ()
    if not all(re.fullmatch(r"tests/test_[A-Za-z0-9_]+\.py", name) and desk.local_path(name).is_file()
               for name in chosen):
        return ()
    return tuple(sorted(chosen))


def preview(args, snapshot, delta):
    focus = sorted(set(args.focus or ()))
    desk.require(set(focus) <= set(delta["paths"]), "focus outside changed files")
    if not delta["paths"] and delta["scope"] != "workspace":
        return dict(result="unchanged", requestId=args.id, ticket=args.ticket, candidate=snapshot["candidate"],
                    suite="none", tests=(), passed=0, submitted=False, next="continue_in_session")
    history_changed = delta.get("requiresHistoryReview", False)
    tests = () if history_changed else select_tests(focus or delta["paths"])
    run_id = uuid.uuid4().hex
    folder = desk.file("preview-" + run_id)
    desk.check_location(folder, desk.write_config())
    folder.mkdir()
    start = time.monotonic()
    try:
        passed = validation.run_tests(folder, tests)
    except (OSError, ValueError, desk.Denied, subprocess.SubprocessError):
        raise desk.Denied(f"preview failed, inspect local run {run_id}") from None
    current = review.candidate(args.expect, snapshot["manifest"]["task"])
    desk.require(current["candidate"] == snapshot["candidate"], "candidate changed during preview")
    desk.require(desk.request_view(args.id)[0]["ticket"] == args.ticket, "ticket changed during preview")
    return dict(result="previewed", requestId=args.id, ticket=args.ticket, candidate=current["candidate"],
                runId=run_id, passed=passed, elapsedMs=int((time.monotonic() - start) * 1000),
                suite="targeted" if tests else "full", tests=tests, submitted=False,
                requiresHistoryReview=history_changed, next="continue_in_session")
