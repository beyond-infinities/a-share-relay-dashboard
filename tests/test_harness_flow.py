"""Boundaries between local automation, developer decisions and independent review."""

import pytest

from scripts import agent_coordination as desk
from scripts import harness_orchestrator as controller
from scripts import harness_return, harness_team as team, harness_validation as validation
from tests.test_agent_coordination import appoint, change, checkout, details
from tests.test_harness_pipeline import receive, sample
from tests.test_harness_review import act, ready, run
from tests.test_harness_validation import review


@pytest.fixture
def started(checkout, monkeypatch):
    key = ready(appoint())
    act(key, "begin", "--review-first", "--paths", "src/sample.py")
    source = sample(checkout)
    (desk.ROOT / "tests").mkdir()
    (desk.ROOT / "tests/test_sample.py").write_text("pass")
    calls = []
    monkeypatch.setattr(validation, "run_tests", lambda folder, tests=(): calls.append(tests) or 2)
    monkeypatch.setattr(validation, "_python", lambda *a: None)
    native = desk.git
    monkeypatch.setattr(desk, "git", lambda *a: "" if a[0] == "-c" else native(*a))
    return key, calls, source


def submit(key, packet, *extra):
    return act(key, "validate", "--finish", "--preview-run", packet["runId"],
               *review(packet["candidate"]), *extra)


def test_review_packet_to_one_terminal_event(started):
    key, calls, _ = started
    packet = act(key, "preview", "--for-review")
    assert packet["next"] == receive(key)["next"] == "independent_review"
    assert not packet["submitted"] and packet["scope"] == "opening"
    assert packet["paths"] == ["src/sample.py"] and packet["changedCount"] == 1
    assert packet["baseCandidate"] == controller._load_binding()["openingCandidate"]
    assert packet["candidate"] == act(key, "impact")["candidate"]
    result = submit(key, packet)
    last = receive(key, "--after", packet["eventId"])
    assert result["result"] == "closed" and result["requestStage"] == "done"
    assert result["next"] == last["next"] == "select_ready_request"
    assert last["eventId"] == result["eventId"] and last["ticket"] == result["ticket"]
    assert result["passed"] == 2 and result["candidate"] == packet["candidate"]
    assert result["runId"] in details(key)["receipt"]["review"]["tests"]
    with pytest.raises(desk.Denied):
        submit(key, packet)
    assert calls == [("tests/test_sample.py",), ()]
    assert [r["status"] for r in details(key)["history"]][-2:] == ["verify", "done"]


@pytest.mark.parametrize("error", ["insufficient", "blocked", "changed", "absent"])
def test_no_validation_without_same_version_review(started, error):
    key, calls, source = started
    packet = act(key, "preview", "--for-review")
    if error == "changed":
        source.write_text("value = 2")
    with pytest.raises(desk.Denied):
        if error == "absent":
            act(key, "validate", "--finish")
        else:
            submit(key, packet, "--review-result", error if error != "changed" else "passed")
    assert len(calls) == 1 and details(key)["receipt"]["status"] == "active"


@pytest.mark.parametrize("revoke", ["manual", "returned"])
def test_delegation_cannot_be_restored_by_finish_flag(started, revoke):
    key, calls, source = started
    packet = act(key, "preview", "--for-review")
    if revoke == "returned":
        act(key, "validate", "--preview-run", packet["runId"], *review(packet["candidate"]))
        change(key, "verdict", "returned", "needs a change", "--by-user")
        act(key, "rework", "--note", "correct the issue")
        assert act(key, "preview", "--for-review")["next"] == "continue_in_session"
        source.write_text("value = 3")
        packet = act(key, "preview", "--for-review")
        assert packet["scope"] == "previous_verify"
    final = submit(key, packet, *(["--manual"] if revoke == "manual" else []))
    assert final["requestStage"] == "verify" and final["next"] == "user_verdict"
    assert receive(key)["event"] == "decision" and calls[-1] == ()


def test_close_interrupted_after_verification_never_restarts_tests(started, monkeypatch):
    key, calls, _ = started
    packet = act(key, "preview", "--for-review")
    with monkeypatch.context() as patch:
        patch.setattr(controller, "finish", lambda _: (_ for _ in ()).throw(OSError()))
        with pytest.raises(OSError):
            submit(key, packet)
    assert details(key)["receipt"]["status"] == "verify"
    assert receive(key)["event"] == "stale"
    with pytest.raises(desk.Denied):
        submit(key, packet)
    assert act(key, "finish", *review(packet["candidate"]))["result"] == "closed"
    assert len(calls) == 2


def test_failed_full_validation_does_not_close(started, monkeypatch):
    key, _, _ = started
    packet = act(key, "preview", "--for-review")
    monkeypatch.setattr(validation, "run_tests", lambda folder: 0)
    with pytest.raises(desk.Denied):
        submit(key, packet)
    assert receive(key)["event"] == "failed"
    assert details(key)["receipt"]["status"] == "active"


@pytest.mark.parametrize("case", ["approval", "interfaces", "overlap", "private", "cycle", "stale", "tier"])
def test_prepare_rejects_bad_spec_before_begin(checkout, case):
    revision = appoint()
    key = ready(revision)
    ticket = details(key)["ticket"]
    paths = ["data/private.py" if case == "private" else "src/a.py"]
    args = team.parser().parse_args(["prepare", "--id", key, "--expect", revision,
                                     "--ticket", "0" * 64 if case == "stale" else ticket,
                                     "--tier", "module" if case == "tier" else "parallel",
                                     "--by-user", "--interfaces-ready", "--review-first"])
    args.by_user = case != "approval"
    args.interfaces_ready = case != "interfaces"
    args.paths = ["src/A.py"] if case == "overlap" else []
    with pytest.raises(desk.Denied):
        team.run(args, [dict(id="a", paths=paths, needs=["a"] if case == "cycle" else [])])
    assert desk.status()["revision"] == revision and details(key)["ticket"] == ticket
    assert run("overview", "--brief")["next"] == "start"


def test_worker_return_is_scoped_and_never_overwrites(tmp_path, monkeypatch):
    token = "a" * 32
    root = tmp_path / ".agent-local" / ("wt-" + token) / "job-a"
    (root / "src").mkdir(parents=True)
    (root / "src/a.py").write_bytes(b"pass")
    monkeypatch.chdir(root)
    for args in ([token, "b", "src/a.py"], [token, "a", "../src/a.py"], [token, "a", "src/lost.py"]):
        assert harness_return.main(args) == 1
    args = [token, "a", "src/a.py"]
    assert harness_return.main(args) == 0 and harness_return.main(args) == 1
    assert (root / ".harness-return").read_bytes() == f"{token} a {desk.digest(b'pass')}".encode("ascii")


@pytest.mark.parametrize("interrupted", ["plan", "opening"])
def test_prepare_interruption_preserves_single_active_receipt(checkout, monkeypatch, interrupted):
    from scripts import harness_worktrees as trees

    revision = appoint()
    key = ready(revision)
    spec = [dict(id="a", paths=["src/a.py"])]
    created = []

    def call(operation):
        args = team.parser().parse_args([operation, "--tier", "parallel", "--by-user", "--interfaces-ready",
                                         "--review-first", "--id", key, "--ticket", details(key)["ticket"],
                                         "--expect", desk.status()["revision"]])
        return team.run(args, spec)

    def interrupt_plan(*args):
        raise OSError

    def create(token, jobs, head, files):
        created.append(token)
        if interrupted == "opening":
            raise OSError

    monkeypatch.setattr(trees, "create", create)
    monkeypatch.setattr(trees, "scan", lambda *args: trees.public_files())
    with monkeypatch.context() as patch:
        if interrupted == "plan":
            patch.setattr(team, "_plan", interrupt_plan)
        with pytest.raises(OSError):
            call("prepare")
    assert controller._load_binding()["reviewFirst"]
    with pytest.raises(desk.Denied):
        act(key, "preview", "--for-review")
    with pytest.raises(desk.Denied):
        call("prepare")
    status = call("status")
    if interrupted == "plan":
        assert status["next"] == "plan"
        assert call("plan")["phase"] == "planned"
    else:
        assert status["phase"] == "opening" and "assignments" not in status
        with monkeypatch.context() as patch:
            patch.setattr(trees, "scan", lambda *args: {"src/unexpected.py": "changed"})
            with pytest.raises(desk.Denied, match="interrupted assignment"):
                call("open")
    assert [call("open")["round"]] == created
    assert [event["status"] for event in details(key)["history"]].count("active") == 1


def test_candidate_changed_between_verify_and_close(started, monkeypatch):
    key, calls, source = started
    packet = act(key, "preview", "--for-review")
    execute = validation.execute

    def drift(*args):
        result = execute(*args)
        source.write_text("value = 4")
        return result

    monkeypatch.setattr(validation, "execute", drift)
    with pytest.raises(desk.Denied, match="candidate changed"):
        submit(key, packet)
    assert details(key)["receipt"]["status"] == "verify" and len(calls) == 2


@pytest.mark.parametrize("point", ["before_plan", "after_plan", "different_plan"])
def test_reserved_start_keeps_required_team_and_review(checkout, monkeypatch, point):
    revision = appoint()
    key = ready(revision)
    args = team.parser().parse_args(["prepare", "--tier", "parallel", "--by-user", "--interfaces-ready",
                                     "--review-first", "--id", key, "--ticket", details(key)["ticket"],
                                     "--expect", revision])

    def interrupt(*args):
        raise OSError

    with monkeypatch.context() as patch:
        if point == "before_plan":
            patch.setattr(desk, "register", interrupt)
        else:
            patch.setattr(controller, "_persist", interrupt)
        with pytest.raises(OSError):
            team.run(args, [dict(id="dev", paths=["src/work.py"])])
    assert run("overview", "--brief")["next"] == "recover_start"
    after = desk.status()["revision"]
    assert (after == revision) == (point == "before_plan")
    if point == "different_plan":
        desk.run(desk.parser().parse_args(["plan", "--expect", after, "--task", "other", "src/other.py"]))
        with pytest.raises(desk.Denied, match="reserved registration"):
            act(key, "start")
        assert details(key)["receipt"]["status"] == "ready"
        return
    recovered = act(key, "start")
    assert recovered["revision"] == desk.status()["revision"] != revision
    if point == "after_plan":
        assert after == recovered["revision"]
    binding = controller._load_binding()
    assert binding["teamRequired"] and binding["reviewFirst"] and "pendingPlan" not in binding
    status = team.parser().parse_args(["status", "--id", key, "--expect", recovered["revision"],
                                      "--ticket", recovered["ticket"]])
    assert team.run(status)["phase"] == "unplanned"
    with pytest.raises(desk.Denied, match="missing team plan"):
        act(key, "verify", "--note", "cannot skip team")
    with pytest.raises(desk.Denied, match="missing team plan"):
        act(key, "preview", "--for-review")


def test_no_return_helper_for_case_alias_in_any_round(checkout):
    board = dict(tier="parallel", phase="open", attempts=0, token="b" * 32,
                 files={"scripts/harness_return.py": "unchanged"},
                 jobs=[dict(id="dev", state="open", needs=[], paths=["scripts/Harness_Return.py"])])
    assert "returnArgs" not in team._summary(board)["assignments"][0]
    board["jobs"][0]["state"] = "integrated"
    board["jobs"].append(dict(id="other", state="open", needs=["dev"], paths=["src/a.py"]))
    assert "returnArgs" not in team._summary(board)["assignments"][0]


def test_first_combined_validation_after_legacy_return_requires_user_verdict(checkout, monkeypatch):
    key = ready(appoint())
    act(key, "begin", "--paths", "src/sample.py")
    source = sample(checkout)
    monkeypatch.setattr(validation, "run_tests", lambda folder, tests=(): 1)
    monkeypatch.setattr(validation, "_python", lambda *args: None)
    native = desk.git
    monkeypatch.setattr(desk, "git", lambda *args: "" if args[0] == "-c" else native(*args))
    act(key, "validate")
    change(key, "verdict", "returned", "fix", "--by-user")
    act(key, "rework", "--note", "new version")
    source.write_text("value = 4")
    packet = act(key, "preview", "--for-review")
    result = submit(key, packet)
    assert result["requestStage"] == "verify" and result["next"] == "user_verdict"
    with pytest.raises(desk.Denied, match="not delegated"):
        act(key, "finish", *review(packet["candidate"]))


@pytest.mark.parametrize("stage", ["ready", "active"])
@pytest.mark.parametrize("replace", [False, True])
def test_completed_reservation_is_bound_to_original_registration(checkout, monkeypatch, stage, replace):
    key = ready(appoint())
    advance = controller._advance_start_runtime

    def interrupt(binding, at):
        if at == stage:
            raise OSError
        return advance(binding, at)

    with monkeypatch.context() as patch:
        patch.setattr(controller, "_advance_start_runtime", interrupt)
        with pytest.raises(OSError):
            act(key, "begin", "--review-first", "--paths", "src/work.py")
    binding = controller._load_binding()
    assert binding["phase"] == "reserved" and "pendingPlan" not in binding
    assert details(key)["receipt"]["status"] == stage
    if replace:
        desk.run(desk.parser().parse_args(["plan", "--expect", desk.status()["revision"],
                                          "--task", "unrelated", "src/unrelated.py"]))
        with pytest.raises(desk.Denied, match="reserved registration"):
            act(key, "start")
        assert details(key)["receipt"]["status"] == stage
        assert controller._load_binding() == binding
    else:
        result = act(key, "start")
        assert result["requestStage"] == "active" and result["revision"] == binding["opening"]["registration"]
        assert [e["status"] for e in details(key)["history"]].count("active") == 1
