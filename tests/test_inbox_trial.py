"""The one-shot trial is exercised only with synthetic identities and stub transports."""

from pathlib import Path
from types import SimpleNamespace
import json
import os
import subprocess
import sys

import pytest

from scripts import agent_coordination as desk
from scripts import inbox_trial as trial
from tests.test_agent_coordination import appoint, change, checkout, details, example
from tests.test_inbox_notification import PRODUCT, WRITER

OTHER = "00000000-0000-4000-8000-000000000015"


@pytest.fixture
def demo(checkout, monkeypatch, capsys):
    monkeypatch.chdir(desk.ROOT)
    monkeypatch.setenv("CODEX_THREAD_ID", WRITER)
    rev = appoint()
    monkeypatch.setenv("CODEX_THREAD_ID", PRODUCT)
    key = example("product", "FEATURE")
    ticket = change(key, "triage", "private note", "--target", "backlog")["ticket"]
    monkeypatch.setattr(trial, "_cli", lambda: "fake-cli")
    calls = []

    def dispatch(executable, thread):
        with desk.exclusive():
            calls.append((executable, thread))
        return "queued"

    monkeypatch.setattr(trial, "_dispatch", dispatch)

    def run(*args, code=0):
        rc = trial.main(args)
        out, err = capsys.readouterr()
        assert rc == code, (rc, out, err)
        for value in (WRITER, PRODUCT, key, ticket, "private note", str(desk.ROOT)):
            assert value not in out + err
        return json.loads(out or err)

    monkeypatch.setenv("CODEX_THREAD_ID", WRITER)
    bind = ("bind", "--expect", rev, "--id", key, "--ticket", ticket, "--by-user")
    result = run(*bind)
    assert result["outcome"] == "armed" and not result["consumed"]
    send = ("send", "--trial", result["trial"], "--idle-confirmed")
    return SimpleNamespace(run=run, send=send, bind=bind, calls=calls, key=key, rev=rev, info=result)


def test_one_product_attempt_and_read_only_original_receiver(demo, monkeypatch, capsys):
    d = demo
    original = details(d.key)
    d.run("receive", code=1)
    d.run(*d.send, code=1)  # Owner cannot send to itself.
    d.run(*d.bind, code=1)
    monkeypatch.setenv("CODEX_THREAD_ID", OTHER)
    d.run(*d.send, code=1)
    monkeypatch.setenv("CODEX_THREAD_ID", PRODUCT)
    with pytest.raises(SystemExit) as missing:
        trial.main(d.send[:-1])
    assert missing.value.code == 2 and "--idle-confirmed" in capsys.readouterr().err
    d.run("send", "--trial", "wrong", "--idle-confirmed", code=1)
    assert d.run("status") == d.info and not d.calls
    result = d.run(*d.send)
    assert result["consumed"] and result["outcome"] == "queued"
    assert d.calls == [("fake-cli", WRITER)]
    d.run("receive", code=1)
    d.run(*d.send, code=1)
    assert len(d.calls) == 1
    monkeypatch.setenv("CODEX_THREAD_ID", WRITER)
    d.run(*d.bind, code=1)
    folder = desk.ROOT / desk.LOCAL
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    response = d.run("receive")
    assert response["trial"] == result["trial"] and response["identity_and_checkout_match"]
    assert response["open_count"] == 1 and response["damaged_count"] == 0
    assert before == {p.name: p.read_bytes() for p in folder.iterdir()}
    assert details(d.key) == original


@pytest.mark.parametrize("reason", ["takeover", "head", "cwd", "ticket", "binding", "cli", "missing", "config"])
def test_binding_drift_stops_dispatch(demo, checkout, monkeypatch, reason):
    d = demo
    monkeypatch.setenv("CODEX_THREAD_ID", PRODUCT)
    if reason == "takeover":
        appoint(d.rev, "takeover")
    elif reason == "head":
        checkout["head"] = "2" * 40
    elif reason == "cwd":
        monkeypatch.chdir(desk.ROOT.parent)
    elif reason == "ticket":
        change(d.key, "triage", "scope changed", "--target", "changed")
    elif reason == "binding":
        path = desk.file(trial.BINDING)
        path.write_bytes(path.read_bytes().replace(WRITER.encode(), OTHER.encode()))
    elif reason == "cli":
        monkeypatch.setattr(trial, "_cli", lambda: "changed-cli")
    elif reason == "missing":
        monkeypatch.delenv("CODEX_THREAD_ID")
        monkeypatch.setenv("RELAY_AGENT_SESSION", PRODUCT)
    elif reason == "config":
        (desk.ROOT / "config.local.toml").write_text("[broken", encoding="utf-8")
    d.run(*d.send, code=1)
    assert not d.calls and not desk.file(trial.ATTEMPT).exists()


@pytest.mark.parametrize("outcome", ["failed", "queued_resume_failed", "unknown", "crash"])
def test_ambiguous_or_interrupted_attempt_is_never_retried(demo, monkeypatch, outcome):
    d = demo
    monkeypatch.setenv("CODEX_THREAD_ID", PRODUCT)

    def fail(*args):
        d.calls.append(args)
        if outcome == "crash":
            raise SystemExit
        if outcome == "unknown":
            raise subprocess.TimeoutExpired("fake-cli", 1)
        return outcome

    monkeypatch.setattr(trial, "_dispatch", fail)
    if outcome == "crash":
        with pytest.raises(SystemExit):
            trial.main(d.send)
    else:
        assert d.run(*d.send, code=1)["outcome"] == outcome
    d.run(*d.send, code=1)
    assert d.run("status")["outcome"] == ("reserved" if outcome == "crash" else outcome)
    assert len(d.calls) == 1
    assert details(d.key)["receipt"]["status"] == "proposed"


def test_change_after_reservation_cancels_before_transport(demo, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", PRODUCT)
    save = trial._save_attempt

    def replace_owner(record, outcome):
        save(record, outcome)
        if outcome == "reserved":
            # Simulate a competing session at the first unlocked check.
            check = trial._binding

            def changed(binding):
                appoint(demo.rev, "takeover")
                return check(binding)

            monkeypatch.setattr(trial, "_binding", changed)

    monkeypatch.setattr(trial, "_save_attempt", replace_owner)
    assert demo.run(*demo.send, code=1)["outcome"] == "cancelled"
    assert not demo.calls


def test_fixed_command_and_no_inferred_acknowledgement(monkeypatch):
    def run(args, **kwargs):
        assert args == ["fake-cli", "queue", "--thread", WRITER, "--message", trial.NOTICE, "--resume"]
        assert kwargs["cwd"] == desk.ROOT and not kwargs.get("shell")
        assert kwargs["capture_output"] and kwargs["timeout"] > 0
        return response

    monkeypatch.setattr(subprocess, "run", run)
    queued = f"Queued message synthetic for thread {WRITER}.".encode()
    for code, out, err, expected in (
        (1, b"", b"failure", "failed"), (0, b"", b"", "unknown"),
        (0, queued, b"", "queued"), (0, queued, b"unrecognized warning", "unknown"),
        (0, queued.replace(WRITER.encode(), OTHER.encode()), b"", "unknown"),
        (0, queued, b"Warning: message was queued, but could not resume thread", "queued_resume_failed"),
        (0, queued + b"\nWarning: message was queued, but could not resume thread", b"", "queued_resume_failed"),
        (0, queued + b"\nUnexpected message", b"", "unknown"),
        (0, b"not confirmed: " + queued, b"", "unknown"),
    ):
        response = subprocess.CompletedProcess([], code, out, err)
        assert trial._dispatch("fake-cli", WRITER) == expected


def test_busy_result_lock_preserves_reservation_and_reports_uncertainty(demo, monkeypatch):
    from contextlib import ExitStack

    monkeypatch.setenv("CODEX_THREAD_ID", PRODUCT)
    with ExitStack() as held:
        def hold_lock_after_dispatch(*args):
            demo.calls.append(args)
            held.enter_context(desk.exclusive())
            return "queued"

        monkeypatch.setattr(trial, "_dispatch", hold_lock_after_dispatch)
        response = demo.run(*demo.send, code=1)
        assert response["outcome"] == "reserved" and response["transport"] == "queued"
    assert demo.run("status")["outcome"] == "reserved"
    demo.run(*demo.send, code=1)
    assert len(demo.calls) == 1


def test_competing_processes_and_restart_cannot_double_send(demo):
    # Fresh interpreters share only the temporary checkout and synthetic identities.
    program = """
import os, sys
from pathlib import Path
from scripts import agent_coordination as desk, inbox_trial as trial
desk.ROOT = Path(sys.argv[1])
os.chdir(desk.ROOT)
def git(*args):
    return {"symbolic-ref": "main", "rev-parse": "1"*40, "check-ignore": args[-1]}.get(args[0], "")
desk.git = git
trial._cli = lambda: "fake-cli"
def dispatch(*args):
    with (desk.ROOT / "attempts").open("ab") as f:
        f.write(b"x")
    return "queued"
trial._dispatch = dispatch
sys.stdin.readline()
raise SystemExit(trial.main(sys.argv[2:]))
"""
    def child():
        return subprocess.Popen(
            [sys.executable, "-B", "-c", program, str(desk.ROOT), *demo.send],
            cwd=Path(__file__).resolve().parents[1], env=dict(os.environ, CODEX_THREAD_ID=PRODUCT),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    children = [child(), child()]
    for process in children:
        process.stdin.write(b"go\n")
        process.stdin.flush()
    outputs = [process.communicate(timeout=20)[0] for process in children]
    response, = [json.loads(out) for out in outputs if out]
    assert (desk.ROOT / "attempts").read_bytes() == b"x"
    if response["outcome"] == "reserved":
        assert response["transport"] == "queued" and all(p.returncode == 1 for p in children)
    else:
        assert response["outcome"] == "queued" and sorted(p.returncode for p in children) == [0, 1]
    assert demo.run("status")["outcome"] == response["outcome"]
    restart = child()
    restart.communicate(input=b"go\n", timeout=20)
    assert restart.returncode == 1 and (desk.ROOT / "attempts").read_bytes() == b"x"
