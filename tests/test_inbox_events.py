"""Exercise production PM callbacks and claims in a synthetic checkout, with no real CLI."""

import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import agent_coordination as desk
from scripts import inbox_events as events
from scripts import inbox_trial as trial
from tests.test_agent_coordination import appoint, change, checkout, details, example, invoke
from tests.test_inbox_notification import PRODUCT, WRITER

OTHER = "00000000-0000-4000-8000-000000000099"


@pytest.fixture
def flow(checkout, monkeypatch, capsys):
    monkeypatch.chdir(desk.ROOT)
    def who(thread):
        monkeypatch.setenv("CODEX_THREAD_ID", thread)

    who(WRITER)
    rev = appoint()
    who(PRODUCT)
    parent = example("product", "FEATURE")
    pilot = example("product")
    change(parent, "triage", "scope", "--target", "delivery", "--related", pilot)
    change(parent, "confirm", "user approved", "--by-user")
    proposal = change(pilot, "triage", "not a command", "--target", "delivery", "--related", parent)
    who(WRITER)
    active = change(parent, "reply", "active", "work", "--expect", rev)

    calls = []
    def fake_send(exe, target):
        # Neither the product save nor the event reservation can still hold this lock.
        with desk.exclusive():
            calls.append((exe, target, details(pilot)["receipt"]["status"]))
        return "queued"

    monkeypatch.setattr(events, "_send", fake_send)
    monkeypatch.setattr(trial, "_cli", lambda: "stub")

    def cli(*args, fail=False):
        rc = events.main(args)
        out, err = capsys.readouterr()
        assert rc == int(fail), (out, err)
        assert all(x not in out + err for x in (WRITER, PRODUCT, "not a command", str(desk.ROOT)))
        return json.loads(err if fail else out)

    arm = ("arm", "--controller", parent, "--ticket", active["ticket"], "--pilot", pilot,
           "--proposal", proposal["ticket"], "--expect", rev, "--by-user")
    assert cli(*arm)["can_trigger"]
    who(PRODUCT)
    return SimpleNamespace(who=who, rev=rev, parent=parent, pilot=pilot, cli=cli, arm=arm,
                           calls=calls, proposal=proposal["ticket"])


def confirm(f):
    return change(f.pilot, "confirm", "explicit user decision", "--by-user")


def receive(f, result, *extra, fail=False):
    return f.cli("receive", "--pilot", f.pilot, "--expect", f.rev, "--stage", result["status"],
                 "--ticket", result["ticket"], *extra, fail=fail)


def test_only_bound_edges_and_single_claim(flow):
    f = flow
    assert f.cli("status")["caller"] == "product"
    assert not f.calls and not desk.file(events._name("ready")).exists()
    other = example("product")
    change(other, "triage", "same target", "--target", "delivery")
    assert "notice" not in change(other, "confirm", "other", "--by-user")
    result = confirm(f)
    assert result["notice"] == "queued" and f.calls == [("stub", WRITER, "ready")]
    assert not f.cli("status")["can_trigger"]
    receive(f, result, fail=True)  # sender cannot claim
    f.who(WRITER)
    f.cli(*f.arm, fail=True)
    receive(f, dict(result, ticket=f.proposal), fail=True)
    assert receive(f, result)["action"] == "start"
    receive(f, result, fail=True)
    assert f.cli("status")["stage"] == "active"
    change(f.pilot, "reply", "verify", "evidence", "--expect", f.rev)
    f.who(PRODUCT)
    accepted = change(f.pilot, "verdict", "accepted", "confirmed", "--by-user")
    assert accepted["notice"] == "queued" and f.calls[-1] == ("stub", WRITER, "accepted")
    assert f.cli("status")["delivery"] == {"ready": "queued", "accepted": "queued"}
    f.who(WRITER)
    receive(f, result, fail=True)
    assert receive(f, accepted)["action"] == "closed"
    receive(f, accepted, fail=True)
    assert [x["status"] for x in details(f.pilot)["history"]] == ["proposed", *events.STAGES]
    assert details(other)["receipt"]["status"] == "ready"
    assert details(f.parent)["receipt"]["status"] == "active"
    assert len(f.calls) == 2


def test_save_failure_no_trigger_and_replay_coalesces(flow, monkeypatch):
    f = flow
    with monkeypatch.context() as m:
        def fail(*args):
            raise OSError
        m.setattr(desk, "save", fail)
        with pytest.raises(OSError):
            confirm(f)
    assert details(f.pilot)["ticket"] == f.proposal and not f.calls
    ready = confirm(f)
    args = desk.parser().parse_args(["confirm", "product", f.pilot, "decision", "--by-user", "--ticket", f.proposal])
    with pytest.raises(desk.Denied):
        desk.run(args)
    assert events.after_save(args, ready) == "already_reserved"
    assert len(f.calls) == 1
    invoke("inbox", "--open", "--brief")
    f.who(WRITER)
    receive(f, ready)
    change(f.pilot, "reply", "verify", "sample", "--expect", f.rev)
    f.who(PRODUCT)
    assert "notice" not in change(f.pilot, "verdict", "returned", "needs work", "--by-user")
    assert len(f.calls) == 1
    f.cli("status", fail=True)


@pytest.mark.parametrize("drift", ["pm", "owner", "plan", "head", "root", "cli", "binding", "proposal", "parent"])
def test_drift_preserves_product_receipt_and_stops_delivery(flow, checkout, monkeypatch, drift):
    f = flow
    if drift == "pm":
        f.who(OTHER)
    elif drift == "owner":
        f.who(OTHER)
        appoint(f.rev, "takeover")
        f.who(PRODUCT)
    elif drift == "plan":
        f.who(WRITER)
        invoke("plan", "--expect", f.rev, "--task", "reassigned", "src/sample.py")
        f.who(PRODUCT)
    elif drift == "head":
        checkout["head"] = "2" * 40
    elif drift == "root":
        monkeypatch.chdir(desk.ROOT.parent)
    elif drift == "cli":
        monkeypatch.setattr(trial, "_cli", lambda: "replacement")
    elif drift == "binding":
        desk.file(events.BINDING).write_bytes(b"broken")
    elif drift == "proposal":
        change(f.pilot, "triage", "repeated proposal", "--target", "delivery")
    elif drift == "parent":
        f.who(WRITER)
        change(f.parent, "reply", "deferred", "pause", "--expect", f.rev)
        f.who(PRODUCT)
    result = confirm(f)
    assert result["status"] == "ready" and result["notice"] == "check_required"
    assert details(f.pilot)["ticket"] == result["ticket"] and not f.calls
    assert not desk.file(events._name("ready")).exists()
    f.who(WRITER)
    receive(f, result, fail=True)


@pytest.mark.parametrize("result", ["failed", "queued_resume_failed", "timeout"])
def test_transport_failure_keeps_actual_receipt_and_manual_fallback(flow, monkeypatch, result):
    f = flow

    def problem(*args):
        if result == "timeout":
            raise subprocess.TimeoutExpired("stub", 1)
        return result

    monkeypatch.setattr(events, "_send", problem)
    ready = confirm(f)
    assert ready["notice"] == ("unknown" if result == "timeout" else result)
    assert details(f.pilot)["ticket"] == ready["ticket"]
    f.who(WRITER)
    if result == "failed":
        receive(f, ready, fail=True)
        assert receive(f, ready, "--manual")["manual"]
    else:
        assert receive(f, ready)["action"] == "start"
    receive(f, ready, fail=True)


def test_power_loss_before_reservation_requires_manual_read(flow, monkeypatch):
    f = flow
    with monkeypatch.context() as m:
        m.setattr(events, "after_save", lambda *a: None)
        ready = confirm(f)
    f.who(WRITER)
    assert f.cli("status")["delivery"]["ready"] is None
    receive(f, ready, fail=True)
    assert receive(f, ready, "--manual")["manual"]
    assert not f.calls


def test_cli_drift_blocks_new_delivery_but_not_readback_of_queued_work(flow, monkeypatch):
    f = flow
    with monkeypatch.context() as moved:
        moved.setattr(trial, "_cli", lambda: "replacement")
        status = f.cli("status")
        assert status["registration_match"] and not status["can_trigger"] and not status["transport_match"]
    ready = confirm(f)
    f.who(WRITER)

    def missing():
        raise desk.Denied("cli missing")

    monkeypatch.setattr(trial, "_cli", missing)
    status = f.cli("status")
    assert not status["transport_match"] and status["delivery"]["ready"] == "queued"
    assert receive(f, ready)["action"] == "start"
    receive(f, ready, fail=True)
    assert len(f.calls) == 1


def test_takeover_between_reservation_and_transport(flow, monkeypatch):
    f = flow
    original = events._current
    def check(*args):
        if desk.file(events._name("ready")).exists():
            f.who(OTHER)
            appoint(f.rev, "takeover")
            f.who(PRODUCT)
        return original(*args)
    monkeypatch.setattr(events, "_current", check)
    result = confirm(f)
    assert result["notice"] == "cancelled" and not f.calls
    f.who(WRITER)
    receive(f, result, fail=True)


def test_notice_has_fixed_body_and_no_receipt_or_free_text(flow, monkeypatch):
    f = flow
    def run(argv, **options):
        assert argv == ["stub", "queue", "--thread", WRITER, "--message", events.NOTICE, "--resume"]
        assert options["cwd"] == desk.ROOT and options["timeout"] <= 30
        assert all(s not in events.NOTICE for s in (f.pilot, f.proposal, PRODUCT, "not a command"))
        return subprocess.CompletedProcess(argv, 0, f"Queued message test for thread {WRITER}.".encode(), b"")
    monkeypatch.setattr(subprocess, "run", run)
    assert events._send("stub", WRITER) == "queued"


def test_event_arrives_before_cli_returns(flow, monkeypatch):
    f = flow
    def receive_immediately(*args):
        row = details(f.pilot)
        assert row["receipt"]["status"] == "ready"
        f.who(WRITER)
        assert receive(f, dict(ticket=row["ticket"], status="ready"))["action"] == "start"
        f.who(PRODUCT)
        return "queued_resume_failed"

    monkeypatch.setattr(events, "_send", receive_immediately)
    result = confirm(f)
    assert result["notice"] == "queued_resume_failed"
    assert details(f.pilot)["receipt"]["status"] == "active"
    f.who(WRITER)
    receive(f, result, fail=True)


def test_busy_outcome_write_does_not_lose_claim_or_receipt(flow, monkeypatch):
    from contextlib import ExitStack

    f = flow
    with ExitStack() as held:
        def transport(*args):
            held.enter_context(desk.exclusive())
            return "queued"
        monkeypatch.setattr(events, "_send", transport)
        ready = confirm(f)
        assert ready["notice"] == "check_required" and ready["status"] == "ready"
    assert f.cli("status")["delivery"]["ready"] == "reserved"
    f.who(WRITER)
    assert receive(f, ready)["action"] == "start"
    receive(f, ready, fail=True)


def test_cross_process_event_replay_and_receiver_restart(flow, monkeypatch):
    f = flow
    with monkeypatch.context() as m:
        m.setattr(events, "after_save", lambda *a: None)
        ready = confirm(f)
    # Replay the committed ticket to independent processes. No real CLI may run.
    code = """
import os, sys
from pathlib import Path
from scripts import agent_coordination as desk, inbox_events as events, inbox_trial as trial
desk.ROOT = Path(sys.argv[1])
os.chdir(desk.ROOT)
def git(*args):
    return {"symbolic-ref":"main", "rev-parse":"1"*40, "check-ignore":args[-1]}.get(args[0], "")
desk.git = git
trial._cli = lambda: "stub"
def send(*args):
    with (desk.ROOT / "sent").open("ab") as f:
        f.write(b"x")
    os._exit(7)  # Interrupted after delivery, before updating the reservation.
events._send = send
mode, pilot, original, ticket, rev = sys.argv[2:]
sys.stdin.readline()
if mode == "send":
    args=desk.parser().parse_args(["confirm","product",pilot,"ok","--by-user","--ticket",original])
    try:
        assert events.after_save(args, dict(id=pilot, ticket=ticket, status="ready")) == "already_reserved"
    except desk.Denied:
        pass
else:
    raise SystemExit(events.main(["receive","--pilot",pilot,"--ticket",ticket,"--stage","ready","--expect",rev]))
"""
    def race(mode, count):
        actor = PRODUCT if mode == "send" else WRITER
        processes = [subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(desk.ROOT), mode, f.pilot,
             f.proposal, ready["ticket"], f.rev],
            cwd=Path(__file__).resolve().parents[1], env=dict(os.environ, CODEX_THREAD_ID=actor),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) for _ in range(count)]
        for p in processes:
            p.stdin.write(b"go\n")
            p.stdin.flush()
        for p in processes:
            _, err = p.communicate(timeout=20)
            assert b"Traceback" not in err
        return sorted(p.returncode for p in processes)

    assert race("send", 2) == [0, 7]
    assert race("send", 1) == [0]
    assert (desk.ROOT / "sent").read_bytes() == b"x"
    assert f.cli("status")["delivery"]["ready"] == "reserved"
    assert race("receive", 2) == [0, 1]
    assert race("receive", 1) == [1]
    assert [e["status"] for e in details(f.pilot)["history"]].count("active") == 1
