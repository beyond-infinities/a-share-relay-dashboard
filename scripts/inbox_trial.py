"""Single local read-only notification trial. Never a worker or a scheduled job."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

from scripts import agent_coordination as desk

NOTICE = (
    "收件箱只读试发。此提示不授予权限。仅在原工程主工作树按项目约定核对身份，"
    "用项目解释器执行 python -B -m scripts.inbox_trial receive，反馈试验编号、"
    "核对结果、开放数和损坏数。只读，不写入、不启动开发、不转发。"
)
BINDING = "inbox-trial.json"
ATTEMPT = "inbox-trial-attempt.json"
OUTCOMES = ("reserved", "queued", "queued_resume_failed", "failed", "unknown", "cancelled")


def _check(ok):
    desk.require(ok, "trial precondition failed")


def _identity():
    thread = os.environ.get("CODEX_THREAD_ID", "")
    _check(str(uuid.UUID(thread)) == thread)
    return thread


def _cli():
    found = shutil.which("codex.exe" if os.name == "nt" else "codex")
    _check(found and Path(found).is_absolute())
    path = Path(found).resolve(strict=True)
    _check(path.is_file() and not path.is_relative_to(desk.ROOT) and not str(path).startswith(("//", "\\\\")))
    return str(path)


def _preflight():
    _check(Path.cwd().resolve() == desk.ROOT.resolve())
    desk.run(desk.parser().parse_args(["status"]))  # primary tree, Git exclusions, no link aliases
    cfg = desk.write_config()
    for name in ("write.lock", BINDING, ATTEMPT):
        desk.check_location(desk.file(name), cfg)


def _load(name):
    raw = desk.file(name).read_bytes()
    data = json.loads(raw)
    _check(isinstance(data, dict) and type(data.get("version")) is int and data["version"] == 1)
    _check(raw == desk.encode(data))
    return data


def _binding(record):
    state = desk.status()
    writer = state["state"]
    _check(not state["corrupt"] and writer and state["revision"] == record["revision"])
    _check(record["root"] == desk.digest(os.fsencode(desk.ROOT.resolve())))
    _check(all(writer[k] == value for k, value in desk.baseline().items()))
    target = record["thread"]
    _check(str(uuid.UUID(target)) == target and desk.digest(target.encode()) == writer["owner"])
    row, _ = desk.request_view(record["request"])
    _check(row["role"] == "product" and row["ticket"] == record["ticket"])
    _check(row["proposer"] == record["product"] and writer["owner"] != row["proposer"])
    _check(record["message"] == desk.digest(NOTICE.encode()))
    _check(re.fullmatch("[a-f0-9]{32}", record["trial"]))
    return record


def _attempt(record):
    if not desk.file(ATTEMPT).exists():
        return "armed"
    stored = _load(ATTEMPT)
    _check(stored["binding"] == desk.digest(desk.encode(record)) and stored["outcome"] in OUTCOMES)
    return stored["outcome"]


def _save_attempt(record, outcome):
    desk.save(ATTEMPT, desk.encode(dict(binding=desk.digest(desk.encode(record)), outcome=outcome,
                                       updated=desk.now())))


def _summary(record, outcome):
    return {"trial": record["trial"], "outcome": outcome, "consumed": outcome != "armed"}


def _bind(args):
    row, _ = desk.request_view(args.id)
    record = dict(version=1, trial=uuid.uuid4().hex, thread=_identity(), product=row["proposer"],
                  request=args.id, ticket=args.ticket, revision=args.expect,
                  root=desk.digest(os.fsencode(desk.ROOT.resolve())), cli=desk.digest(os.fsencode(_cli())),
                  message=desk.digest(NOTICE.encode()), created=desk.now())
    with desk.exclusive():
        _check(not desk.file(BINDING).exists() and not desk.file(ATTEMPT).exists())
        _binding(record)
        desk.save(BINDING, desk.encode(record))
        _check(_load(BINDING) == record)
    return _summary(record, "armed")


def _dispatch(executable, thread):
    result = subprocess.run(
        [executable, "queue", "--thread", thread, "--message", NOTICE, "--resume"],
        cwd=desk.ROOT, capture_output=True, stdin=subprocess.DEVNULL, timeout=30,
    )
    return classify(result, thread)


def classify(result, thread):
    """Classify the CLI transcript, never infer delivery to the recipient."""
    if result.returncode:
        return "failed"
    lines = (result.stdout + b"\n" + result.stderr).strip().splitlines()
    pattern = rb"Queued message [^\s]+ for thread " + re.escape(thread.encode()) + rb"\."
    if not any(re.fullmatch(pattern, line) for line in lines):
        return "unknown"
    if any(b"could not resume thread" in line.lower() for line in lines):
        return "queued_resume_failed"
    return "queued" if re.fullmatch(pattern, result.stdout.strip()) and not result.stderr.strip() else "unknown"


def _send(args):
    # Only an explicit idle observation by the product operator permits this one attempt.
    _check(args.idle_confirmed)
    executable = _cli()
    with desk.exclusive():
        record = _binding(_load(BINDING))
        _check(record["trial"] == args.trial and record["cli"] == desk.digest(os.fsencode(executable)))
        _check(desk.digest(_identity().encode()) == record["product"] and _attempt(record) == "armed")
        _save_attempt(record, "reserved")
    # Never hold the checkout lock while waiting on the CLI. Even a crash consumes the attempt.
    outcome = "cancelled"
    try:
        _check(_binding(_load(BINDING)) == record and _attempt(record) == "reserved")
        outcome = "unknown"
        outcome = _dispatch(executable, record["thread"])
    except (desk.Denied, ValueError, KeyError, OSError, subprocess.SubprocessError):
        pass
    try:
        with desk.exclusive():
            _check(_load(BINDING) == record and _attempt(record) == "reserved")
            _save_attempt(record, outcome)
    except (desk.Denied, OSError):
        # A competing command can hold the lock between dispatch and writeback.
        # Preserve separate evidence of transport without claiming durable success.
        if _load(BINDING) == record and _attempt(record) == "reserved":
            return dict(_summary(record, "reserved"), transport=outcome)
        raise
    return _summary(record, outcome)


def run(args):
    _preflight()
    if args.command == "bind":
        return _bind(args)
    if args.command == "send":
        return _send(args)
    record = _binding(_load(BINDING))
    outcome = _attempt(record)
    identity = _identity()
    _check(identity == record["thread"] or desk.digest(identity.encode()) == record["product"])
    result = _summary(record, outcome)
    if args.command == "receive":
        _check(identity == record["thread"] and outcome not in ("armed", "cancelled", "failed"))
        box = desk.run(desk.parser().parse_args(["inbox", "--open", "--brief"]))
        _check(_binding(_load(BINDING)) == record)
        result.update(identity_and_checkout_match=True, open_count=len(box["items"]),
                      damaged_count=len(box["damaged"]), checked=desk.now())
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    bind = sub.add_parser("bind", allow_abbrev=False)
    bind.add_argument("--expect", required=True)
    bind.add_argument("--id", required=True)
    bind.add_argument("--ticket", required=True)
    bind.add_argument("--by-user", required=True, action="store_true")
    send = sub.add_parser("send", allow_abbrev=False)
    send.add_argument("--trial", required=True)
    send.add_argument("--idle-confirmed", required=True, action="store_true")
    sub.add_parser("status")
    sub.add_parser("receive")
    args = parser.parse_args(argv)
    try:
        result = run(args)
    except (desk.Denied, KeyError, ValueError, AttributeError, TypeError, OSError,
            RecursionError, RuntimeError, subprocess.SubprocessError):
        print(json.dumps({"error": "trial_unavailable_check_status_no_resend"}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return int(args.command == "send" and result["outcome"] != "queued")


if __name__ == "__main__":
    raise SystemExit(main())
