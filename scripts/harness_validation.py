"""Bounded local validation. Only the request journal can authorize a close."""

from __future__ import annotations

import json
import os
import py_compile
import re
import subprocess
import sys
import tempfile
import time
import uuid

from scripts import agent_coordination as desk


RECORD = "harness-validation.json"
STAGES = ("compile", "config", "diff", "pytest", "verify")
SUMMARY = re.compile(rb"=+ ([1-9][0-9]*) passed in [0-9.]+s(?: \([0-9:]+\))? =+")


def _read():
    try:
        raw = desk.file(RECORD).read_bytes()
    except FileNotFoundError:
        return None
    obj = desk.parse(raw, ("requestId", "runId", "candidate", "stage", "status"))
    desk.require(set(obj) == {"version", "requestId", "runId", "candidate", "stage", "status",
                              "elapsedMs", "passed", "stageMs"} and raw == desk.encode(obj)
                 and desk.flow.valid_id(obj["runId"]) and desk.flow.valid_id(obj["requestId"])
                 and re.fullmatch("[0-9a-f]{64}", obj["candidate"]) and obj["stage"] in STAGES
                 and obj["status"] in ("running", "failed", "verified")
                 and all(type(obj[k]) is int and obj[k] >= 0 for k in ("elapsedMs", "passed"))
                 and isinstance(obj["stageMs"], dict) and obj["stageMs"].keys() <= set(STAGES)
                 and all(type(ms) is int and ms >= 0 for ms in obj["stageMs"].values())
                 and (obj["status"] != "verified" or (obj["stage"] == "verify" and obj["passed"] > 0)),
                 "invalid validation record")
    return obj


def _lock_name(run_id):
    return f"validation-{run_id}/running.lock"


def _running(run_id):
    """Only the writer holds an exclusive byte. Readers never contend with one another."""
    try:
        handle = desk.file(_lock_name(run_id)).open("rb", buffering=0)
    except FileNotFoundError:
        return False
    with handle:
        if os.name == "nt":
            # Windows denies reads of the byte locked by msvcrt.locking.
            try:
                handle.read(1)
            except PermissionError:
                return True
        else:
            import fcntl
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    return False


def progress(key=None):
    """Observe only the most recent run. Don't create files, resume or reissue a job."""
    obj = _read()
    if not obj or (key is not None and obj["requestId"] != key):
        return {"status": "unknown"}
    if obj["status"] == "running":
        running = _running(obj["runId"])
        if _read() != obj:
            return {"status": "reread"}
        if not running:
            obj["status"] = "interrupted"
    return obj


def _python(*args, output=subprocess.DEVNULL, timeout=60):
    env = os.environ.copy()
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "CODEX_THREAD_ID", "RELAY_AGENT_SESSION"):
        env.pop(name, None)
    env["COLUMNS"] = "100"
    subprocess.run([sys.executable, "-B", "-m", *args], cwd=desk.ROOT, env=env,
                   stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                   timeout=timeout, check=True)


def _step(stage, folder, paths):
    if stage == "compile":
        with tempfile.TemporaryDirectory(dir=folder) as cache:
            for i, name in enumerate(paths):
                if name.endswith(".py") and (path := desk.local_path(name)).is_file():
                    py_compile.compile(str(path), cfile=os.path.join(cache, f"{i}.pyc"), doraise=True)
    elif stage == "config":
        _python("src.config")
    elif stage == "diff":
        desk.git("-c", "core.safecrlf=false", "diff", "--check", "HEAD")
    elif stage == "pytest":
        return run_tests(folder)


def run_tests(folder, tests=()):
    with tempfile.TemporaryDirectory(dir=folder) as scratch, (folder / "pytest.log").open("x+b") as log:
        _python("pytest", "-v", "--color=no", "--tb=short", "-o", "addopts=",
                f"--basetemp={os.path.join(scratch, 'temp')}", *tests, output=log, timeout=1800)
        log.seek(max(0, log.tell() - 4096))
        match = SUMMARY.fullmatch(log.read().strip().split(b"\n")[-1])
        desk.require(match, "incomplete pytest evidence")
        return int(match[1])


def execute(args, snapshot, verify):
    """Caller holds the controller lock. Never hold the journal lock across tests."""
    if getattr(args, "jobs", 1) > 1 and "public" not in snapshot:
        from scripts import harness_worktrees as trees
        snapshot["public"] = desk.digest(desk.encode(trees.public_files()))
    run_id = uuid.uuid4().hex
    folder = desk.file("validation-" + run_id)
    cfg = desk.write_config()
    lock = _lock_name(run_id)
    for path in (folder, desk.file(RECORD), desk.file(lock)):
        desk.check_location(path, cfg)
    folder.mkdir()
    with desk.file(lock).open("xb") as marker:
        marker.write(b"1")
    with desk.exclusive(lock):
        started = time.monotonic()
        record = dict(requestId=args.id, runId=run_id, candidate=snapshot["candidate"],
                      stage=STAGES[0], status="running", stageMs={}, passed=0)

        def elapsed():
            return int((time.monotonic() - started) * 1000)

        def save_owned(name, data):
            # Keep the frequently updated progress cheap. The revision includes the owner and HEAD.
            with desk.exclusive():
                desk.require(desk.current(args).get("owner") == desk.session(), "validation owner changed")
                desk.save(name, data)

        def persist(state):
            record.update(status=state, elapsedMs=elapsed())
            save_owned(RECORD, desk.encode(record))

        try:
            for stage in STAGES:
                record["stage"] = stage
                step_started = elapsed()
                persist("running")
                if stage == "verify":
                    desk.require(type(record["passed"]) is int and record["passed"] > 0,
                                 "missing test count")
                    stamp = {k: record[k] for k in ("runId", "candidate", "passed", "elapsedMs")}
                    # A rework can compare against the exact bytes the receipt identifies.
                    save_owned(f"validation-{run_id}/manifest.json", desk.encode(snapshot["manifest"]))
                    result = verify(args, validation_stamp=stamp)
                else:
                    if stage == "pytest" and getattr(args, "jobs", 1) > 1:
                        from scripts import harness_parallel
                        count = harness_parallel.run(folder, args.jobs, snapshot)
                    else:
                        count = _step(stage, folder, snapshot["paths"])
                    if stage == "pytest":
                        record["passed"] = count
                record["stageMs"][stage] = elapsed() - step_started
        except (desk.Denied, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
                py_compile.PyCompileError):
            record["stageMs"][stage] = elapsed() - step_started
            persist("failed")
            raise desk.Denied(f"validation failed at {stage}, inspect progress and current receipt") from None
        persist("verified")
        return {k: result[k] for k in ("result", "requestId", "ticket", "candidate", "requestStage", "next")} | {
            "runId": run_id, "passed": record["passed"], "elapsedMs": record["elapsedMs"],
            "stageMs": record["stageMs"]}
