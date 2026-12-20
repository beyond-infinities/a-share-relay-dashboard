"""Single-session engineering controller for the local request harness.

The parent session owns the actual edits, tests and independent review. This
CLI persists their receipts, without starting a model or background process.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import subprocess
from pathlib import Path

from scripts import agent_coordination as desk
from scripts import harness_events as events
from scripts import harness_incremental as incremental
from scripts import harness_review as review
from scripts import harness_team as team
from scripts import harness_validation as validation


BINDING_FILE = "harness-controller.json"
MODE_IN_SESSION = "in_session"
RESULT_STARTED = "started"
RESULT_ALREADY_STARTED = "already_started"
RESULT_VERIFIED = "verified"
RESULT_ALREADY_VERIFIED = "already_verified"
RESULT_RECOVERED = "recovered"
PHASES = ("reserved", "active", "verify", "done")


def _binding_path() -> Path:
    return desk.file(BINDING_FILE)


def _load_binding() -> dict | None:
    try:
        raw = _binding_path().read_bytes()
    except FileNotFoundError:
        return None
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        raise desk.Denied("invalid harness controller binding") from None
    desk.require(isinstance(obj, dict) and obj.get("version") == 1, "invalid harness controller binding")
    desk.require(raw == desk.encode(obj), "invalid harness controller binding")
    for field in ("requestId", "ticket", "mode", "phase", "taskId", "dispatchId", "messageId", "threadId"):
        desk.require(isinstance(obj.get(field), str) and obj[field], "invalid harness controller binding")
    desk.require(obj["mode"] == MODE_IN_SESSION, "unsupported harness controller mode")
    desk.require(obj["phase"] in PHASES, "invalid harness controller phase")
    key = obj["requestId"]
    suffix = obj["taskId"].removeprefix("harness:")
    desk.require(desk.flow.valid_id(key) and re.fullmatch(key + r"(:r[0-9a-f]{20})?", suffix)
                 and obj["taskId"] == "harness:" + suffix
                 and all(obj[k + "Id"] == k + ":" + suffix for k in ("dispatch", "message", "thread"))
                 and re.fullmatch("[0-9a-f]{64}", obj["ticket"]), "invalid harness task id")
    return obj


def _save_binding(record: dict) -> None:
    desk.save(BINDING_FILE, desk.encode(record))


def _preflight() -> None:
    cfg = desk.write_config()
    desk.check_location(desk.local_path(desk.LOCAL), cfg)
    desk.check_location(_binding_path(), cfg)


def _request(key: str) -> tuple[dict, dict]:
    row, journal = desk.request_view(key)
    desk.require(row["receipt"]["status"] not in ("duplicate",), "duplicate request must be resolved first")
    return row, journal


def _runtime_status(task_id: str) -> dict:
    return desk.runtime_status(task_id)


def _runtime_task(task_id: str) -> tuple[dict, dict | None]:
    ledger = desk.runtime_status()
    task = next((item for item in ledger.get("tasks", []) if item.get("taskId") == task_id), None)
    return ledger, task


def _runtime_orphans() -> list[dict]:
    ledger = desk.runtime_status()
    orphans = []
    for task in ledger.get("tasks", []):
        task_id = task.get("taskId", "")
        if not task_id.startswith("harness:"):
            continue
        request_id = task_id.split(":")[1]
        try:
            row, _ = _request(request_id)
        except (desk.Denied, OSError, ValueError, KeyError):
            orphans.append({"requestId": request_id, "taskId": task_id, "requestStage": "unknown"})
            continue
        if row["receipt"]["status"] not in ("done", "duplicate"):
            orphans.append({"requestId": request_id, "taskId": task_id,
                            "requestStage": row["receipt"]["status"],
                            "runtime": task})
    return orphans


def _runtime_event(cas: int, task_id: str, kind: str, state: str, **extra) -> dict:
    argv = ["runtime-event", "--cas", str(cas), "--task-id", task_id,
            "--kind", kind, "--state", state]
    for key, value in extra.items():
        if value is not None:
            argv.extend(["--" + key.replace("_", "-"), str(value)])
    return desk.run(desk.parser().parse_args(argv))


def _advance_start_runtime(binding: dict, request_stage: str) -> dict:
    """Complete durable start steps left by an interrupted command."""
    ledger, task = _runtime_task(binding["taskId"])
    if task is None:
        desk.run(desk.parser().parse_args([
            "runtime-create", "--cas", str(ledger["revision"]),
            "--task-id", binding["taskId"], "--request-state", "ready",
            "--dispatch-id", binding["dispatchId"], "--message-id", binding["messageId"],
            "--thread-id", binding["threadId"],
        ]))
    runtime = _runtime_for(binding)
    if request_stage == "active" and runtime["requestState"] == "ready":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "request", "active")
    if runtime["dispatchState"] == "reserved":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "dispatch", "started")
    if runtime["messageState"] == "reserved":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "message", "queued")
    if runtime["messageState"] == "queued":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "message", "delivered")
    if runtime["processState"] == "unknown":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "process", "alive",
                                 heartbeat=desk.now())
    return runtime


def _advance_verify_runtime(binding: dict) -> dict:
    runtime = _runtime_for(binding)
    desk.require(runtime["requestState"] in ("active", "verify")
                 and runtime["messageState"] == "delivered"
                 and runtime["dispatchState"] in ("started", "completed")
                 and runtime["processState"] in ("alive", "exited"), "runtime not ready for verification")
    if runtime["requestState"] == "active":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "request", "verify")
    if runtime["dispatchState"] == "started":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "dispatch", "completed")
    if runtime["processState"] in ("unknown", "starting", "alive"):
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "process", "exited")
    return runtime


def _reply(key: str, status: str, note: str, expect: str, ticket: str, **proof) -> dict:
    # Free text already passed the outer parser. Never parse a saved note as options.
    return desk.run(argparse.Namespace(command="reply", id=key, status=status, note=note,
                                       expect=expect, ticket=ticket, by_user=False, **proof))


def _check_scope(expect: str) -> None:
    state = desk.owner(argparse.Namespace(expect=expect, command="check"))
    args = desk.parser().parse_args(["check", "--expect", expect, "engineer", *state["paths"]])
    desk.run(args)


def _summary(row: dict, binding: dict | None, runtime: dict | None, result: str) -> dict:
    next_step = {
        "verify": "user_verdict",
        "returned": "rework",
        "accepted": "close_request",
        "done": "select_ready_request",
    }.get(row["receipt"]["status"], "continue_in_session")
    candidate = row["receipt"].get("candidate")
    if candidate and row["receipt"]["status"] == "verify":
        if desk.flow.delegated(_request(row["id"])[1]):
            next_step = "independent_review"
    return {
        "candidate": candidate,
        "result": result,
        "requestId": row["id"],
        "ticket": row["ticket"],
        "requestStage": row["receipt"]["status"],
        "mode": binding["mode"] if binding else None,
        "phase": binding["phase"] if binding else None,
        "taskId": binding["taskId"] if binding else None,
        "runtime": runtime,
        "next": next_step,
    }


def _persist(binding: dict, row: dict, phase: str, expect: str, *, ticket=None) -> None:
    with desk.exclusive():
        desk.owner(argparse.Namespace(expect=expect, command="check"))
        desk.require(_request(row["id"])[0]["ticket"] == row["ticket"], "ticket changed, reread inbox")
        binding.update(phase=phase, ticket=ticket or row["ticket"], updated=desk.now())
        _save_binding(binding)
        desk.require(_load_binding() == binding, "harness controller readback failed")


def _runtime_for(binding: dict) -> dict:
    runtime = _runtime_status(binding["taskId"])
    desk.require(all(runtime[k] == binding[k] for k in ("taskId", "messageId", "dispatchId", "threadId")),
                 "harness runtime mismatch")
    return runtime


def _settle(binding, row, expect):
    """The receipt is authoritative. Repair interrupted projection writes only."""
    desk.require(row["receipt"]["status"] == "done", "request is not done")
    if binding["phase"] == "reserved":
        _cancel_rework(binding, row, _request(row["id"])[1], expect)
    if binding["phase"] == "active":
        _restore_verify(binding, row, _request(row["id"])[1], expect)
    runtime = _runtime_for(binding)
    if runtime["requestState"] == "verify":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "request", "accepted")
    if runtime["requestState"] == "accepted":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "request", "done")
    desk.require(runtime["requestState"] == "done", "runtime close incomplete")
    if binding["phase"] != "done":
        _persist(binding, row, "done", expect)
    return runtime


def _reserve(row, owner, note):
    key = row["id"]
    rework = row["receipt"]["status"] in ("verify", "returned")
    suffix = key + (":r" + row["ticket"][:20] if rework else "")
    binding = dict(version=1, requestId=key, ticket=row["ticket"], phase="reserved",
                   mode=MODE_IN_SESSION, taskId="harness:" + suffix, dispatchId="dispatch:" + suffix,
                   messageId="message:" + suffix, threadId="thread:" + suffix,
                   created=desk.now(), owner=owner)
    if rework:
        binding["rework"] = note
    return binding


def start(args: argparse.Namespace, *, team_required=False) -> dict:
    state = desk.owner(args)
    if args.command != "begin":
        _check_scope(args.expect)
    row, journal = _request(args.id)
    desk.require(row["ticket"] == args.ticket, "ticket changed, reread inbox")
    stage = row["receipt"]["status"]
    existing = _load_binding()
    if existing:
        previous, _ = _request(existing["requestId"])
        if previous["receipt"]["status"] == "done":
            _settle(existing, previous, args.expect)
            existing = None
        else:
            desk.require(args.command != "begin", "use overview to resume the current task")
            desk.require(existing["requestId"] == args.id, "another harness task is already bound")
            desk.require(existing.get("owner") == state["owner"], "harness owner changed")
    if not existing:
        desk.require(not _runtime_orphans(), "unresolved harness runtime")
        queue = desk.run(desk.parser().parse_args(["inbox", "--open", "--brief"]))
        desk.require(not queue["damaged"] and not any(item["stage"] in ("active", "verify", "accepted", "returned")
                                                     for item in queue["items"]), "inspect open inbox first")
        desk.require(not desk._sequence_status().get("current"), "continue the bound sequence first")
        desk.require(stage == "ready" and args.command in ("start", "begin"), "request is not ready")
        binding = _reserve(row, state["owner"], "")
        if args.command == "begin":
            if team_required:
                binding["teamRequired"] = True
            if args.review_first:
                desk.require(desk.flow.delegated(journal), "review-first requires delegated review")
                binding["reviewFirst"] = True
            incremental.prepare(args, binding, _save_binding)
        _persist(binding, row, "reserved", args.expect)
    elif existing["phase"] == "reserved":
        binding = existing
        if "pendingPlan" in binding:
            desk.require(args.command == "start" and stage == "ready", "inspect reserved start")
            incremental.prepare(args, binding, _save_binding)
            _persist(binding, row, "reserved", args.expect)
        if "opening" in binding:
            opening = binding["opening"]
            desk.require(opening["registration"] == args.expect
                         and desk.digest(desk.encode(opening)) == binding.get("openingCandidate"),
                         "reserved registration changed")
        if stage == "active":
            _preceded_by(binding, journal)
        elif stage == "returned" and binding.get("previousTaskId") and binding["ticket"] != args.ticket:
            _preceded_by(binding, journal)
            _persist(binding, row, "reserved", args.expect)
    elif args.command == "rework":
        if stage == "returned" and existing["phase"] == "active":
            _restore_verify(existing, row, journal, args.expect)
        desk.require(stage in ("returned", "verify") and existing["phase"] == "verify"
                     and args.note.strip(), "rework requires a verified or returned request and reason")
        desk.require(_runtime_for(existing)["requestState"] == "verify", "runtime not verified")
        if stage == "returned":
            _preceded_by(existing, journal)
        else:
            desk.require(existing["ticket"] == args.ticket, "harness binding ticket changed")
        binding = _reserve(row, state["owner"], args.note.strip())
        binding["previousTaskId"] = existing["taskId"]
        if existing.get("reviewFirst"):
            binding["reviewFirst"] = True
        _persist(binding, row, "reserved", args.expect)
    else:
        desk.require(existing["ticket"] == args.ticket, "harness binding ticket changed")
        return _summary(row, existing, _runtime_for(existing), RESULT_ALREADY_STARTED)

    if stage != "active":
        allowed = ("returned", "verify") if binding.get("rework") else ("ready",)
        desk.require(stage in allowed and binding["ticket"] == args.ticket, "harness binding ticket changed")
        # A verdict can still arrive while a rework is only reserved. Do not launch
        # its runtime until the active receipt wins the ticket comparison.
        if not binding.get("rework"):
            _advance_start_runtime(binding, "ready")
        _reply(args.id, "active", binding.get("rework", "单会话控制器已校验范围并开始执行"),
               args.expect, args.ticket)
        row, journal = _request(args.id)
        _preceded_by(binding, journal)
    desk.require(row["receipt"]["status"] == "active", "reserved harness task cannot resume")
    runtime = _advance_start_runtime(binding, "active")
    desk.require(runtime["requestState"] == "active" and runtime["processState"] == "alive"
                 and runtime["dispatchState"] == "started", "runtime did not start")
    _persist(binding, row, "active", args.expect)
    if args.command == "begin":
        return dict(result=RESULT_STARTED, requestId=row["id"], ticket=row["ticket"], revision=args.expect,
                    requestStage="active", firstBatchChecked=True, next="continue_in_session")
    recovered = existing and existing is binding
    result = _summary(row, binding, runtime, RESULT_RECOVERED if recovered else RESULT_STARTED)
    if recovered:
        result["revision"] = args.expect
    return result


def status(args: argparse.Namespace) -> dict:
    _preflight()
    binding = _load_binding()
    if args.id:
        row, _ = _request(args.id)
    elif binding:
        row, _ = _request(binding["requestId"])
    else:
        orphans = _runtime_orphans()
        return {"bound": False, "orphans": orphans,
                "next": "manual_recovery" if orphans else "select_ready_request"}
    status_result = "status"
    if binding:
        desk.require(binding["requestId"] == row["id"], "harness request mismatch")
        desk.require(binding["ticket"] == row["ticket"]
                     or (binding["phase"] == "reserved" and row["receipt"]["status"] == "active")
                     or row["receipt"]["status"] in ("verify", "accepted", "returned", "done"),
                     "harness ticket changed")
        try:
            runtime = _runtime_status(binding["taskId"])
        except desk.Denied:
            runtime = None
            status_result = "manual_recovery"
    else:
        runtime = None
    result = _summary(row, binding, runtime, status_result)
    if binding and binding["phase"] == "reserved":
        result["next"] = "manual_recovery"
        if status_result == "status":
            result["result"] = "manual_recovery"
    result["bound"] = binding is not None
    return result


def _ticket_at(journal, end):
    prefix = dict(journal, events=journal["events"][:end])
    return desk.digest((journal["request_hash"] + desk.digest(desk.encode(prefix))).encode())


def _preceded_by(binding, journal):
    desk.require(_ticket_at(journal, -1) == binding["ticket"], "harness receipt lineage changed")


def _cancel_rework(binding, row, journal, expect):
    """A personal acceptance superseded a reserved rework before its active receipt."""
    previous = binding.get("previousTaskId", "")
    key = row["id"]
    desk.require(re.fullmatch("harness:" + key + r"(:r[0-9a-f]{20})?", previous)
                 and previous != binding["taskId"], "invalid prior task")
    end = -2 if row["receipt"]["status"] == "done" and journal["events"][-2]["status"] == "accepted" else -1
    desk.require(journal["events"][end - 1]["status"] == "verify"
                 and _ticket_at(journal, end) == binding["ticket"], "harness receipt lineage changed")
    suffix = previous.removeprefix("harness:")
    binding.update(taskId=previous, dispatchId="dispatch:" + suffix, messageId="message:" + suffix,
                   threadId="thread:" + suffix)
    binding.pop("previousTaskId")
    binding.pop("rework")
    desk.require(_runtime_for(binding)["requestState"] == "verify", "prior task not verified")
    _persist(binding, row, "verify", expect, ticket=binding["ticket"])


def _restore_verify(binding, row, journal, expect):
    """A verdict may arrive after the verify receipt, before its projection is durable."""
    events = journal["events"]
    index = len(events) - 2
    if row["receipt"]["status"] == "done" and events[index]["status"] == "accepted":
        index -= 1
    desk.require(index > 0 and events[index]["status"] == "verify"
                 and _ticket_at(journal, index) == binding["ticket"], "harness receipt lineage changed")
    _advance_verify_runtime(binding)
    _persist(binding, row, "verify", expect, ticket=_ticket_at(journal, index + 1))


def _current(args):
    state = desk.owner(args)
    binding = _load_binding()
    desk.require(binding and binding["requestId"] == args.id, "harness task is not bound")
    desk.require(state["owner"] == binding.get("owner"), "harness owner changed")
    row, journal = _request(args.id)
    desk.require(row["ticket"] == args.ticket, "ticket changed, reread inbox")
    return binding, row, journal


def impact(args: argparse.Namespace) -> dict:
    binding, row, journal = _current(args)
    desk.require(binding["phase"] == row["receipt"]["status"] and binding["phase"] in ("active", "verify")
                 and binding["ticket"] == args.ticket, "inspect the current binding")
    snapshot = review.candidate(args.expect, binding["taskId"], include_paths=True)
    if binding["phase"] == "verify":
        desk.require(snapshot["candidate"] == row["receipt"].get("candidate"), "candidate changed, rework")
    delta = incremental.impact(snapshot, binding, journal)
    if binding["phase"] == "active":
        delta["plan"] = incremental.delivery_plan(snapshot, delta, binding,
            team=bool(binding.get("teamRequired") or team._load(binding)))
    return delta


def validate(args: argparse.Namespace) -> dict:
    binding, row, journal = _current(args)
    desk.require(binding["phase"] == row["receipt"]["status"] == "active"
                 and args.ticket == binding["ticket"], "validation requires the bound active version")
    desk.require(_runtime_for(binding)["requestState"] == "active", "runtime not active")

    def execute(command):
        if command.command == "validate" or command.for_review:
            team.require_integrated(binding)
        snapshot = review.candidate(command.expect, binding["taskId"], include_paths=True)
        if command.command == "preview":
            return incremental.preview(command, snapshot, incremental.impact(snapshot, binding, journal))
        desk.require(command.note.strip(), "verification note is required")
        if command.finish or binding.get("reviewFirst") or any((args.preview_run, args.candidate, args.reviewer,
                                              args.evidence, args.review_result)):
            # A return or manual verdict revokes delegated closure, not permission to resubmit.
            desk.require(binding.get("reviewFirst") or desk.flow.delegated(journal)
                         or (command.finish and (command.manual or binding.get("previousTaskId"))),
                         "review-first requires delegated review")
            binding["preReview"] = incremental.check_review(args, snapshot)
            binding["reviewFirst"] = True
            _persist(binding, row, "active", args.expect)
        incremental.delivery_plan(snapshot, incremental.impact(snapshot, binding, journal), binding,
                                  force=command.full, team=bool(team._load(binding)))
        result = validation.execute(command, snapshot, verify)
        if command.finish and result["next"] == "independent_review" and not command.manual:
            # Re-enter the operation, never the CLI or its lock. Use only the
            # ticket issued by this validation and the review just checked.
            close = argparse.Namespace(**vars(command))
            close.command, close.ticket = "finish", result["ticket"]
            closed = finish(close)
            for field in ("result", "ticket", "requestStage", "next"):
                result[field] = closed[field]
        return result

    return events.dispatch(args, execute)


def verify(args: argparse.Namespace, *, validation_stamp=None) -> dict:
    binding, row, journal = _current(args)
    if row["receipt"]["status"] == "verify":
        desk.require(validation_stamp is None, "verification already received")
        if binding["phase"] == "verify" and args.ticket == binding["ticket"]:
            return _summary(row, binding, _runtime_for(binding), RESULT_ALREADY_VERIFIED)
        desk.require(binding["phase"] == "active", "verified ticket changed")
        _preceded_by(binding, journal)
        result = RESULT_RECOVERED
    else:
        desk.require(row["receipt"]["status"] == "active" and binding["phase"] == "active"
                     and row["ticket"] == binding["ticket"], "request is not the bound active version")
        team.require_integrated(binding, full=bool(validation_stamp and
                                validation_stamp.get("plan", {}).get("suite") == "full"))
        if binding.get("reviewFirst"):
            desk.require(validation_stamp and binding.get("preReview", {}).get("candidate")
                         == validation_stamp["candidate"], "reviewed validation required")
        desk.require(args.note.strip(), "verification note is required")
        desk.require(_runtime_for(binding)["requestState"] == "active", "runtime not active")
        identity = review.candidate(args.expect, binding["taskId"])["candidate"]
        if validation_stamp:
            desk.require(validation_stamp["candidate"] == identity, "candidate changed during validation")
        _reply(args.id, "verify", args.note.strip(), args.expect, args.ticket,
               candidate=identity, manual=args.manual, validation=validation_stamp)
        row, journal = _request(args.id)
        _preceded_by(binding, journal)
        result = RESULT_VERIFIED
    runtime = _advance_verify_runtime(binding)
    _persist(binding, row, "verify", args.expect)
    return _summary(row, binding, runtime, result)


def finish(args: argparse.Namespace) -> dict:
    binding, row, journal = _current(args)
    stage = row["receipt"]["status"]
    if binding["phase"] == "active" and stage == "accepted":
        _restore_verify(binding, row, journal, args.expect)
    if binding["phase"] == "reserved" and stage == "accepted":
        _cancel_rework(binding, row, journal, args.expect)
    if stage == "done":
        repeated = binding["phase"] == "done"
        runtime = _settle(binding, row, args.expect)
        return _summary(row, binding, runtime, "already_closed" if repeated else RESULT_RECOVERED)
    desk.require(binding["phase"] == "verify" and stage in ("verify", "accepted"),
                 "finish requires completed verification")
    runtime = _runtime_for(binding)
    desk.require(runtime["requestState"] == "verify" and runtime["processState"] == "exited"
                 and runtime["dispatchState"] == "completed", "runtime not verified")
    proof = None
    if stage == "verify":
        desk.require(binding["ticket"] == row["ticket"], "harness binding ticket changed")
        proof = review.checked_review(args, row, journal)
        if binding.get("reviewFirst"):
            pre = binding.get("preReview", {})
            desk.require(all(proof[k] == pre.get(k) for k in ("candidate", "reviewer", "evidence")),
                         "review differs from pre-validation record")
    else:
        desk.require(len(journal["events"]) >= 2, "missing verification history")
        _preceded_by(binding, journal)
    verified = row["receipt"] if proof else journal["events"][-2]
    # Recheck the candidate immediately before committing the receipt. An interrupted
    # close resumes from done and never reuses a review for another worktree.
    identity = review.candidate(args.expect, binding["taskId"])["candidate"]
    desk.require(not verified.get("candidate") or verified["candidate"] == identity, "candidate changed, rework")
    _reply(args.id, "done", "本轮委托独立复核通过" if proof else "已核对用户验收回执",
           args.expect, args.ticket, review=proof)
    row, _ = _request(args.id)
    return _summary(row, binding, _settle(binding, row, args.expect), "closed")


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = cli.add_subparsers(dest="command", required=True)
    sub.add_parser("overview", allow_abbrev=False).add_argument("--brief", action="store_true")
    sub.add_parser("progress", allow_abbrev=False).add_argument("--id")
    sub.add_parser("status", allow_abbrev=False).add_argument("--id")
    event = sub.add_parser("event", allow_abbrev=False)
    event.add_argument("--id", required=True)
    event.add_argument("--expect", required=True)
    event.add_argument("--after")
    event.add_argument("--wait", type=int, default=0)
    for name in ("start", "begin", "impact", "preview", "verify", "validate", "rework", "finish"):
        cmd = sub.add_parser(name, allow_abbrev=False)
        cmd.add_argument("--id", required=True)
        cmd.add_argument("--ticket", required=True)
        cmd.add_argument("--expect", required=True)
        if name == "begin":
            cmd.add_argument("--review-first", action="store_true")
            cmd.add_argument("--paths", nargs="+", required=True)
        if name in ("preview", "validate"):
            cmd.add_argument("--jobs", type=int, choices=range(1, 5), default=1)
        if name == "preview":
            cmd.add_argument("--for-review", action="store_true")
            cmd.add_argument("--refresh", action="store_true")
            cmd.add_argument("--focus", nargs="+")
        if name == "start":
            cmd.add_argument("--mode", choices=(MODE_IN_SESSION,), default=MODE_IN_SESSION)
        if name in ("verify", "rework"):
            cmd.add_argument("--note", required=True)
        if name == "validate":
            cmd.add_argument("--full", "--release", action="store_true",
                             help="require a fresh full suite, including for release checks")
            cmd.add_argument("--finish", action="store_true", help="close only with a current delegated review")
            cmd.add_argument("--preview-run")
            for key in ("candidate", "reviewer", "evidence"):
                cmd.add_argument("--" + key)
            cmd.add_argument("--review-result", choices=("passed", "blocked", "insufficient"))
            cmd.add_argument("--note", default="本地校验通过，等待验收")
        if name in ("verify", "validate"):
            cmd.add_argument("--manual", action="store_true", help="require a personal verdict on this candidate")
        if name == "finish":
            for key in ("candidate", "reviewer", "evidence", "tests"):
                cmd.add_argument("--" + key)
            cmd.add_argument("--review-result", choices=("passed", "blocked", "insufficient"))
            cmd.add_argument("--test-result", choices=("passed", "failed", "incomplete"))
    return cli


def run(args: argparse.Namespace) -> dict:
    if args.command == "overview":
        return review.overview(status, brief=args.brief)
    desk.require_primary_checkout()
    if args.command == "progress":
        _preflight()
        return validation.progress(args.id)
    if args.command == "status":
        return status(args)
    _preflight()
    if args.command == "event":
        return events.receive(args)
    desk.owner(args)
    if args.command == "impact":
        return impact(args)
    # Serialize controller commands across their smaller, independently recoverable
    # receipt/ledger transactions. Keep the desk's own short write lock non-recursive.
    with desk.exclusive("harness.lock"):
        if args.command in ("finish", "verify"):
            return events.dispatch(args, finish if args.command == "finish" else verify)
        actions = {"start": start, "begin": start, "rework": start, "validate": validate, "preview": validate}
        return actions[args.command](args)


def main(argv: list[str] | None = None) -> int:
    try:
        result = run(parser().parse_args(argv))
    except subprocess.SubprocessError:
        print(json.dumps({"error": "git check failed"}), file=sys.stderr)
        return 1
    except OSError:
        print(json.dumps({"error": "local I/O failed, inspect the current receipt"}), file=sys.stderr)
        return 1
    except (desk.Denied, ValueError, KeyError, TypeError, RecursionError) as exc:
        print(json.dumps({"error": str(exc) or "harness unavailable"}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
