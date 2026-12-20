"""Parent-only queue and worktree operations for one active harness ticket."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import subprocess
import sys
import time
import uuid

from scripts import agent_coordination as desk
from scripts import harness_checks as checks
from scripts import harness_conflicts as conflicts
from scripts import harness_handoff as handoff
from scripts import harness_queue as queue
from scripts import harness_review as review
from scripts import harness_worktrees as trees
from scripts import harness_validation as validation


def _name(binding):
    return "team-" + desk.digest(binding["taskId"].encode()) + ".json"


def _load(binding):
    try:
        raw = desk.file(_name(binding)).read_bytes()
    except FileNotFoundError:
        return None
    envelope = json.loads(raw)
    board = envelope["board"]
    desk.require(raw == desk.encode(dict(board=board, checksum=desk.digest(desk.encode(board))))
                 and board["taskId"] == binding["taskId"] and board["ticket"] == binding["ticket"],
                 "invalid or stale team record")
    desk.require(board["jobs"] and all(job["state"] in queue.STATES for job in board["jobs"])
                 and (board["phase"] != "complete" or
                      all(job["state"] == "integrated" for job in board["jobs"])),
                 "invalid team state")
    return board


def require_integrated(binding, *, full=True):
    board = _load(binding)
    desk.require(board or not binding.get("teamRequired"), "missing team plan, inspect active receipt")
    desk.require(not board or board["phase"] == "complete", "integrate pending worktrees before verification")
    desk.require(not board or full, "integrated team requires full validate")


def _guard(args, binding):
    state = desk.owner(args)
    row, _ = desk.request_view(args.id)
    desk.require(row["ticket"] == binding["ticket"] == args.ticket and row["receipt"]["status"] == "active"
                 and binding["phase"] == "active" and binding["owner"] == state["owner"], "team ticket changed")
    return state


def _save(args, binding, board):
    with desk.exclusive():
        _guard(args, binding)
        name = _name(binding)
        desk.check_location(desk.file(name), desk.write_config())
        desk.save(name, desk.encode(dict(board=board, checksum=desk.digest(desk.encode(board)))))
        desk.require(_load(binding) == board, "team state readback failed")


def _summary(board):
    result = dict(phase=board["phase"], tier=board["tier"], jobs=[
        dict(id=j["id"], state=j["state"], needs=j["needs"]) for j in board["jobs"]])
    if board["phase"] == "planned":
        result["ready"] = [j["id"] for j in queue.ready(board["jobs"])]
    if board["phase"] in ("opening", "passed", "integrating"):
        result["round"] = board["token"]
    if board["phase"] == "open":
        token = board["token"]
        result.update(round=token, returnFile=handoff.MARKER,
                      autoCheckAvailable=not board["attempts"] and not board.get("watchClaimed"))
        result["assignments"] = [
            dict(id=j["id"], directory=trees.directory(token, j["id"]).relative_to(desk.ROOT).as_posix(),
                 branch=trees.branch(token, j["id"]), paths=j["paths"])
            for j in board["jobs"] if j["state"] == "open"]
        script = "scripts/harness_return.py"
        if script in board["files"] and not any(
                p.casefold() == script for job in board["jobs"] for p in job["paths"]):
            for assignment in result["assignments"]:
                assignment["returnArgs"] = ["-I", "-B", script, token, assignment["id"], *assignment["paths"]]
    if board.get("checks"):
        result["checks"] = board["checks"]
    if board.get("watchClaimed"):
        result["handoff"] = board["watchClaimed"]
    rounds = list(board.get("rounds", []))
    if board.get("checks") and board["phase"] in ("open", "passed", "integrating"):
        rounds.append(_round(board))
    if rounds:
        result["metrics"] = checks.summarize(rounds)
    return result


def _round(board):
    return {k: board[k] for k in ("token", "checks", "elapsedMs", "attempts")}


def _plan(args, binding, state, spec):
    mode = queue.route(args.tier, args.interfaces_ready)
    if mode != "worktrees":
        return dict(mode=mode, workers=0)
    desk.require(args.by_user, "explicit worktree approval required")
    jobs = queue.parse_jobs(spec, state["paths"])
    desk.check_paths("engineer", [p for j in jobs for p in j["paths"]], desk.write_config())
    board = dict(taskId=binding["taskId"], revision=args.expect, ticket=args.ticket,
                 head=state["head"], tier=args.tier, phase="planned", jobs=jobs)
    _save(args, binding, board)
    return _summary(board)


def _prepare(args, spec, controller):
    """Use one declaration for begin, plan and open. Caller owns the controller lock."""
    desk.require(queue.route(args.tier, args.interfaces_ready) == "worktrees" and args.by_user,
                 "worktree tier, agreed interfaces and explicit approval required")
    jobs = queue.declared_jobs(spec, args.paths)
    worker_paths = [p for job in jobs for p in job["paths"]]
    begin = argparse.Namespace(command="begin", expect=args.expect, id=args.id, ticket=args.ticket,
                               review_first=args.review_first, paths=[*args.paths, *worker_paths])
    opened = controller.start(begin, team_required=True)
    active = argparse.Namespace(**vars(args))
    active.expect, active.ticket = opened["revision"], opened["ticket"]
    binding = controller._load_binding()
    _plan(active, binding, _guard(active, binding), spec)
    result = _open(active, binding, _load(binding))
    return dict(opened, **result, next="assign_workers")


def _open(args, binding, board):
    desk.require(board["phase"] in ("planned", "opening"), "read team status before assigning more work")
    jobs = queue.ready(board["jobs"])
    desk.require(jobs, "no ready tasks")
    initial = review.candidate(args.expect, binding["taskId"], include_paths=True)
    files = trees.public_files()
    index = desk.digest(initial["manifest"]["index"].encode())
    if board.get("rounds"):
        desk.require(desk.digest(desk.encode(files)) == board.get("integratedFiles")
                     and index == board["index"], "integrated dependency baseline changed")
    if board["phase"] == "planned":
        # Reserve the round before creating directories. An interrupted open must
        # never silently create a second set of worktrees.
        token = uuid.uuid4().hex
        board.update(phase="opening", token=token, files=files, candidate=initial["candidate"], attempts=0,
                     index=index, checks={}, watchClaimed=None)
        _save(args, binding, board)
        trees.create(token, jobs, board["head"], files)
    else:
        token = board["token"]
        desk.require(board["candidate"] == initial["candidate"] and files == board["files"]
                     and all(trees.scan(token, j["id"], board["head"]) == files for j in jobs),
                     "interrupted assignment changed, inspect worktrees")
    desk.require(review.candidate(args.expect, binding["taskId"])["candidate"] == initial["candidate"]
                 and files == trees.public_files(), "working tree changed during assignment")
    for job in jobs:
        job["state"] = "open"
    board["phase"] = "open"
    _save(args, binding, board)
    return _summary(board)


def _scan(board, *, allow_partial=False):
    """Read actual worker contents, including untracked and ignored changes."""
    base = board["files"]
    scopes = {j["id"]: j["paths"] for j in board["jobs"] if j["state"] in ("open", "passed")}
    snapshots = {key: trees.scan(board["token"], key, board["head"]) for key in scopes}
    for job in board["jobs"]:
        if job["id"] in snapshots:
            handoff.check_snapshot(board["token"], job, snapshots[job["id"]], bool(board.get("watchClaimed")))
    # Interrupted integration separately checks every parent file against its two permitted values.
    diagnostic = conflicts.diagnose(base, base if allow_partial else trees.public_files(), snapshots, scopes)
    desk.require(diagnostic["ok"], "worktree conflicts: " + ", ".join(sorted(diagnostic["issues"])))
    return {key: {p: v for p, v in actual.items() if base.get(p) != v}
            for key, actual in snapshots.items()}


def _test_one(token, key, paths):
    root = trees.directory(token, key)
    folder = trees.folder(token) / ("test-" + uuid.uuid4().hex)
    folder.mkdir()
    tests = set()
    for path in paths:
        if path.startswith("tests/test_"):
            tests.add(path)
        elif path.endswith(".py"):
            tests.add("tests/test_" + path.rsplit("/", 1)[-1])
        elif path.endswith(".md"):
            tests.add("tests/test_contracts.py")
        else:
            tests.clear()
            break
    if not all(re.fullmatch(r"tests/test_[A-Za-z0-9_]+\.py", p) and (root / p).is_file() for p in tests):
        tests.clear()
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC", "LANG", "LC_ALL",
    }}
    env.update(ASHARE_DATA_DIR=str(folder / "data"),
               HOME=str(folder), USERPROFILE=str(folder), TMP=str(folder), TEMP=str(folder),
               PYTHONNOUSERSITE="1", COLUMNS="100")
    started = time.monotonic()
    passed = 0
    try:
        with (folder / "pytest.log").open("x+b") as log:
            subprocess.run([sys.executable, "-B", "-m", "pytest", "-v", "-p", "no:cacheprovider",
                            "--color=no", "--tb=short", "-o", "addopts=", "--basetemp=" + str(folder / "temp"),
                            *sorted(tests)], cwd=root, env=env, stdin=subprocess.DEVNULL,
                           stdout=log, stderr=subprocess.STDOUT, check=True, timeout=1800)
            log.seek(max(0, log.tell() - 4096))
            if match := validation.SUMMARY.fullmatch(log.read().strip().split(b"\n")[-1]):
                passed = int(match[1])
    except (subprocess.SubprocessError, OSError):
        pass
    return dict(passed=passed, elapsedMs=int((time.monotonic() - started) * 1000),
                suite="targeted" if tests else "full", logId=folder.name)


def _unchanged(args, binding, board):
    desk.require(review.candidate(args.expect, binding["taskId"])["candidate"] == board["candidate"]
                 and trees.public_files() == board["files"], "parent changed since assignment")


def _payload(board, changes):
    data_by_path = {}
    for key, files in changes.items():
        for name, expected in files.items():
            desk.require(desk.local_path(name).parent.is_dir(), "missing integration directory")
            data = desk.file(f"wt-{board['token']}/job-{key}/{name}").read_bytes()
            desk.require(desk.digest(data) == expected and b"\x00" not in data, "unexpected worker bytes")
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                raise desk.Denied("expected UTF-8 text") from None
            data_by_path[name] = data
    return data_by_path


def _check(args, binding, board):
    desk.require(board["phase"] == "open", "no open worktrees")
    _unchanged(args, binding, board)
    changes = _scan(board)
    _payload(board, changes)
    if args.command in ("watch", "collect"):
        board["watchClaimed"]["preflightMs"] = int((time.monotonic() - args.detected_at) * 1000)
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {key: pool.submit(_test_one, board["token"], key, files) for key, files in changes.items()}
        checks = {key: future.result() for key, future in futures.items()}
    elapsed = int((time.monotonic() - started) * 1000)
    desk.require(_scan(board) == changes, "worker changed during tests")
    _unchanged(args, binding, board)
    board["attempts"] += 1
    board.update(checks=checks, elapsedMs=elapsed)
    if all(result["passed"] > 0 for result in checks.values()):
        board.update(phase="passed", changes=changes)
        for job in board["jobs"]:
            if job["id"] in changes:
                job["state"] = "passed"
    _save(args, binding, board)
    return dict(_summary(board), elapsedMs=elapsed, attempts=board["attempts"])


def _integrate(args, binding, board):
    desk.require(board["phase"] in ("passed", "integrating"), "checks required before integration")
    desk.require(_scan(board, allow_partial=board["phase"] == "integrating") == board["changes"],
                 "worker changed after tests")
    base = board["files"]
    writes = [(k, p, v) for k, files in board["changes"].items() for p, v in files.items()]
    target = {**base, **{p: v for _, p, v in writes}}
    paths = [name for _, name, _ in writes]
    desk.run(argparse.Namespace(command="check", role="engineer", expect=args.expect, paths=paths))
    payload = _payload(board, board["changes"])
    info = review.candidate(args.expect, binding["taskId"], include_paths=True)
    desk.require(desk.digest(info["manifest"]["index"].encode()) == board["index"], "index changed")
    if board["phase"] == "passed":
        _unchanged(args, binding, board)
        board["phase"] = "integrating"
        _save(args, binding, board)
    current = trees.public_files()
    desk.require(base.keys() <= current.keys() <= target.keys()
                 and all(value in (base.get(p), target[p]) for p, value in current.items()),
                 "unexpected changes during integration")
    with desk.exclusive():
        _guard(args, binding)
        for key, name, expected in writes:
            if current.get(name) == expected:
                continue
            trees.apply_file(name, payload[name], base.get(name))
    desk.require(trees.public_files() == target, "integration readback failed")
    board["integratedFiles"] = desk.digest(desk.encode(target))
    for job in board["jobs"]:
        if job["state"] == "passed":
            job["state"] = "integrated"
    board["phase"] = "planned" if queue.ready(board["jobs"]) else "complete"
    board.setdefault("rounds", []).append(_round(board))
    _save(args, binding, board)
    return _summary(board)


def _collect(args, binding, board):
    """After the parent inspects the returned work, advance only that round."""
    desk.require(args.round and args.round == board.get("token"), "not the assigned worktree round")
    if board["phase"] == "open":
        timing = handoff.wait(board, 0, lambda: True)
        if timing is None:
            return dict(phase="timeout", checked=False, next="inspect_returns")
        args.detected_at = time.monotonic()
        board["watchClaimed"] = timing
        _save(args, binding, board)
        result = _check(args, binding, board)
        if board["phase"] != "passed":
            return dict(result, next="inspect_checks")
    if board["phase"] in ("passed", "integrating"):
        _integrate(args, binding, board)
    if board["phase"] in ("planned", "opening"):
        return dict(_open(args, binding, board), next="assign_workers")
    desk.require(board["phase"] == "complete", "inspect team status before collecting")
    return dict(_summary(board), next="preview")


def run(args, spec=None):
    from scripts import harness_orchestrator as controller
    desk.require_primary_checkout()
    controller._preflight()
    if args.command == "watch":
        with desk.exclusive("harness.lock"):
            bound, _, _ = controller._current(args)
            _guard(args, bound)
            initial = _load(bound)
            desk.require(initial and initial["phase"] == "open" and initial["token"] == args.round,
                         "not the assigned worktree round")
        timing = handoff.wait(initial, args.wait, lambda: _load(bound) == initial)
        if timing is None:
            return dict(phase="timeout", checked=False)
        args.detected_at = time.monotonic()
    with desk.exclusive("harness.lock"):
        if args.command == "prepare":
            return _prepare(args, spec, controller)
        binding, _, _ = controller._current(args)
        state = _guard(args, binding)
        board = _load(binding)
        if args.command == "plan":
            desk.require(not board or board["phase"] == "stopped", "team already planned")
            return _plan(args, binding, state, spec)
        if args.command == "status" and binding.get("teamRequired") and not board:
            return dict(phase="unplanned", next="plan")
        desk.require(board, "no team plan")
        if args.command == "status":
            desk.require(board["revision"] == args.expect, "team registration changed")
            return _summary(board)
        if args.command == "stop":
            desk.require(board["phase"] in ("planned", "opening", "open", "passed"), "cannot stop integration")
            board.update(phase="stopped", checks={})
            _save(args, binding, board)
            return _summary(board)
        desk.require(board["revision"] == args.expect and board["head"] == state["head"],
                     "team registration changed")
        if args.command == "open":
            return _open(args, binding, board)
        if args.command == "collect":
            return _collect(args, binding, board)
        if args.command == "watch":
            desk.require(binding == bound and board == initial, "worktree round changed")
            board["watchClaimed"] = timing
            _save(args, binding, board)
            return _check(args, binding, board)
        if args.command == "check":
            return _check(args, binding, board)
        if args.command == "integrate":
            return _integrate(args, binding, board)
        raise desk.Denied("unsupported operation")


def parser():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("command", choices=("prepare", "plan", "open", "status", "stop", "watch", "check",
                                         "integrate", "collect"))
    cli.add_argument("--round")
    cli.add_argument("--wait", type=int, default=600)
    for key in ("id", "expect", "ticket"):
        cli.add_argument("--" + key, required=True)
    cli.add_argument("--tier", choices=queue.TIERS, default="module")
    cli.add_argument("--interfaces-ready", action="store_true")
    cli.add_argument("--by-user", action="store_true")
    cli.add_argument("--paths", nargs="+", default=[])
    cli.add_argument("--review-first", action="store_true")
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        worktrees = queue.route(args.tier, args.interfaces_ready) == "worktrees"
        spec = json.load(sys.stdin) if args.command in ("prepare", "plan") and worktrees else None
        result = run(args, spec)
    except desk.Denied as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        print(json.dumps({"error": "local worktree operation failed, inspect status"}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    if args.command == "collect" and result["next"] not in ("assign_workers", "preview"):
        return 1
    if args.command in ("watch", "check") and result["phase"] != "passed":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
