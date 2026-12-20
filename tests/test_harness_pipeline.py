"""Integrated start, advisory tests and terminal events in a synthetic checkout."""

import json

import pytest

from scripts import agent_coordination as desk
from scripts import harness_events as events
from scripts import harness_incremental as incremental
from scripts import harness_orchestrator as harness
from scripts import harness_validation as validation
from tests.test_agent_coordination import appoint, change, checkout, details, invoke
from tests.test_harness_review import act, ready, run
from tests.test_harness_validation import active, review


def receive(key, *args):
    return run("event", "--id", key, "--expect", desk.status()["revision"], *args)


def sample(checkout):
    checkout["new"] = "src/sample.py"
    path = desk.local_path("src/sample.py")
    path.parent.mkdir(exist_ok=True)
    path.write_text("value = 1")
    return path


def test_begin_checks_and_replans_once_retaining_dirty_files(checkout):
    revision = appoint()
    key = ready(revision)
    path = sample(checkout)
    result = act(key, "begin", "--paths", "scripts/work.py")
    info = desk.status()
    assert info["revision"] == result["revision"] != revision and result["firstBatchChecked"]
    assert result["requestStage"] == "active"
    assert info["state"]["paths"] == ["ENGINEERING.local.md", "scripts/work.py", "src/sample.py"]
    assert act(key, "impact")["paths"] == []
    unchanged = act(key, "preview")
    assert unchanged["result"] == "unchanged" and not unchanged["submitted"] and unchanged["passed"] == 0
    path.write_text("value = 2")
    delta = act(key, "impact")
    assert delta["paths"] == ["src/sample.py"] and delta["scope"] == "opening"
    with pytest.raises(desk.Denied):
        act(key, "begin", "--paths", "scripts/second.py")
    assert desk.status()["revision"] == result["revision"]
    assert [e["status"] for e in details(key)["history"]].count("active") == 1


@pytest.mark.parametrize("case", ["private", "stale", "outside", "other_owner"])
def test_bad_begin_does_not_change_registration_or_claim(checkout, monkeypatch, case):
    revision = appoint()
    key = ready(revision)
    ticket = details(key)["ticket"]
    if case == "outside":
        checkout["new"] = "scripts/work.py"
    if case == "other_owner":
        monkeypatch.setenv("CODEX_THREAD_ID", "other")
    with pytest.raises(desk.Denied):
        run("begin", "--expect", revision, "--id", key, "--ticket", "0" * 64 if case == "stale" else ticket,
            "--paths", "data/private.db" if case == "private" else "scripts/work.py")
    assert desk.status()["revision"] == revision
    assert details(key)["ticket"] == ticket and not desk.file(harness.BINDING_FILE).exists()


def test_begin_interrupted_after_plan_can_resume_without_new_revision(checkout, monkeypatch):
    key = ready(appoint())
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError
        patch.setattr(harness, "_persist", fail)
        with pytest.raises(OSError):
            act(key, "begin", "--paths", "scripts/work.py")
    revision = desk.status()["revision"]
    assert run("overview", "--brief")["next"] == "start"
    assert act(key, "start")["requestStage"] == "active"
    assert desk.status()["revision"] == revision


def test_preview_is_targeted_does_not_verify_or_supply_final_evidence(active, checkout, monkeypatch):
    sample(checkout)
    tests = desk.local_path("tests")
    tests.mkdir()
    (tests / "test_sample.py").write_text("pass")
    calls = []

    def record(*args, output=None, **kwargs):
        if args[0] == "pytest":
            calls.append(args)
            output.write(b"=== 4 passed in 0.50s ===\n")

    monkeypatch.setattr(validation, "_python", record)
    before = details(active)["ticket"]
    preview = act(active, "preview")
    assert preview["suite"] == "targeted" and not preview["submitted"]
    assert "tests/test_sample.py" in calls[0] and details(active)["ticket"] == before
    assert run("progress")["status"] == "unknown"
    with pytest.raises(desk.Denied):
        act(active, "finish", *review(preview["candidate"]))
    verified = act(active, "validate")
    assert len(calls) == 2 and "tests/test_sample.py" not in calls[1]
    assert details(active)["receipt"]["validation"]["runId"] == verified["runId"] != preview["runId"]
    assert receive(active)["next"] == "independent_review"
    closed = act(active, "finish", *review(verified["candidate"]))
    assert receive(active)["eventId"] == closed["eventId"]
    assert act(active, "finish")["result"] == "already_closed"
    assert receive(active, "--after", closed["eventId"]) == {"event": "none"}


def test_unmapped_or_unsafe_selection_falls_back_to_full(active, checkout):
    sample(checkout)
    assert incremental.select_tests(["tests/test_unrelated.py", "src/sample.py"]) == ()
    with pytest.raises(desk.Denied):
        act(active, "preview", "--focus", "tests/other.py")
    assert act(active, "preview")["suite"] == "full"
    assert details(active)["receipt"]["status"] == "active"


def test_rework_delta_uses_verified_manifest_including_reversions(active, checkout):
    path = sample(checkout)
    first = act(active, "validate")
    act(active, "rework", "--note", "delta")
    assert receive(active)["event"] == "stale"
    assert act(active, "impact")["paths"] == []
    checkout["new"] = ""
    path.unlink()
    second = act(active, "validate")
    delta = act(active, "impact")
    assert delta["paths"] == ["src/sample.py"] and delta["scope"] == "previous_verify"
    assert delta["baseCandidate"] == first["candidate"] and delta["candidate"] == second["candidate"]


def test_index_or_tampered_baseline_widens_review(active, checkout):
    sample(checkout)
    first = act(active, "validate")
    act(active, "rework", "--note", "delta")
    checkout["staged"] = "src/sample.py"
    assert act(active, "impact")["scope"] == "workspace"
    checkout["staged"] = ""
    desk.file(f"validation-{first['runId']}/manifest.json").write_bytes(b"{}")
    assert act(active, "impact")["paths"] == ["src/sample.py"]


def test_wait_returns_only_terminal_event_and_deduplicates(active, monkeypatch):
    assert receive(active)["event"] == "none"
    calls = []

    def on_wait(seconds):
        calls.append(act(active, "validate", "--manual"))

    monkeypatch.setattr(events.time, "sleep", on_wait)
    signal = receive(active, "--wait", "2")
    assert len(calls) == 1 and signal["event"] == "decision" and signal["next"] == "user_verdict"
    assert signal["eventId"] == calls[0]["eventId"]
    assert receive(active, "--after", signal["eventId"])["event"] == "none"
    with pytest.raises(desk.Denied):
        act(active, "finish", *review(calls[0]["candidate"]))
    assert receive(active) == signal


def test_wait_timeout_and_invalid_cursor(active, monkeypatch):
    clock = iter([1, 3])
    monkeypatch.setattr(events.time, "monotonic", lambda: next(clock))
    assert receive(active, "--wait", "1") == {"event": "timeout"}
    with pytest.raises(desk.Denied):
        receive(active, "--after", "untrusted")


def test_failure_signal_has_no_private_payload_and_no_success(active, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("private-location")
    monkeypatch.setattr(validation, "_python", fail)
    with pytest.raises(desk.Denied):
        act(active, "validate")
    signal = receive(active)
    assert signal["event"] == "failed" and signal["next"] == "inspect_receipt"
    assert "private-location" not in str(signal)
    name = f"{active}.signal.json"
    data = json.loads(desk.file(name).read_bytes())
    desk.save(name, desk.encode(dict(data, note="unexpected")))
    with pytest.raises(desk.Denied, match="invalid local event"):
        receive(active)


def test_signal_failure_preserves_verification(active, monkeypatch):
    def fail(*args):
        raise OSError("private-location")
    monkeypatch.setattr(events, "emit", fail)
    result = act(active, "validate")
    assert result["event"] == "unavailable" and result["requestStage"] == "verify"
    assert receive(active)["event"] == "none"
    assert run("overview")["next"] == "independent_review"


def test_decision_is_consistent_with_receipt_and_not_reissued(active):
    verified = act(active, "verify", "--manual", "--note", "review in person")
    assert receive(active)["event"] == "decision"
    act(active, "verify", "--note", "retry")
    assert receive(active)["eventId"] == verified["eventId"]
    name = f"{active}.signal.json"
    data = json.loads(desk.file(name).read_bytes())
    desk.save(name, desk.encode(dict(data, outcome="independent_review")))
    assert receive(active)["event"] == "stale"


def test_preview_rejects_drift_and_leaves_request_active(active, checkout, monkeypatch):
    path = sample(checkout)

    def mutate(*args):
        path.write_text("value = 3")
        return 2

    monkeypatch.setattr(validation, "run_tests", mutate)
    with pytest.raises(desk.Denied, match="candidate changed"):
        act(active, "preview")
    assert details(active)["receipt"]["status"] == "active"
    assert receive(active)["event"] == "failed"


@pytest.mark.parametrize("rework", [False, True])
def test_new_head_with_empty_worktree_needs_history_and_full_tests(checkout, monkeypatch, rework):
    key = ready(appoint())
    act(key, "begin", "--paths", "src/sample.py")
    old_git = desk.git
    monkeypatch.setattr(desk, "git", lambda *args: "" if args[:1] == ("-c",) else old_git(*args))
    monkeypatch.setattr(validation, "run_tests", lambda folder, tests=(): 9)
    monkeypatch.setattr(validation, "_python", lambda *args: None)
    if rework:
        act(key, "validate")
        act(key, "rework", "--note", "update")
    assert act(key, "preview")["result"] == "unchanged"
    checkout["head"] = "2" * 40
    invoke("plan", "--expect", desk.status()["revision"], "--task", "after commit", "src/sample.py")
    scope = act(key, "impact")
    assert scope["scope"] == "workspace" and scope["requiresHistoryReview"]
    result = act(key, "preview")
    assert result["suite"] == "full" and result["requiresHistoryReview"] and result["passed"] == 9


@pytest.mark.parametrize("verb", ["preview", "validate"])
def test_takeover_during_tests_stops_old_progress_and_signal_writes(active, monkeypatch, verb):
    act(active, "preview")
    signal = desk.file(f"{active}.signal.json")
    original = signal.read_bytes()
    before = []

    def takeover(*args):
        if verb == "validate":
            before.append(desk.file(validation.RECORD).read_bytes())
        with monkeypatch.context() as other:
            other.setenv("CODEX_THREAD_ID", "new-owner")
            appoint(desk.status()["revision"], "takeover")
        return 8

    monkeypatch.setattr(validation, "run_tests", takeover)
    with pytest.raises(desk.Denied):
        act(active, verb)
    assert signal.read_bytes() == original
    assert details(active)["receipt"]["status"] == "active"
    if before:
        assert desk.file(validation.RECORD).read_bytes() == before[0]


def test_review_first_needs_current_preview_and_independent_pass(checkout, monkeypatch):
    key = ready(appoint())
    act(key, "begin", "--review-first", "--paths", "src/sample.py")
    file = sample(checkout)
    tests = desk.local_path("tests")
    tests.mkdir()
    (tests / "test_sample.py").write_text("pass")
    calls = []
    monkeypatch.setattr(validation, "run_tests", lambda folder, tests=(): calls.append(tests) or 1)
    monkeypatch.setattr(validation, "_python", lambda *args: None)
    native = desk.git
    monkeypatch.setattr(desk, "git", lambda *a: "" if a[0] == "-c" else native(*a))
    before = act(key, "preview")

    def options(preview):
        return ["--preview-run", preview["runId"], *review(preview["candidate"])]

    with pytest.raises(desk.Denied):
        act(key, "validate")
    with pytest.raises(desk.Denied):
        act(key, "verify", "--note", "missing")
    with pytest.raises(desk.Denied):
        act(key, "validate", *options(before), "--review-result", "blocked")
    file.write_text("value = 42")
    with pytest.raises(desk.Denied):
        act(key, "validate", *options(before))
    current = act(key, "preview")
    with pytest.raises(desk.Denied):
        act(key, "validate", *options(current), "--preview-run", before["runId"])
    assert calls == [("tests/test_sample.py",)] * 2
    result = act(key, "validate", *options(current))
    assert calls[-1] == () and result["requestStage"] == "verify"
    with pytest.raises(desk.Denied):
        act(key, "finish", *review(result["candidate"]), "--reviewer", "other")
    assert act(key, "finish", *review(result["candidate"]))["requestStage"] == "done"


@pytest.mark.parametrize("verdict", ["manual", "returned"])
def test_unchanged_review_first_can_resubmit_without_reinstating_delegation(checkout, monkeypatch, verdict):
    key = ready(appoint())
    sample(checkout)
    act(key, "begin", "--review-first", "--paths", "src/sample.py")
    monkeypatch.setattr(validation, "run_tests", lambda folder, tests=(): 1)
    monkeypatch.setattr(validation, "_python", lambda *args: None)
    native = desk.git
    monkeypatch.setattr(desk, "git", lambda *a: "" if a[0] == "-c" else native(*a))

    def submit(*extra):
        assert act(key, "preview")["result"] == "unchanged"
        before = act(key, "preview", "--refresh")
        return act(key, "validate", "--preview-run", before["runId"], *review(before["candidate"]), *extra)

    if verdict == "manual":
        assert submit("--manual")["next"] == "user_verdict"
    else:
        assert submit()["next"] == "independent_review"
        change(key, "verdict", "returned", "user found issue", "--by-user")
    act(key, "rework", "--note", "recheck original")
    result = submit()
    assert result["next"] == "user_verdict"
    with pytest.raises(desk.Denied):
        act(key, "finish", *review(result["candidate"]))
