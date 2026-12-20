"""Opening snapshot, advisory previews and independently computed delivery scope."""

from __future__ import annotations

import json
import re
import subprocess
import time
import uuid
from argparse import Namespace

from scripts import agent_coordination as desk
from scripts import harness_test_evidence as evidence
from scripts import harness_test_plan as plans
from scripts import harness_review as review
from scripts import harness_validation as validation
from scripts import harness_worktrees as trees


def prepare(args, binding, save_reserved):
    """Re-plan only a checked ready request. Carry existing changes, not all previous grants."""
    pending = binding.get("pendingPlan")
    if pending:
        paths, manifest = pending["paths"], pending["manifest"]
    else:
        snapshot = review.candidate(args.expect, include_paths=True)
        paths = sorted({*args.paths, *snapshot["paths"], desk.NOTES["engineer"]})
        manifest = snapshot["manifest"]
    cfg = desk.write_config()
    desk.check_paths("engineer", paths, cfg)
    with desk.exclusive():
        state = desk.owner(args)
        row, _ = desk.request_view(args.id)
        desk.require(row["ticket"] == binding["ticket"] == args.ticket and row["receipt"]["status"] == "ready",
                     "ready ticket changed")
        plan = Namespace(command="plan", expect=args.expect, task="harness " + args.id, paths=paths)
        baseline = {k: state[k] for k in ("branch", "head")}
        if pending:
            desk.require(pending["baseline"] == baseline, "reserved Git baseline changed")
        elif binding.get("teamRequired") or binding.get("reviewFirst"):
            # Persist the stricter requirements before the registration can change.
            # This is already inside the desk lock, so use the lock-free writer.
            binding["pendingPlan"] = dict(paths=paths, manifest=manifest, baseline=baseline)
            save_reserved(binding)
        if args.expect == manifest["registration"]:
            args.expect = desk.register(plan)["revision"]
            new_state = desk.current(args)
            desk.require(all(new_state[k] == v for k, v in baseline.items()), "Git baseline changed")
        else:
            desk.require(pending and state["action"] == "plan" and state["task"] == plan.task
                         and state["paths"] == paths, "reserved registration changed")
    desk.run(Namespace(command="check", expect=args.expect, role="engineer", paths=paths))
    binding.pop("pendingPlan", None)
    opening = dict(manifest, task=binding["taskId"], registration=args.expect)
    if manifest["files"] and not manifest["index"]:
        public = desk.digest(desk.encode(trees.public_files()))
        env = evidence.approved_opening(manifest, public, validation.progress())
        if env:
            opening["approvedEnvironment"] = env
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


def delivery_plan(snapshot, delta, binding, *, force=False, team=False):
    files = trees.public_files()
    public = desk.digest(desk.encode(files))
    desk.require(snapshot.get("public", public) == public, "reviewed sources changed")
    env = evidence.environment()
    trusted = bool(env and binding.get("opening", {}).get("approvedEnvironment") == env)
    plan = plans.required(snapshot, delta, files, force=force, team=team, trusted_opening=trusted)
    if not env:
        plan = plans.full("unknown_environment", plan["frontend"])
    snapshot.update(public=public, environment=env, plan=plan)
    return plan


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
    """A review packet and its tests must refer to the same audited snapshot."""
    result = _run_preview(args, snapshot, delta)
    if args.for_review:
        result.update(delta, changedCount=snapshot["changedCount"])
        if result["result"] == "previewed":
            result["next"] = "independent_review"
    return result


def _run_preview(args, snapshot, delta):
    focus = sorted(set(args.focus or ()))
    paths = delta["paths"] or (snapshot["paths"] if args.refresh else [])
    desk.require(set(focus) <= set(paths), "focus outside changed files")
    if not args.refresh and not paths and delta["scope"] != "workspace":
        return dict(result="unchanged", requestId=args.id, ticket=args.ticket, candidate=snapshot["candidate"],
                    suite="none", tests=(), passed=0, submitted=False, next="continue_in_session")
    history_changed = delta.get("requiresHistoryReview", False)
    files = trees.public_files()
    public = desk.digest(desk.encode(files))
    plan = plans.full("uncertain_baseline") if history_changed else plans.select(paths, files)
    tests = tuple(plan["tests"])
    if not history_changed and (focus or plan["reason"] in ("critical", "uncovered_module", "missing_test")):
        # Fast developer feedback only. The delivery plan never consults --focus.
        tests = select_tests(focus or paths)
    env = evidence.environment()
    run_id = uuid.uuid4().hex
    folder = desk.file("preview-" + run_id)
    desk.check_location(folder, desk.write_config())
    folder.mkdir()
    start = time.monotonic()
    evidence.clear()
    try:
        if not tests and args.jobs > 1:
            from scripts import harness_parallel
            passed = harness_parallel.run(folder, args.jobs, dict(snapshot, public=public))
        else:
            passed = validation.run_tests(folder, tests)
    except (OSError, ValueError, desk.Denied, subprocess.SubprocessError):
        raise desk.Denied(f"preview failed, inspect local run {run_id}") from None
    current = review.candidate(args.expect, snapshot["manifest"]["task"])
    desk.require(current["candidate"] == snapshot["candidate"], "candidate changed during preview")
    desk.require(public == desk.digest(desk.encode(trees.public_files())), "source changed during preview")
    desk.require(desk.request_view(args.id)[0]["ticket"] == args.ticket, "ticket changed during preview")
    desk.require(type(passed) is int and passed > 0, "missing preview evidence")
    stamp = dict(taskId=snapshot["manifest"]["task"], requestId=args.id, revision=args.expect,
                 ticket=args.ticket, runId=run_id, candidate=current["candidate"], passed=passed, public=public)
    desk.save(f"preview-{run_id}/receipt.json", desk.encode(stamp))
    if tests and list(tests) == plan["tests"] and env and env == evidence.environment():
        evidence.remember(stamp, plan, env)
    return dict(result="previewed", requestId=args.id, ticket=args.ticket, candidate=current["candidate"],
                runId=run_id, passed=passed, elapsedMs=int((time.monotonic() - start) * 1000),
                suite="targeted" if tests else "full", tests=tests, submitted=False,
                risk=plan["risk"], reason="focus" if focus else plan["reason"],
                requiresHistoryReview=history_changed, next="continue_in_session")


def check_review(args, snapshot):
    """Link a successful preview and the parent's independent review record to these exact bytes."""
    run = args.preview_run
    desk.require(desk.flow.valid_id(run or "") and args.candidate == snapshot["candidate"]
                 and args.review_result == "passed" and (args.reviewer or "").strip()
                 and (args.evidence or "").strip(), "preview and independent review required for current candidate")
    try:
        raw = desk.file(f"preview-{run}/receipt.json").read_bytes()
        stamp = json.loads(raw)
    except (OSError, ValueError):
        raise desk.Denied("missing preview receipt") from None
    public = desk.digest(desk.encode(trees.public_files()))
    desk.require(isinstance(stamp, dict) and type(stamp.get("passed")) is int and stamp["passed"] > 0
                 and raw == desk.encode(dict(taskId=snapshot["manifest"]["task"], requestId=args.id,
                     revision=args.expect, ticket=args.ticket, runId=run, candidate=args.candidate,
                     passed=stamp["passed"], public=public)), "preview receipt changed")
    snapshot["public"] = public
    snapshot["previewReceipt"] = stamp
    return dict(preview=run, reviewer=args.reviewer.strip(), evidence=args.evidence.strip(),
                candidate=args.candidate)
