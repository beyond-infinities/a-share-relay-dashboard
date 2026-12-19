"""Offline tests for the single-session engineering controller."""

import pytest

from scripts import agent_coordination as desk
from scripts import harness_orchestrator as harness
from tests.test_agent_coordination import appoint, change, details, example, invoke, checkout


def _args(*argv):
    return harness.parser().parse_args(argv)


def _ready_request():
    key = example("product", "ENHANCEMENT")
    change(key, "triage", "single session scope", "--target", "harness-test")
    change(key, "confirm", "user approved", "--by-user")
    return key


def test_single_session_controller_runs_to_verify_and_is_idempotent(checkout):
    appoint()
    key = _ready_request()
    registration = invoke("status")["revision"]
    ready = details(key)

    started = harness.run(_args("start", "--id", key, "--ticket", ready["ticket"],
                                "--expect", registration))
    assert started["result"] == harness.RESULT_STARTED
    assert started["requestStage"] == "active"
    assert started["runtime"]["requestState"] == "active"
    assert started["runtime"]["dispatchState"] == "started"
    assert started["runtime"]["messageState"] == "delivered"
    assert started["runtime"]["processState"] == "alive"

    with pytest.raises(desk.Denied, match="ticket changed"):
        harness.run(_args("start", "--id", key, "--ticket", ready["ticket"],
                          "--expect", registration))

    repeated = harness.run(_args("start", "--id", key, "--ticket", started["ticket"],
                                 "--expect", registration))
    assert repeated["result"] == harness.RESULT_ALREADY_STARTED

    viewed = harness.run(_args("status"))
    assert viewed["bound"] and viewed["requestId"] == key
    assert viewed["runtime"]["taskId"] == started["taskId"]

    verified = harness.run(_args(
        "verify", "--id", key, "--ticket", started["ticket"],
        "--expect", registration, "--note", "候选差异、离线测试和范围检查已完成"))
    assert verified["result"] == harness.RESULT_VERIFIED
    assert verified["requestStage"] == "verify"
    assert verified["runtime"]["requestState"] == "verify"
    assert verified["runtime"]["dispatchState"] == "completed"
    assert verified["runtime"]["processState"] == "exited"
    assert verified["next"] == "user_verdict"

    with pytest.raises(desk.Denied, match="ticket changed"):
        harness.run(_args(
            "verify", "--id", key, "--ticket", started["ticket"],
            "--expect", registration, "--note", "旧票据不得重复送验"))
    again = harness.run(_args(
        "verify", "--id", key, "--ticket", verified["ticket"],
        "--expect", registration, "--note", "重复查询"))
    assert again["result"] == harness.RESULT_ALREADY_VERIFIED


def test_status_exposes_runtime_orphan_after_binding_save_loss(checkout):
    appoint()
    key = _ready_request()
    registration = invoke("status")["revision"]
    started = harness.run(_args("start", "--id", key, "--ticket", details(key)["ticket"],
                                "--expect", registration))
    desk.file(harness.BINDING_FILE).unlink()
    orphaned = harness.run(_args("status"))
    assert orphaned["next"] == "manual_recovery"
    assert orphaned["orphans"][0]["requestId"] == key
    assert orphaned["orphans"][0]["taskId"] == started["taskId"]


def test_start_resume_after_runtime_event_failure(checkout, monkeypatch):
    appoint()
    key = _ready_request()
    registration = invoke("status")["revision"]
    ticket = details(key)["ticket"]
    original = harness._runtime_event
    failed = {"value": False}

    def fail_once(*args, **kwargs):
        if not failed["value"]:
            failed["value"] = True
            raise desk.Denied("synthetic runtime failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(harness, "_runtime_event", fail_once)
    with pytest.raises(desk.Denied, match="synthetic runtime failure"):
        harness.run(_args("start", "--id", key, "--ticket", ticket, "--expect", registration))
    pending = harness.run(_args("status"))
    assert pending["result"] == "manual_recovery" and pending["next"] == "manual_recovery"
    recovered = harness.run(_args("start", "--id", key, "--ticket", ticket,
                                  "--expect", registration))
    assert recovered["result"] == harness.RESULT_RECOVERED
    assert recovered["requestStage"] == "active"


def test_verify_resume_after_runtime_failure_and_acceptance_ticket_drift(checkout, monkeypatch):
    appoint()
    key = _ready_request()
    registration = invoke("status")["revision"]
    started = harness.run(_args("start", "--id", key, "--ticket", details(key)["ticket"],
                                "--expect", registration))
    original = harness._runtime_event
    failed = {"value": False}

    def fail_once(*args, **kwargs):
        if not failed["value"]:
            failed["value"] = True
            raise desk.Denied("synthetic verify failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(harness, "_runtime_event", fail_once)
    with pytest.raises(desk.Denied, match="synthetic verify failure"):
        harness.run(_args("verify", "--id", key, "--ticket", started["ticket"],
                          "--expect", registration, "--note", "候选已完成"))
    verify_ticket = details(key)["ticket"]
    with pytest.raises(desk.Denied, match="ticket changed"):
        harness.run(_args("verify", "--id", key, "--ticket", started["ticket"],
                          "--expect", registration, "--note", "旧票据不得恢复"))
    recovered = harness.run(_args("verify", "--id", key, "--ticket", verify_ticket,
                                  "--expect", registration, "--note", "恢复 runtime"))
    assert recovered["result"] == harness.RESULT_RECOVERED
    accepted = change(key, "verdict", "accepted", "用户验收通过", "--by-user")
    accepted_view = harness.run(_args("status"))
    assert accepted_view["requestStage"] == "accepted"
    assert accepted_view["ticket"] == accepted["ticket"]
    assert accepted_view["next"] == "close_request"
    invoke("reply", key, "done", "按用户验收关闭", "--expect", registration,
           "--ticket", details(key)["ticket"])
    done_view = harness.run(_args("status"))
    assert done_view["requestStage"] == "done"
    assert done_view["next"] == "select_ready_request"


def test_controller_keeps_one_current_task_and_reuses_binding_after_done(checkout):
    appoint()
    first = _ready_request()
    registration = invoke("status")["revision"]
    first_ready = details(first)
    started = harness.run(_args("start", "--id", first, "--ticket", first_ready["ticket"],
                                "--expect", registration))
    second = _ready_request()
    with pytest.raises(desk.Denied, match="another harness task"):
        harness.run(_args("start", "--id", second, "--ticket", details(second)["ticket"],
                          "--expect", registration))

    verified = harness.run(_args(
        "verify", "--id", first, "--ticket", started["ticket"],
        "--expect", registration, "--note", "完成"))
    accepted = change(first, "verdict", "accepted", "用户验收通过", "--by-user")
    invoke("reply", first, "done", "按用户验收关闭", "--expect", registration,
           "--ticket", details(first)["ticket"])

    reused = harness.run(_args("start", "--id", second, "--ticket", details(second)["ticket"],
                               "--expect", registration))
    assert reused["requestId"] == second and reused["requestStage"] == "active"
    assert reused["taskId"] != verified["taskId"]
