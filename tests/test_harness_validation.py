"""Exercise the controller with a temporary desk and no real child test runs."""

import json
import os
import subprocess

import pytest

from scripts import agent_coordination as desk
from scripts import harness_orchestrator as harness
from scripts import harness_validation as worker
from tests.test_agent_coordination import appoint, change, checkout, details
from tests.test_harness_review import act, ready, run


@pytest.fixture
def active(checkout, monkeypatch):
    key = ready(appoint())
    act(key, "start")
    old_git = desk.git

    def fake_python(*args, output=None, timeout=None):
        if args[0] == "pytest":
            output.write(b"test output\n======= 12 passed in 78.45s (0:01:18) =======\r\n")

    monkeypatch.setattr(worker, "_python", fake_python)
    monkeypatch.setattr(desk, "git", lambda *args: "" if args[:1] == ("-c",) else old_git(*args))
    return key


def review(candidate):
    return ["--candidate", candidate, "--reviewer", "qa", "--review-result", "passed",
            "--evidence", "independent review of this diff"]


def test_brief_skips_content_audit_without_claiming_success(active, checkout):
    checkout["new"] = "private.csv"
    short = run("overview", "--brief")
    assert short["audited"] is False and short["openCount"] == 1
    assert "candidate" not in short and "open" not in short
    assert run("overview")["next"] == "check_workspace"
    with pytest.raises(desk.Denied):
        act(active, "validate")
    assert run("progress") == {"status": "unknown"}
    checkout["head"] = "3" * 40
    assert run("overview", "--brief")["next"] == "check_workspace"


def test_one_run_to_review_and_close(active, checkout):
    checkout["new"] = "src/sample.py"
    path = desk.local_path(checkout["new"])
    path.parent.mkdir()
    path.write_text("value = 1")
    verified = act(active, "validate")
    assert verified["next"] == "independent_review" and verified["passed"] == 12
    progress = run("progress", "--id", active)
    assert progress["status"] == "verified" and progress["runId"] == verified["runId"]
    assert progress["stageMs"].keys() == set(worker.STAGES)
    assert sum(progress["stageMs"].values()) <= progress["elapsedMs"]
    assert run("overview", "--brief")["next"] == "inspect_candidate"
    assert run("overview")["candidate"] == verified["candidate"]
    assert run("progress", "--id", "a" * 32)["status"] == "unknown"
    proof = review(verified["candidate"])
    for args in ([], proof + ["--test-result", "failed"], proof + ["--tests", "override"]):
        with pytest.raises(desk.Denied):
            act(active, "finish", *args)
    with pytest.raises(desk.Denied):
        act(active, "validate")
    assert run("progress") == progress
    assert act(active, "finish", *proof)["result"] == "closed"
    assert verified["runId"] in details(active)["receipt"]["review"]["tests"]


def test_user_verdict_cannot_be_replaced_by_green_tests(active):
    verified = act(active, "validate", "--manual")
    assert verified["next"] == "user_verdict"
    with pytest.raises(desk.Denied, match="not delegated"):
        act(active, "finish", *review(verified["candidate"]))


@pytest.mark.parametrize("failure", ["compile", "config", "diff", "pytest", "timeout", "drift"])
def test_failure_is_private_and_never_submits(active, checkout, monkeypatch, failure):
    checkout["new"] = "src/sample.py"
    path = desk.local_path(checkout["new"])
    path.parent.mkdir()
    path.write_text("secret !!!" if failure == "compile" else "value = 1")
    step = worker._step

    def inject(stage, *args):
        if stage == "pytest" and failure == "timeout":
            raise subprocess.TimeoutExpired("secret", 1)
        if stage == "pytest" and failure == "drift":
            path.write_text("value = 2")
        if stage == failure and failure != "compile":
            raise subprocess.CalledProcessError(1, "secret")
        return step(stage, *args)

    monkeypatch.setattr(worker, "_step", inject)
    with pytest.raises(desk.Denied) as error:
        act(active, "validate")
    state = run("progress")
    assert state["status"] == "failed" and "secret" not in str(error.value) + str(state)
    assert state["stage"] == {"drift": "verify", "timeout": "pytest"}.get(failure, failure)
    assert details(active)["receipt"]["status"] == "active"


@pytest.mark.parametrize("summary", [b"", b"0 passed", b"6 passed, 1 warning", b"5 passed, 1 skipped"])
def test_exit_zero_alone_is_not_enough(active, monkeypatch, summary):
    def incomplete(*args, output=None, **kwargs):
        if output:
            output.write(b"=== " + summary + b" in 1.00s ===\n")

    monkeypatch.setattr(worker, "_python", incomplete)
    with pytest.raises(desk.Denied, match="pytest"):
        act(active, "validate")
    assert details(active)["receipt"]["status"] == "active"


def test_busy_and_abandoned_run_never_restart_on_read(active, monkeypatch):
    def interrupt(*args):
        assert run("progress")["status"] == "running"
        with pytest.raises(desk.Denied, match="busy"):
            act(active, "validate")
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "_step", interrupt)
    with pytest.raises(KeyboardInterrupt):
        act(active, "validate")
    raw = desk.file(worker.RECORD).read_bytes()
    assert run("progress")["status"] == "interrupted"
    assert desk.file(worker.RECORD).read_bytes() == raw
    assert details(active)["receipt"]["status"] == "active"


def test_two_readers_of_abandoned_run_and_switch_mid_query(active, monkeypatch):
    def stop(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "_step", stop)
    with pytest.raises(KeyboardInterrupt):
        act(active, "validate")
    read = worker._read
    count = 0

    def concurrent_read():
        nonlocal count
        count += 1
        if count == 2:
            assert worker.progress()["status"] == "interrupted"
        return read()

    monkeypatch.setattr(worker, "_read", concurrent_read)
    assert worker.progress()["status"] == "interrupted" and count == 4
    old = read()
    next_record = dict(old, runId="1" * 32)
    reads = iter([old, next_record])
    monkeypatch.setattr(worker, "_read", lambda: next(reads))
    with desk.exclusive(worker._lock_name(old["runId"])):
        assert worker.progress() == {"status": "reread"}


@pytest.mark.parametrize("point", ["directory", "final"])
def test_io_failure_redacts_path_and_preserves_receipt(active, monkeypatch, capsys, point):
    mkdir = type(desk.ROOT).mkdir
    save = desk.save

    def create(path, *args, **kwargs):
        if point == "directory" and path.name.startswith("validation-"):
            raise PermissionError("private-location")
        return mkdir(path, *args, **kwargs)

    def persist(name, data):
        if point == "final" and name == worker.RECORD and json.loads(data)["status"] == "verified":
            raise PermissionError("private-location")
        save(name, data)

    monkeypatch.setattr(type(desk.ROOT), "mkdir", create)
    monkeypatch.setattr(desk, "save", persist)
    assert harness.main(["validate", "--id", active, "--expect", desk.status()["revision"],
                         "--ticket", details(active)["ticket"]]) == 1
    error = capsys.readouterr().err
    assert "local I/O failed" in error and "private-location" not in error
    if point == "final":
        assert run("progress")["status"] == "interrupted"
        assert run("overview")["next"] == "independent_review"
    else:
        assert details(active)["receipt"]["status"] == "active"


def test_ticket_change_during_run_does_not_submit(active, monkeypatch):
    step = worker._step

    def defer(stage, *args):
        if stage == "pytest":
            change(active, "reply", "deferred", "wait", "--expect", desk.status()["revision"])
        return step(stage, *args)

    monkeypatch.setattr(worker, "_step", defer)
    with pytest.raises(desk.Denied, match="verify"):
        act(active, "validate")
    assert details(active)["receipt"]["status"] == "deferred"
    assert not any(e["status"] == "verify" for e in details(active)["history"])


def test_verify_interruption_recovers_without_a_second_run(active, monkeypatch):
    def fail_once(*args):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(harness, "_advance_verify_runtime", fail_once)
        with pytest.raises(desk.Denied, match="verify"):
            act(active, "validate")
    assert run("progress")["status"] == "failed"
    assert run("overview")["next"] == "recover_verify"
    assert act(active, "verify", "--note", "recover")["result"] == "recovered"
    assert [e["status"] for e in details(active)["history"]].count("verify") == 1


def test_corrupt_progress_or_journal_cannot_supply_proof(active):
    result = act(active, "validate")
    record = json.loads(desk.file(worker.RECORD).read_bytes())
    desk.save(worker.RECORD, desk.encode(dict(record, note="secret")))
    with pytest.raises(desk.Denied, match="invalid validation"):
        run("progress")
    journal = f"{active}.receipt.json"
    saved = json.loads(desk.file(journal).read_bytes())
    saved["events"][-1]["validation"]["passed"] = True
    desk.save(journal, desk.encode(saved))
    with pytest.raises(desk.Denied):
        act(active, "finish", *review(result["candidate"]))
    assert run("overview", "--brief")["next"] == "inspect_damage"


def test_child_has_no_selection_flags_or_owner(checkout, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k selected")
    monkeypatch.setenv("PYTEST_PLUGINS", "example")
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: calls.append(kwargs))
    harness.validation._python("pytest")
    assert not {"PYTEST_ADDOPTS", "PYTEST_PLUGINS", "CODEX_THREAD_ID", "RELAY_AGENT_SESSION"} & calls[0]["env"].keys()
    assert calls[0]["check"] and os.environ["CODEX_THREAD_ID"] == "a"
