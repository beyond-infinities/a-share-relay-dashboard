"""D13 research only. Exercise the real coordinator in a temporary checkout.

One in-memory dispatcher, one synthetic queue and one serial reader. Nothing
installs a hook, sends a message or grants permission to change a request.
"""

from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import threading
from uuid import UUID

import pytest

from scripts import agent_coordination as desk
from tests.inbox_cli_probe import NOTICE
from tests.test_agent_coordination import appoint, checkout, details, invoke

WRITER = "00000000-0000-4000-8000-000000000013"
PRODUCT = "00000000-0000-4000-8000-000000000014"


class Trial:
    """Wrap the public command boundary, outside the coordinator's write lock."""

    def __init__(self, revision, thread):
        self.root = desk.ROOT.resolve()
        self.revision = revision
        self.thread = thread
        self.guard = threading.Lock()
        self.reading = False
        self.seen = set()
        self.pending = False
        self.sent = []
        self.delivery = None
        self.reads = []
        self.eligible = []

    def bound(self):
        status = invoke("status")
        state = status["state"]
        return (self.thread and str(UUID(self.thread)) == self.thread and self.root == desk.ROOT.resolve()
                and not status["corrupt"] and status["revision"] == self.revision
                and state and state["owner"] == desk.digest(self.thread.encode())
                and all(state[k] == v for k, v in desk.baseline().items()))

    def run(self, *argv):
        args = desk.parser().parse_args(argv)
        result = desk.run(args)  # Includes save, readback and release, or raises.
        if (args.command, getattr(args, "role", None), result.get("status")) in {
            ("confirm", "product", "ready"), ("verdict", "product", "accepted")
        }:
            try:
                self.observe(result)
            except (desk.Denied, OSError, ValueError, subprocess.SubprocessError):
                self.delivery = "unknown"  # No automatic retry after ambiguous failure.
        return result

    def observe(self, event):
        with self.guard:
            if event["ticket"] in self.seen or not self.bound():
                return
            row = details(event["id"])
            receipt = row["receipt"]
            if (row["ticket"] != event["ticket"] or receipt["role"] != "product"
                    or receipt["status"] not in ("ready", "accepted")):
                return
            # A takeover or another decision may have happened during readback.
            # Reserve a notice under a fresh short lock, then release before transport.
            with desk.exclusive():
                current, _ = desk.request_item(event["id"])
                if current["ticket"] != event["ticket"] or not self.bound():
                    return
                self.seen.add(event["ticket"])
                if self.pending:
                    return
                self.pending = True
            if not self.reading:
                self.delivery = self.enqueue(self.thread, NOTICE)
                if self.delivery == "failed":
                    self.pending = False  # A new event can try again, this one cannot.

    def enqueue(self, thread, text):
        # Reacquiring proves the save and reservation locks have both been released.
        with desk.exclusive():
            if not self.bound():
                return "failed"
            self.sent.append((thread, text))
        return "queued"

    def receive(self, authorized=(), after_snapshot=None):
        """A separate reader simulates arrival. Report eligible work, never start it."""
        def check_reader():
            if not self.bound() or os.environ.get("CODEX_THREAD_ID") != self.thread:
                raise desk.Denied("reader changed")

        with self.guard:
            if self.reading:
                return "busy"
            if not self.pending:
                return "idle"
            check_reader()
            self.reading = True
            self.pending = False
        try:
            while True:
                check_reader()
                snapshot = invoke("inbox", "--open", "--brief")
                if after_snapshot:
                    after_snapshot()
                    after_snapshot = None
                check_reader()
                if snapshot["damaged"]:
                    raise desk.Denied("damaged inbox")
                for item in snapshot["items"]:
                    if item["stage"] not in ("ready", "accepted"):
                        continue
                    row = details(item["id"])
                    check_reader()
                    ref = (row["id"], row["receipt"]["status"], row["ticket"])
                    if ref[1] == item["stage"] and ref in authorized and ref not in self.eligible:
                        self.eligible.append(ref)
                self.reads.append({item["id"]: item["stage"] for item in snapshot["items"]})
                with self.guard:
                    # End the read and check for late arrivals in the same critical section.
                    if not self.pending:
                        self.reading = False
                        return "received"
                    self.pending = False
        except BaseException:
            with self.guard:
                self.reading = False
            raise


@pytest.fixture
def trial(checkout, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", WRITER)
    run = Trial(appoint(), WRITER)
    monkeypatch.setenv("CODEX_THREAD_ID", PRODUCT)
    return run


def propose(trial):
    key = trial.run("request", "product", "example text must stay local", "--kind", "TECH",
                    "--priority", "P2", "--blocking", "none", "--steps", "s",
                    "--expected", "e", "--criteria", "c")["id"]
    trial.run("triage", "product", key, "scope", "--target", "trial", "--ticket", details(key)["ticket"])
    return key


def confirm(trial, key):
    return trial.run("confirm", "product", key, "private decision", "--ticket", details(key)["ticket"], "--by-user")


def test_only_committed_product_decisions_notify_after_unlock(trial, monkeypatch):
    t = trial
    key = propose(t)
    t.run("status")
    t.run("inbox", "--open", "--brief")
    assert not t.sent
    first = confirm(t, key)
    assert t.sent == [(WRITER, NOTICE)] and t.delivery == "queued" and not t.reads
    assert all(v not in NOTICE for v in [key, first["ticket"], "example text", "private decision"])
    monkeypatch.setenv("CODEX_THREAD_ID", WRITER)
    assert t.receive() == "received" and not t.eligible  # No authorization from the notice.
    t.observe(first)
    assert t.receive() == "idle" and len(t.sent) == 1
    for verdict in ("returned", "accepted"):
        for stage in ("active", "verify"):
            t.run("reply", key, stage, "sample", "--ticket", details(key)["ticket"], "--expect", t.revision)
        assert len(t.sent) == 1
        monkeypatch.setenv("CODEX_THREAD_ID", PRODUCT)
        result = t.run("verdict", "product", key, verdict, "decision",
                       "--ticket", details(key)["ticket"], "--by-user")
        assert len(t.sent) == (2 if verdict == "accepted" else 1)
        monkeypatch.setenv("CODEX_THREAD_ID", WRITER)
    grant = (key, "accepted", result["ticket"])
    assert t.receive({grant}) == "received" and t.eligible == [grant]
    t.run("reply", key, "done", "sample", "--ticket", result["ticket"], "--expect", t.revision)
    assert len(t.sent) == 2 and t.receive() == "idle"


def test_engineer_confirmation_and_failed_or_stale_saves_do_not_notify(trial, monkeypatch):
    t = trial
    key = propose(t)
    old = details(key)["ticket"]
    with monkeypatch.context() as local:
        def fail(*args):
            raise PermissionError("synthetic save error")

        local.setattr(desk.os, "replace", fail)
        with pytest.raises(PermissionError):
            confirm(t, key)
    assert details(key)["ticket"] == old
    monkeypatch.setenv("CODEX_THREAD_ID", WRITER)
    t.run("confirm", "engineer", key, "technical", "--ticket", old, "--by-user", "--expect", t.revision)
    with pytest.raises(desk.Denied):
        t.run("confirm", "product", key, "stale", "--ticket", old, "--by-user")
    assert not t.sent


@pytest.mark.parametrize("mismatch", ["unbound", "name", "other", "takeover", "head", "checkout", "rebind"])
def test_binding_must_still_match_at_dispatch(trial, checkout, monkeypatch, mismatch):
    t = trial
    key = propose(t)
    if mismatch == "takeover":
        appoint(t.revision, "takeover")
    elif mismatch == "head":
        checkout["head"] = "2" * 40
    elif mismatch == "checkout":
        t.root = t.root.parent
    elif mismatch == "rebind":
        monkeypatch.setenv("CODEX_THREAD_ID", WRITER)
        invoke("plan", "--expect", t.revision, "--task", "new", "src/sample.py")
        monkeypatch.setenv("CODEX_THREAD_ID", PRODUCT)
    else:
        t.thread = {"unbound": None, "name": "latest", "other": PRODUCT}[mismatch]
    assert confirm(t, key)["status"] == "ready"
    assert not t.sent and not t.reads


@pytest.mark.parametrize("outcome", ["failed", "queued_resume_failed", "timeout"])
def test_delivery_problems_preserve_the_saved_receipt(trial, monkeypatch, outcome):
    def transport(thread, text):
        assert thread == WRITER and text == NOTICE
        if outcome == "timeout":
            raise TimeoutError
        return outcome

    monkeypatch.setattr(trial, "enqueue", transport)
    key = propose(trial)
    saved = confirm(trial, key)
    assert trial.delivery == ("unknown" if outcome == "timeout" else outcome)
    assert not trial.reads and not trial.eligible
    assert details(key)["ticket"] == saved["ticket"]
    assert invoke("inbox", "--open", "--brief")["items"][0]["stage"] == "ready"


def test_busy_burst_and_event_during_read_are_serial(trial, monkeypatch):
    t = trial
    keys = [propose(t) for _ in range(4)]
    first = confirm(t, keys[0])
    confirm(t, keys[1])
    assert len(t.sent) == 1
    grant = (keys[0], "ready", first["ticket"])
    monkeypatch.setenv("CODEX_THREAD_ID", WRITER)

    def during_read():
        with monkeypatch.context() as sender:
            sender.setenv("CODEX_THREAD_ID", PRODUCT)
            confirm(t, keys[2])
            confirm(t, keys[3])
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(t.receive, {grant}).result(timeout=3) == "busy"

    assert t.receive({grant}, during_read) == "received"
    assert len(t.sent) == 1
    assert t.eligible == [grant] and len(t.reads) == 2
    assert t.reads[0][keys[-1]] == "proposed" and t.reads[1][keys[-1]] == "ready"
    assert t.receive({grant}) == "idle"
    assert all(details(key)["receipt"]["status"] == "ready" for key in keys)


def test_revalidate_after_queue_and_before_use(trial, monkeypatch):
    t = trial
    key = propose(t)
    info = confirm(t, key)
    grant = (key, "ready", info["ticket"])
    with pytest.raises(desk.Denied):
        t.receive({grant})  # Sender cannot act for the recipient.
    invoke("triage", "product", key, "changed scope", "--target", "other", "--ticket", info["ticket"])
    latest = confirm(t, key)
    monkeypatch.setenv("CODEX_THREAD_ID", WRITER)
    assert t.receive({grant}) == "received" and not t.eligible
    with monkeypatch.context() as sender:
        sender.setenv("CODEX_THREAD_ID", PRODUCT)
        confirm(t, propose(t))
    with pytest.raises(desk.Denied):
        t.receive({(key, "ready", latest["ticket"])}, lambda: appoint(t.revision, "takeover"))
    assert not t.eligible


def test_concurrent_replay_only_one_notice_and_no_idle_side_effect(trial, monkeypatch):
    t = trial
    key = propose(t)
    event = invoke("confirm", "product", key, "decision", "--ticket", details(key)["ticket"], "--by-user")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(t.observe, [event] * 8))
    assert t.sent == [(WRITER, NOTICE)]
    monkeypatch.setenv("CODEX_THREAD_ID", WRITER)
    assert t.receive() == "received"
    for _ in range(3):
        assert t.receive() == "idle"
    assert len(t.reads) == len(t.sent) == 1


def test_takeover_during_post_save_read_blocks_old_target(trial, monkeypatch):
    key = propose(trial)
    read = desk.request_view

    def takeover_after_read(request_id):
        row, journal = read(request_id)
        if row["receipt"]["status"] == "ready":
            appoint(trial.revision, "takeover")
        return row, journal

    with monkeypatch.context() as change:
        change.setattr(desk, "request_view", takeover_after_read)
        saved = confirm(trial, key)
    assert details(key)["ticket"] == saved["ticket"]
    assert invoke("status")["revision"] != trial.revision
    assert not trial.sent


def test_rejected_notification_does_not_swallow_later_events(trial, monkeypatch):
    with monkeypatch.context() as rejection:
        rejection.setattr(trial, "enqueue", lambda *args: "failed")
        failed = confirm(trial, propose(trial))
    assert trial.delivery == "failed"
    trial.observe(failed)
    assert not trial.sent
    confirm(trial, propose(trial))
    assert trial.sent == [(WRITER, NOTICE)] and trial.delivery == "queued"


def test_git_timeout_after_commit_preserves_product_result(trial, monkeypatch):
    def timeout():
        raise subprocess.TimeoutExpired("git", 1)

    key = propose(trial)
    monkeypatch.setattr(desk, "baseline", timeout)
    saved = confirm(trial, key)
    assert saved["status"] == "ready" and details(key)["ticket"] == saved["ticket"]
    assert not trial.sent
