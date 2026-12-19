"""Single-session engineering controller for the local request harness.

The controller keeps product validation, engineering execution and status
inspection in one authorized session.  It does not start a second model or a
background process.  A read-only reviewer can inspect the resulting working
tree after ``verify``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from scripts import agent_coordination as desk


BINDING_FILE = "harness-controller.json"
MODE_IN_SESSION = "in_session"
RESULT_STARTED = "started"
RESULT_ALREADY_STARTED = "already_started"
RESULT_VERIFIED = "verified"
RESULT_ALREADY_VERIFIED = "already_verified"
RESULT_RECOVERED = "recovered"
PHASES = ("reserved", "active", "verify")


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
    desk.require(re.fullmatch(r"[A-Za-z0-9._:-]+", obj["taskId"]), "invalid harness task id")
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
    args = desk.parser().parse_args(["runtime-status", "--task-id", task_id])
    return desk.run(args)


def _runtime_task(task_id: str) -> tuple[dict, dict | None]:
    ledger = desk.run(desk.parser().parse_args(["runtime-status"]))
    task = next((item for item in ledger.get("tasks", []) if item.get("taskId") == task_id), None)
    return ledger, task


def _runtime_orphans() -> list[dict]:
    ledger = desk.run(desk.parser().parse_args(["runtime-status"]))
    orphans = []
    for task in ledger.get("tasks", []):
        task_id = task.get("taskId", "")
        if not task_id.startswith("harness:"):
            continue
        request_id = task_id.removeprefix("harness:")
        try:
            row, _ = _request(request_id)
        except (desk.Denied, OSError, ValueError, KeyError):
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
    runtime = _runtime_status(binding["taskId"])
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
    runtime = _runtime_status(binding["taskId"])
    if runtime["requestState"] == "ready":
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
    if runtime["requestState"] == "active":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "request", "verify")
    if runtime["dispatchState"] == "started":
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "dispatch", "completed")
    if runtime["processState"] in ("unknown", "starting", "alive"):
        runtime = _runtime_event(runtime["revision"], binding["taskId"], "process", "exited")
    return runtime


def _reply(key: str, status: str, note: str, expect: str, ticket: str) -> dict:
    argv = ["reply", key, status, note, "--expect", expect, "--ticket", ticket]
    return desk.run(desk.parser().parse_args(argv))


def _check_scope(expect: str) -> None:
    state = desk.owner(argparse.Namespace(expect=expect, command="check"))
    args = desk.parser().parse_args(["check", "--expect", expect, "engineer", *state["paths"]])
    desk.run(args)


def _audit_scope(expect: str) -> None:
    desk.run(desk.parser().parse_args(["audit", "--expect", expect]))


def _summary(row: dict, binding: dict | None, runtime: dict | None, result: str) -> dict:
    next_step = {
        "verify": "user_verdict",
        "accepted": "close_request",
        "done": "select_ready_request",
    }.get(row["receipt"]["status"], "continue_in_session")
    return {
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


def start(args: argparse.Namespace) -> dict:
    _preflight()
    desk.require(args.mode == MODE_IN_SESSION, "only single-session mode is enabled")
    state = desk.owner(args)
    _check_scope(args.expect)
    row, _ = _request(args.id)
    existing = _load_binding()
    if existing:
        bound_row, _ = _request(existing["requestId"])
        if bound_row["receipt"]["status"] != "done":
            desk.require(existing["requestId"] == args.id, "another harness task is already bound")
            current, _ = _request(args.id)
            desk.require(current["ticket"] == args.ticket, "ticket changed, reread inbox")
            if existing["phase"] == "reserved":
                if current["receipt"]["status"] == "ready":
                    desk.require(current["ticket"] == existing["ticket"], "harness binding ticket changed")
                    _advance_start_runtime(existing, "ready")
                    active = _reply(args.id, "active", "单会话控制器已校验范围并开始执行",
                                    args.expect, current["ticket"])
                    current, _ = _request(args.id)
                    existing["ticket"] = active["ticket"]
                elif current["receipt"]["status"] == "active":
                    existing["ticket"] = current["ticket"]
                desk.require(current["receipt"]["status"] == "active", "reserved harness task cannot resume")
                runtime = _advance_start_runtime(existing, "active")
                existing["phase"] = "active"
                existing["updated"] = desk.now()
                with desk.exclusive():
                    _save_binding(existing)
                    desk.require(_load_binding() == existing, "harness controller readback failed")
                return _summary(current, existing, runtime, RESULT_RECOVERED)
            desk.require(current["ticket"] == existing["ticket"] or current["receipt"]["status"] == "verify",
                         "harness binding ticket changed")
            return _summary(current, existing, _runtime_status(existing["taskId"]), RESULT_ALREADY_STARTED)
    desk.require(row["receipt"]["status"] == "ready", "request is not ready")
    desk.require(row["ticket"] == args.ticket, "ticket changed, reread inbox")

    task_id = "harness:" + args.id
    dispatch_id = "dispatch:" + args.id
    message_id = "message:" + args.id
    thread_id = "thread:" + args.id
    binding = dict(version=1, requestId=args.id, ticket=args.ticket,
                   phase="reserved",
                   mode=MODE_IN_SESSION, taskId=task_id, dispatchId=dispatch_id,
                   messageId=message_id, threadId=thread_id, created=desk.now(),
                   owner=state["owner"])
    with desk.exclusive():
        previous = _load_binding()
        if previous:
            previous_row, _ = _request(previous["requestId"])
            desk.require(previous_row["receipt"]["status"] == "done",
                         "another harness task is already bound")
        _save_binding(binding)
        desk.require(_load_binding() == binding, "harness controller readback failed")
    _advance_start_runtime(binding, "ready")
    active = _reply(args.id, "active", "单会话控制器已校验范围并开始执行", args.expect, args.ticket)
    active_row, _ = _request(args.id)
    runtime = _advance_start_runtime(binding, "active")
    binding["ticket"] = active["ticket"]
    binding["phase"] = "active"
    binding["updated"] = desk.now()
    with desk.exclusive():
        _save_binding(binding)
        desk.require(_load_binding() == binding, "harness controller readback failed")
    return _summary(active_row, binding, runtime, RESULT_STARTED)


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


def verify(args: argparse.Namespace) -> dict:
    _preflight()
    state = desk.owner(args)
    _check_scope(args.expect)
    binding = _load_binding()
    desk.require(binding and binding["requestId"] == args.id, "harness task is not bound")
    row, _ = _request(args.id)
    if row["receipt"]["status"] == "verify":
        desk.require(row["ticket"] == args.ticket, "ticket changed, reread inbox")
        if binding["phase"] == "verify" and row["ticket"] == binding["ticket"]:
            return _summary(row, binding, _runtime_status(binding["taskId"]), RESULT_ALREADY_VERIFIED)
        desk.require(binding["phase"] in ("reserved", "active"), "verified ticket changed")
        runtime = _advance_verify_runtime(binding)
        binding["ticket"] = row["ticket"]
        binding["phase"] = "verify"
        binding["updated"] = desk.now()
        with desk.exclusive():
            _save_binding(binding)
            desk.require(_load_binding() == binding, "harness controller readback failed")
        return _summary(row, binding, runtime, RESULT_RECOVERED)
    desk.require(row["receipt"]["status"] == "active", "request is not active")
    desk.require(row["ticket"] == args.ticket, "ticket changed, reread inbox")
    note = args.note.strip()
    desk.require(note, "verification note is required")
    _audit_scope(args.expect)
    result = _reply(args.id, "verify", note, args.expect, args.ticket)
    current, _ = _request(args.id)
    runtime = _advance_verify_runtime(binding)
    binding["ticket"] = result["ticket"]
    binding["phase"] = "verify"
    binding["updated"] = desk.now()
    binding["owner"] = state["owner"]
    with desk.exclusive():
        _save_binding(binding)
        desk.require(_load_binding() == binding, "harness controller readback failed")
    return _summary(current, binding, runtime, RESULT_VERIFIED)


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = cli.add_subparsers(dest="command", required=True)
    start_cmd = sub.add_parser("start", allow_abbrev=False)
    start_cmd.add_argument("--id", required=True)
    start_cmd.add_argument("--ticket", required=True)
    start_cmd.add_argument("--expect", required=True)
    start_cmd.add_argument("--mode", choices=(MODE_IN_SESSION,), default=MODE_IN_SESSION)
    view = sub.add_parser("status", allow_abbrev=False)
    view.add_argument("--id")
    done = sub.add_parser("verify", allow_abbrev=False)
    done.add_argument("--id", required=True)
    done.add_argument("--ticket", required=True)
    done.add_argument("--expect", required=True)
    done.add_argument("--note", required=True)
    return cli


def run(args: argparse.Namespace) -> dict:
    if args.command == "start":
        return start(args)
    if args.command == "status":
        return status(args)
    if args.command == "verify":
        return verify(args)
    raise desk.Denied("unsupported harness command")


def main(argv: list[str] | None = None) -> int:
    try:
        result = run(parser().parse_args(argv))
    except (desk.Denied, OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        print(json.dumps({"error": str(exc) or "harness unavailable"}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
