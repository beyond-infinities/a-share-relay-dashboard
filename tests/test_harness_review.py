"""Isolated single-session lifecycle, using only synthetic controls and a temporary checkout."""
import pytest

from scripts import agent_coordination as desk
from scripts import harness_orchestrator as harness
from tests.test_agent_coordination import appoint, change, checkout, details, invoke


def run(*args):
    return harness.run(harness.parser().parse_args(args))


def ready(revision, *, delegate=True, key=None):
    key = key or invoke("request", "engineer", "sample", "--expect", revision, "--kind", "TECH",
                        "--priority", "P1", "--blocking", "none", "--expected", "result",
                        "--criteria", "test evidence")["id"]
    change(key, "triage", "scope", "--target", "candidate")
    invoke("confirm", "engineer", key, "confirmed", "--by-user", "--expect", revision,
           "--ticket", details(key)["ticket"], *(["--delegate-review"] if delegate else []))
    return key


def act(key, verb, *args):
    return run(verb, "--id", key, "--expect", invoke("status")["revision"],
               "--ticket", details(key)["ticket"], *args)


def proof(verified):
    return ["--candidate", verified["candidate"], "--reviewer", "qa-run-1",
            "--review-result", "passed", "--test-result", "passed",
            "--evidence", "independent diff review passed", "--tests", "offline passed"]


def test_overview_to_delegated_close_and_next(checkout):
    revision = appoint()
    assert run("overview")["next"] == "idle"
    key = ready(revision)
    assert run("overview")["next"] == "start"
    other = ready(revision)
    assert run("overview")["next"] == "choose_order"
    act(key, "start")
    assert run("overview")["next"] == "continue_in_session"
    verified = act(key, "verify", "--note", "test evidence")
    assert run("overview")["next"] == verified["next"] == "independent_review"
    with pytest.raises(desk.Denied):
        act(key, "finish", *proof(verified)[:-2])
    with pytest.raises(ValueError):
        change(key, "reply", "done", "not authorized by a plain reply", "--expect", revision)
    closed = act(key, "finish", *proof(verified))
    assert closed["phase"] == closed["runtime"]["requestState"] == closed["requestStage"] == "done"
    assert details(key)["receipt"]["by_user"] is False
    assert details(key)["receipt"]["review"]["candidate"] == verified["candidate"]
    assert act(key, "finish")["result"] == "already_closed"
    assert [e["status"] for e in details(key)["history"]].count("done") == 1
    next_up = run("overview")
    assert next_up["next"] == "start" and next_up["requestId"] == other
    assert "summary" not in next_up["open"][0] and not details(other)["receipt"].get("review")
    assert act(other, "start")["requestStage"] == "active"


@pytest.mark.parametrize("mode", ["manual", "previous_consent", "standard"])
def test_personal_verdict_stays_mandatory(checkout, mode):
    revision = appoint()
    key = ready(revision, delegate=mode != "standard")
    if mode == "previous_consent":
        ready(revision, key=key, delegate=False)
    act(key, "start")
    verified = act(key, "verify", "--note", "tested", *(["--manual"] if mode == "manual" else []))
    assert verified["next"] == "user_verdict"
    with pytest.raises(desk.Denied, match="not delegated"):
        act(key, "finish", *proof(verified))
    change(key, "verdict", "accepted", "user approved", "--by-user")
    assert run("overview")["next"] == "close_request"
    assert act(key, "finish")["runtime"]["requestState"] == "done"
    assert "review" not in details(key)["receipt"]


@pytest.mark.parametrize("drift", ["untracked", "tracked", "staged", "removed"])
def test_review_binds_actual_candidate_and_rework_starts_fresh(checkout, drift):
    key = ready(appoint())
    path = desk.ROOT / "src" / "sample.py"
    path.parent.mkdir()
    path.write_text("original")
    checkout["new" if drift == "untracked" else "tracked"] = "src/sample.py\0"
    act(key, "start")
    verified = act(key, "verify", "--note", "tested")
    if drift == "staged":
        checkout["staged"] = "src/sample.py\0"
    elif drift == "removed":
        path.unlink()
    else:
        path.write_text("modified")
    with pytest.raises(desk.Denied, match="candidate changed"):
        act(key, "finish", *proof(verified))
    assert run("overview")["next"] == "rework"
    new = act(key, "rework", "--note", "address mismatch")
    assert new["taskId"] != verified["taskId"] and new["runtime"]["processState"] == "alive"
    second = act(key, "verify", "--note", "retested")
    with pytest.raises(desk.Denied, match="candidate changed"):
        act(key, "finish", *proof(verified))
    assert act(key, "finish", *proof(second))["result"] == "closed"


def test_returned_is_not_automatic_and_start_interruption_recovers(checkout, monkeypatch):
    key = ready(appoint())
    act(key, "start")
    act(key, "verify", "--note", "tested")
    change(key, "verdict", "returned", "user found issue", "--by-user")
    assert run("overview")["next"] == "rework"
    original = harness._persist

    def interrupt(binding, row, phase, expect):
        if phase == "active":
            raise OSError
        original(binding, row, phase, expect)

    with monkeypatch.context() as patch:
        patch.setattr(harness, "_persist", interrupt)
        with pytest.raises(OSError):
            act(key, "rework", "--note", "fix")
    assert run("overview")["next"] == "recover_start"
    assert act(key, "start")["result"] == "recovered"
    assert [e["status"] for e in details(key)["history"]].count("active") == 2
    assert act(key, "verify", "--note", "fixed")["next"] == "user_verdict"


@pytest.mark.parametrize("point", ["accepted", "done", "binding"])
def test_close_recovers_without_repeating_review(checkout, monkeypatch, point):
    key = ready(appoint())
    act(key, "start")
    verified = act(key, "verify", "--note", "tested")
    original = harness._runtime_event

    def interrupt(cas, task, kind, state, **kwargs):
        if state == point:
            raise OSError
        return original(cas, task, kind, state, **kwargs)

    def fail_save(record):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(harness, "_runtime_event", interrupt)
        if point == "binding":
            patch.setattr(harness, "_save_binding", fail_save)
        with pytest.raises(OSError):
            act(key, "finish", *proof(verified))
    assert run("overview")["next"] == "recover_close"
    with pytest.raises(desk.Denied, match="ticket changed"):
        run("finish", "--id", key, "--expect", invoke("status")["revision"], "--ticket", verified["ticket"])
    assert act(key, "finish")["result"] == "recovered"
    assert run("overview")["next"] == "idle"
    assert [e["status"] for e in details(key)["history"]].count("done") == 1


def test_damaged_inbox_and_other_owner_cannot_claim(checkout, monkeypatch):
    key = ready(appoint())
    desk.file("bad.receipt.json").write_bytes(b"{}")
    assert run("overview")["next"] == "inspect_damage"
    with pytest.raises(desk.Denied, match="inspect open"):
        act(key, "start")
    monkeypatch.setenv("CODEX_THREAD_ID", "other")
    assert run("overview")["next"] == "check_registration"
    with pytest.raises(desk.Denied):
        act(key, "start")


@pytest.mark.parametrize("field,value", [("--review-result", "blocked"), ("--test-result", "failed")])
def test_failed_or_absent_results_cannot_close_or_replay(checkout, field, value):
    key = ready(appoint())
    act(key, "start")
    verified = act(key, "verify", "--note", "candidate")
    args = proof(verified)
    position = args.index(field)
    for invalid in (args[:position] + args[position + 2:], args[:position + 1] + [value] + args[position + 2:]):
        with pytest.raises(desk.Denied, match="must both pass"):
            act(key, "finish", *invalid)
        assert details(key)["ticket"] == verified["ticket"]
    act(key, "finish", *args)
    row, journal = desk.request_item(key)
    journal["events"][-1]["review"][field[2:].replace("-", "_")] = value
    with pytest.raises(ValueError, match="must both pass"):
        desk.flow.replay(row, journal)


@pytest.mark.parametrize("verdict", ["accepted", "returned", "done"])
def test_late_verdict_while_verify_projection_interrupted(checkout, monkeypatch, verdict):
    revision = appoint()
    key = ready(revision, delegate=False)
    act(key, "start")

    def interrupt(*args, **kwargs):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(harness, "_runtime_event", interrupt)
        with pytest.raises(OSError):
            act(key, "verify", "--note=--help")
    if verdict == "done":
        change(key, "reply", "done", "accepted directly", "--by-user", "--expect", revision)
    else:
        change(key, "verdict", verdict, "user decision", "--by-user")
    if verdict == "returned":
        result = act(key, "rework", "--note=--help")
        assert result["requestStage"] == "active" and details(key)["receipt"]["note"] == "--help"
        assert act(key, "start")["result"] == "already_started"
        assert [e["status"] for e in details(key)["history"]].count("active") == 2
    else:
        assert act(key, "finish")["runtime"]["requestState"] == "done"
        assert [e["status"] for e in details(key)["history"]].count("done") == 1
    assert [e["status"] for e in details(key)["history"]].count("verify") == 1


@pytest.mark.parametrize("verdict", ["accepted", "returned", "done"])
def test_verdict_between_rework_reservation_and_active(checkout, monkeypatch, verdict):
    revision = appoint()
    key = ready(revision)
    act(key, "start")
    verified = act(key, "verify", "--note", "candidate")
    other = ready(revision)

    def interrupt(*args, **kwargs):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(harness, "_reply", interrupt)
        with pytest.raises(OSError):
            act(key, "rework", "--note", "revise")
    if verdict == "done":
        change(key, "reply", "done", "accepted directly", "--by-user", "--expect", revision)
    else:
        change(key, "verdict", verdict, "user decision", "--by-user")
    if verdict == "returned":
        assert run("overview")["next"] == "recover_start"
        assert act(key, "start")["requestStage"] == "active"
        assert [e["status"] for e in details(key)["history"]].count("active") == 2
        act(key, "verify", "--note", "fixed")
        change(key, "verdict", "accepted", "user approved", "--by-user")
    else:
        assert run("overview")["next"] in ("close_request", "recover_close")
    result = act(key, "finish")
    if verdict != "returned":
        assert result["taskId"] == verified["taskId"]
    assert result["runtime"]["requestState"] == "done"
    assert [e["status"] for e in details(key)["history"]].count("done") == 1
    assert act(other, "start")["requestStage"] == "active"


def test_same_bytes_in_new_round_still_require_new_review(checkout):
    key = ready(appoint())
    act(key, "start")
    first = act(key, "verify", "--note", "candidate")
    act(key, "rework", "--note", "repeat tests")
    second = act(key, "verify", "--note", "repeat")
    assert second["candidate"] != first["candidate"]
    with pytest.raises(desk.Denied, match="candidate changed"):
        act(key, "finish", *proof(first))


def test_batch_ignore_rejects_any_match_with_one_query(checkout, monkeypatch):
    calls = []

    def check_ignore(*args):
        calls.append(args)
        return "src/blocked.py" if "src/blocked.py" in args else ""

    monkeypatch.setattr(desk, "git", check_ignore)
    with pytest.raises(desk.Denied, match="private or ignored"):
        desk.check_paths("engineer", ["src/a.py", "src/blocked.py", "tests/b.py"], desk.write_config())
    assert calls == [("check-ignore", "--", "src/a.py", "src/blocked.py", "tests/b.py")]
