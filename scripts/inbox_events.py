"""Local, opt-in delivery for a single approved pilot. No polling or execution of ticket text."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

from scripts import agent_coordination as desk
from scripts import inbox_trial as trial

BINDING = "inbox-events.json"
STAGES = ("ready", "active", "verify", "accepted", "done")
NOTICES = ("ready", "accepted")
NOTICE = (
    "工程收件箱事件查收。提示本身不授权。仅限原工程主写，先按项目约定核对原工作树、"
    "当前登记、用户原授权和最新收件箱。用项目解释器运行 python -B -m scripts.inbox_events status，"
    "按 docs/INBOX_NOTIFICATION.md 的事件接续流程核对绑定的唯一试点。"
    "只有 receive 成功领取 start 时才按既有授权串行开发该试点、离线测试、独立复核并提交 verify 等待验收。"
    "accepted 仅收尾，其他状态不重复开工。不处理其他需求，不碰实库，不启用定时任务，不发布。"
)


def _require(ok):
    desk.require(ok, "event binding or stage changed")


def _name(stage):
    _require(stage in NOTICES)
    return f"inbox-events-{stage}.json"


def _preflight():
    _require(Path.cwd().resolve() == desk.ROOT.resolve())
    desk.run(desk.parser().parse_args(["status"]))
    cfg = desk.write_config()
    for name in ("write.lock", BINDING, *map(_name, NOTICES)):
        desk.check_location(desk.file(name), cfg)


def _digest(text):
    return desk.digest(text.encode())


def _validate(record):
    """Validate the exact proposed history prefix and the only permitted suffix."""
    info = desk.status()
    writer = info["state"]
    _require(not info["corrupt"] and writer and info["revision"] == record["revision"])
    _require(record["root"] == desk.digest(os.fsencode(desk.ROOT.resolve())))
    _require(all(writer[k] == v for k, v in desk.baseline().items()))
    thread = record["thread"]
    _require(str(uuid.UUID(thread)) == thread and _digest(thread) == writer["owner"])
    pm = record["product"]
    _require(pm != writer["owner"] and _digest(trial._identity()) in (pm, writer["owner"]))
    _require(record["notice"] == _digest(NOTICE))
    parent, _ = desk.request_item(record["controller"])
    _require(parent["ticket"] == record["controller_ticket"] and parent["proposer"] == pm)
    _require(parent["receipt"]["status"] == "active" and parent["receipt"]["actor"] == writer["owner"])
    pilot, journal = desk.request_item(record["pilot"])
    _require(pilot["role"] == parent["role"] == "product" and pilot["proposer"] == pm)
    _require(pilot["id"] in parent["plan"]["related"] and parent["id"] in pilot["plan"]["related"])
    _require(pilot["plan"]["target"] == parent["plan"]["target"] != "backlog")
    events = journal["events"]
    n = record["prefix"]
    _require(type(n) is int and 0 < n <= len(events) and events[n - 1]["status"] == "proposed")
    _require(events[n - 1]["actor"] == pm and events[n - 1]["role"] == "product")
    prefix = desk.encode(dict(journal, events=events[:n]))
    _require(_digest(journal["request_hash"] + desk.digest(prefix)) == record["proposal"])
    suffix = events[n:]
    _require(tuple(e["status"] for e in suffix) == STAGES[:len(suffix)])
    for event in suffix:
        if event["status"] in NOTICES:
            _require(event["role"] == "product" and event["actor"] == pm and event["by_user"] is True)
        else:
            _require(event["role"] == "engineer" and event["actor"] == writer["owner"])
    return pilot


def _transport(record):
    executable = trial._cli()
    _require(record["cli"] == desk.digest(os.fsencode(executable)))
    return executable


def _arm(args):
    with desk.exclusive():
        desk.owner(args)
        _require(not any(desk.file(name).exists() for name in (BINDING, *map(_name, NOTICES))))
        pilot, journal = desk.request_item(args.pilot)
        _require(pilot["ticket"] == args.proposal and pilot["receipt"]["status"] == "proposed")
        record = dict(version=1, thread=trial._identity(), product=pilot["proposer"],
                      revision=args.expect, controller=args.controller, controller_ticket=args.ticket,
                      pilot=args.pilot, proposal=args.proposal, prefix=len(journal["events"]),
                      root=desk.digest(os.fsencode(desk.ROOT.resolve())), notice=_digest(NOTICE),
                      cli=desk.digest(os.fsencode(trial._cli())), created=desk.now())
        _validate(record)
        desk.save(BINDING, desk.encode(record))
        _require(trial._load(BINDING) == record)
    return _status(record)


def _delivery(record, stage):
    name = _name(stage)
    if not desk.file(name).exists():
        return None
    item = trial._load(name)
    _require(item["binding"] == desk.digest(desk.encode(record)) and item["stage"] == stage
             and item["outcome"] in trial.OUTCOMES)
    return item


def _status(record):
    pilot = _validate(record)
    # A CLI upgrade can disable new sends without invalidating a saved receipt.
    try:
        _transport(record)
        transport_match = True
    except (desk.Denied, OSError, RuntimeError):
        transport_match = False
    stage = pilot["receipt"]["status"]
    deliveries = {s: _delivery(record, s) for s in NOTICES}
    return dict(controller=record["controller"], pilot=pilot["id"], stage=stage,
                registration_match=True, caller="engineer" if desk.session() != record["product"] else "product",
                transport_match=transport_match,
                can_trigger=transport_match and stage == "proposed" and not any(deliveries.values()),
                delivery={s: item["outcome"] if item else None for s, item in deliveries.items()})


def _current(record, stage, ticket):
    _require(record == trial._load(BINDING))
    row = _validate(record)
    _require(desk.session() == record["product"] and row["ticket"] == ticket
             and row["receipt"]["status"] == stage)


def _send(executable, thread):
    result = subprocess.run(
        [executable, "queue", "--thread", thread, "--message", NOTICE, "--resume"],
        cwd=desk.ROOT, capture_output=True, stdin=subprocess.DEVNULL, timeout=30,
    )
    return trial.classify(result, thread)


def after_save(args, result):
    """Called only after a durable PM transition and release of the receipt lock."""
    if not desk.file(BINDING).exists():
        return None
    record = trial._load(BINDING)
    if result["id"] != record["pilot"]:
        return None
    _preflight()
    stage, ticket = result["status"], result["ticket"]
    _require((args.command, args.role, stage) in {("confirm", "product", "ready"),
                                                  ("verdict", "product", "accepted")})
    _require(args.by_user and args.id == record["pilot"])
    if stage == "ready":
        _require(args.ticket == record["proposal"])
    with desk.exclusive():
        _current(record, stage, ticket)
        if _delivery(record, stage):
            return "already_reserved"
        executable = _transport(record)
        claim = dict(binding=desk.digest(desk.encode(record)), stage=stage, ticket=ticket,
                     outcome="reserved", updated=desk.now())
        desk.save(_name(stage), desk.encode(claim))
    # A lock timeout, crash, or ambiguous CLI response must never replay a send.
    outcome = "cancelled"
    try:
        _current(record, stage, ticket)
        _require(_delivery(record, stage) == dict(version=1, **claim))
        outcome = "unknown"
        outcome = _send(executable, record["thread"])
    except (desk.Denied, ValueError, OSError, subprocess.SubprocessError):
        pass
    with desk.exclusive():
        _require(record == trial._load(BINDING) and _delivery(record, stage) == dict(version=1, **claim))
        desk.save(_name(stage), desk.encode(dict(claim, outcome=outcome, updated=desk.now())))
    return outcome


def _receive(args):
    """The request journal itself is the persistent single-consumer claim."""
    with desk.exclusive():
        desk.owner(args)
        record = trial._load(BINDING)
        row = _validate(record)
        stage = row["receipt"]["status"]
        _require(record["thread"] == trial._identity() and row["id"] == args.pilot)
        _require(row["ticket"] == args.ticket and stage == args.stage)
        notice = _delivery(record, stage)
        if notice is not None:
            _require(notice["ticket"] == row["ticket"])
        _require(args.manual or (notice and notice["outcome"] not in ("cancelled", "failed")))
        start = stage == "ready"
        source = "人工查收" if args.manual else "收到事件提示后查收"
        note = source + ("，已按已有授权领取唯一试点。" if start else "，按用户验收回执关闭试点，不重复开发。")
        reply = desk.parser().parse_args(["reply", row["id"], "active" if start else "done", note,
                                          "--expect", args.expect, "--ticket", args.ticket])
        result = desk.update_request(reply)
        return dict(result, action="start" if start else "closed", manual=args.manual)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    arm = sub.add_parser("arm", allow_abbrev=False)
    for name in ("expect", "controller", "ticket", "pilot", "proposal"):
        arm.add_argument("--" + name, required=True)
    arm.add_argument("--by-user", action="store_true", required=True)
    receive = sub.add_parser("receive", allow_abbrev=False)
    for name in ("expect", "pilot", "ticket"):
        receive.add_argument("--" + name, required=True)
    receive.add_argument("--stage", choices=NOTICES, required=True)
    receive.add_argument("--manual", action="store_true", help="record explicit manual fallback")
    args = parser.parse_args(argv)
    try:
        _preflight()
        if args.command == "arm":
            result = _arm(args)
        elif args.command == "receive":
            result = _receive(args)
        else:
            result = _status(trial._load(BINDING))
    except (desk.Denied, KeyError, ValueError, AttributeError, TypeError, OSError,
            RecursionError, RuntimeError, subprocess.SubprocessError):
        print(json.dumps({"error": "check_binding_status_and_latest_receipt"}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
