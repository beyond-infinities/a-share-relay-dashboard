"""Local, cooperative guardrails for the primary checkout. No background worker."""
import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from scripts import request_flow as flow
from src.config import DEFAULT_CONFIG_FILENAME, load_local_config, tomllib

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ".agent-local"
NOTES = {"product": "DISCUSSIONS.local.md", "review": "TRADING_PRINCIPLES.local.md",
         "sync": "STATUS.local.md", "engineer": "ENGINEERING.local.md"}
# These are delegation targets. Never pass their names to the write commands.
PROFILES = {"relay_pm": "product", "relay_engineer": "engineer", "relay_journal": "review",
            "relay_sync": "sync", "relay_qa": "readonly"}
PROFILE_FILES = {name: f".codex/agents/{name}.toml" for name in PROFILES}


class Denied(Exception):
    """Action did not pass a local coordination check."""


def require(ok, message):
    if not ok:
        raise Denied(message)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def session():
    key = os.environ.get("CODEX_THREAD_ID") or os.environ.get("RELAY_AGENT_SESSION", "")
    return digest(key.encode()) if key.strip() else ""


def git(*args):
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", f"safe.directory={ROOT.as_posix()}", *args],
        cwd=ROOT, capture_output=True, timeout=6, check=True,
    )
    return result.stdout.decode("utf-8")


def baseline():
    return {"branch": git("symbolic-ref", "--short", "HEAD").strip(),
            "head": git("rev-parse", "--verify", "HEAD").strip()}


def local_path(name):
    """Reject aliases even for files that already exist on Windows."""
    path = ROOT
    for part in name.split("/"):
        reserved = re.fullmatch(r"(?i)(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", part)
        require(part and not part.endswith((" ", ".")) and not reserved
                and not re.search(r'[\\:*?"<>|\x00-\x1f]', part), "invalid relative path")
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        require(not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT, "links are not allowed")
        if not stat.S_ISDIR(info.st_mode):
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe file")
    return path


def private(name):
    require(not git("ls-files", "--", name) and ignored(name),
            "private file must be ignored and untracked")


def ignored(*names):
    try:
        return bool(git("check-ignore", "--", *names))
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        return False


def write_config():
    override = os.environ.get("ASHARE_CONFIG_PATH", "").strip()
    path = Path(override).expanduser() if override else ROOT / DEFAULT_CONFIG_FILENAME
    cfg = load_local_config(config_path=path, base_dir=ROOT)
    if not cfg.config_loaded:
        # The app tolerates bad TOML. A guard must not silently drop forbidden paths.
        try:
            path.lstat()
        except FileNotFoundError:
            return cfg
        raise Denied("existing local configuration could not be loaded")
    return cfg


def check_location(path, cfg):
    for blocked in cfg.forbidden_legacy_paths:
        require(not path.resolve().is_relative_to((cfg.repo_root / blocked).resolve()),
                "forbidden local path")


def check_paths(role, names, cfg):
    require(role in NOTES and names, "read-only role or empty scope")
    public = []
    for name in names:
        path = local_path(name)
        check_location(path, cfg)
        require(not path.is_dir(), "only exact files are allowed")
        if name == NOTES[role]:
            private(name)
        elif (role == "review" and path.parent == cfg.data_dir / "review_reports"
              and re.fullmatch(r"[0-9]{8}(?:\.discussion)?\.json", path.name)):
            datetime.strptime(path.name[:8], "%Y%m%d")
            private(name)
        else:
            require(role == "engineer", "outside this role's scope")
            lower = name.lower()
            require((".local." not in lower or name == "config.local.example.toml")
                    and not lower.endswith((".db", ".duckdb", ".sqlite", ".sqlite3", ".csv", ".xlsx"))
                    and (name in PROFILE_FILES.values()
                         or name in {"AGENTS.md", "GEMINI.md", "DECISIONS.md", "STATUS.md", "README.md",
                                  ".gitignore", "app.py", "run.bat", "LICENSE", "requirements.txt",
                                  "config.local.example.toml", ".streamlit/config.toml"}
                         or name.startswith(("src/", "ui/", "frontend/", "tests/", "scripts/", "docs/",
                                             ".agents/skills/", ".agents/rules/"))),
                    "outside engineering files")
            require(not path.resolve().is_relative_to(cfg.data_dir.resolve()), "private or ignored path")
            public.append(name)
    # A single match anywhere in the batch vetoes the entire public scope.
    if public:
        require(not ignored(*public), "private or ignored path")


def file(name):
    return local_path(f"{LOCAL}/{name}")


@contextmanager
def exclusive(lock_name="write.lock"):
    """Lock one byte on a stable file, never the file being replaced."""
    file(lock_name).parent.mkdir(exist_ok=True)
    with file(lock_name).open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Denied("coordination busy, retry after reading status") from exc
        yield  # Closing the handle releases the lock, including on process exit.


def save(name, data):
    target = file(name)
    tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    temp = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def encode(obj):
    return json.dumps({"version": 1, **obj}, ensure_ascii=False, sort_keys=True).encode("utf-8")


def parse(raw, fields):
    obj = json.loads(raw)
    if not (isinstance(obj, dict) and obj.get("version") == 1
            and all(isinstance(obj.get(k), str) for k in fields)):
        raise ValueError("invalid local record")
    return obj


def status():
    try:
        raw = file("state.json").read_bytes()
    except FileNotFoundError:
        return {"revision": "empty", "state": None, "corrupt": False}
    try:
        obj = parse(raw, ("owner", "task", "branch", "head", "updated", "nonce", "action"))
        paths = obj["paths"]
        if not (isinstance(paths, list) and all(isinstance(p, str) for p in paths)
                and re.fullmatch("[a-f0-9]{32}", obj["nonce"])
                and ((re.fullmatch("[a-f0-9]{64}", obj["owner"]) and obj["task"] and paths
                      and obj["action"] in ("claim", "takeover", "plan"))
                     or (not obj["owner"] and not paths and not obj["task"]
                         and obj["action"] in ("release", "reset")))):
            raise ValueError("invalid state")
    except (KeyError, ValueError, RecursionError):
        obj = None
    return {"revision": digest(raw), "state": obj, "corrupt": obj is None}


def current(args):
    info = status()
    require(args.expect == info["revision"], "revision changed, reread status")
    require(not info["corrupt"] or args.command in ("reset", "takeover"),
            "damaged registration needs user-directed recovery")
    return info["state"] or {}


def owner(args):
    state = current(args)
    require(session() and session() == state.get("owner"), "not the current owner")
    require(all(state[k] == v for k, v in baseline().items()), "branch or HEAD changed")
    current(args)
    return state


def register(args):
    cmd = args.command
    state = current(args)
    if cmd in ("plan", "release"):
        require(session() and session() == state.get("owner"), "not the current owner")
    elif cmd == "claim":
        require(not state.get("owner"), "already appointed")
    binding = cmd in ("claim", "takeover", "plan")
    position = baseline() if binding else {"branch": "", "head": ""}
    record = encode(dict(owner=session() if binding else "", task=args.task if binding else "",
                         paths=sorted(set(args.paths)) if binding else [], updated=now(),
                         nonce=uuid.uuid4().hex, action=cmd, **position))
    if args.expect != "empty":
        save(f"history-{args.expect}.bak", file("state.json").read_bytes())
    save("state.json", record)
    return {"revision": digest(record), "owner": session() if binding else ""}


def request_item(key):
    require(flow.valid_id(key), "invalid request id")
    raw = file(f"{key}.request.json").read_bytes()
    item = json.loads(raw)
    require(isinstance(item, dict) and item.get("id") == key, "mismatched request")
    journal = dict(version=2, id=key, request_hash=digest(raw), legacy=None, events=[])
    try:
        data = file(f"{key}.receipt.json").read_bytes()
    except FileNotFoundError:
        data = b""
    else:
        obj = json.loads(data)
        require(isinstance(obj, dict) and obj.get("id") == key, "mismatched receipt")
        if obj.get("version") == 1:
            journal["legacy"] = obj
        else:
            require(obj.get("version") == 2 and obj.get("request_hash") == digest(raw)
                    and "legacy" in obj and obj.get("events"), "invalid receipt history")
            journal = obj
    row = flow.replay(item, journal)
    row["ticket"] = digest((digest(raw) + digest(data)).encode())
    return row, journal

# D13-3 sequence state is private and durable.  Request receipts remain the
# source of truth for each close and claim.  This record only preserves order,
# ticket snapshots and one-shot delivery reservations across restarts.
SEQUENCE_FILE = "inbox-sequence.json"
SEQUENCE_NOTICE = ("工程收件箱事件查收。提示本身不授权。请先按项目约定核对身份、工作树、登记和最新收件箱。"
                   "仅按已确认的需求顺序关闭当前验收项并领取下一项。收到恢复警告或状态不明时先核对回执，禁止重发。")
SEQUENCE_OUTCOMES = ("reserved", "queued", "queued_resume_failed", "failed", "unknown", "cancelled")


def _sequence_digest(kind, key):
    """Return a stable opaque identifier for one sequence edge."""
    return digest(f"D13-3:{kind}:{key}".encode())

def _sequence_load():
    raw = file(SEQUENCE_FILE).read_bytes(); obj = json.loads(raw)
    require(isinstance(obj, dict) and obj.get("version") == 1 and raw == encode(obj), "invalid sequence binding")
    return obj

def _sequence_save(obj):
    save(SEQUENCE_FILE, encode(obj))

def _sequence_validate(record, *, require_owner=True, check_registration=True):
    require(record.get("notice") == digest(SEQUENCE_NOTICE.encode()), "sequence notice changed")
    info = status(); state = info.get("state")
    require(not info["corrupt"] and state, "sequence registration unavailable")
    if check_registration:
        require(info["revision"] == record["revision"], "sequence registration changed")
        require(all(state[k] == v for k, v in record["baseline"].items()) and state["owner"] == record["owner"], "sequence owner changed")
    require(isinstance(record.get("thread"), str)
            and record["thread"] == record["owner"],
            "sequence thread changed")
    if require_owner:
        require(session() == state["owner"], "sequence receiver changed")
    order = record.get("order"); auth = record.get("authorizations"); deliveries = record.get("deliveries")
    binding_revisions = record.get("binding_revisions", [record.get("revision")])
    binding_threads = record.get("binding_threads", [record.get("thread")])
    require(isinstance(order, list) and order and all(flow.valid_id(k) for k in order), "invalid sequence order")
    require(type(record.get("cursor")) is int and 0 <= record["cursor"] <= len(order), "invalid sequence cursor")
    require(isinstance(auth, dict) and set(auth) == set(order) and isinstance(deliveries, dict), "invalid sequence records")
    require(isinstance(binding_revisions, list) and binding_revisions and
            all(isinstance(item, str) and re.fullmatch(r"[a-f0-9]{64}", item) for item in binding_revisions),
            "invalid sequence binding revisions")
    require(isinstance(binding_threads, list) and binding_threads and
            all(isinstance(item, str) and item for item in binding_threads),
            "invalid sequence binding threads")
    for key in order:
        row, journal = request_item(key); expected = auth[key]
        require(expected["target"] == row["plan"]["target"] and expected["role"] == row["role"], "sequence target changed")
        if row["receipt"]["status"] == "ready": require(row["ticket"] == expected["ticket"], "sequence ticket changed")
        require(isinstance(journal.get("events"), list), "invalid sequence history")
    for key, item in deliveries.items():
        require(flow.valid_id(key), "invalid sequence delivery key")
        require(item.get("outcome") in SEQUENCE_OUTCOMES, "invalid sequence delivery")
        require(item.get("taskId") == key and flow.valid_id(item.get("taskId")),
                "invalid sequence delivery task")
        require(re.fullmatch(r"[a-f0-9]{64}", item.get("dispatchId", "")),
                "invalid sequence delivery dispatch")
        require(re.fullmatch(r"[a-f0-9]{64}", item.get("messageId", "")),
                "invalid sequence delivery message")
        require(item.get("threadId") in binding_threads, "invalid sequence delivery thread")
        require(isinstance(item.get("ticket"), str) and item["ticket"],
                "invalid sequence delivery ticket")
        require(item.get("revision") in binding_revisions, "invalid sequence delivery revision")
    for field in ("taskId", "ticket", "threadId", "revision"):
        require(field in record, "invalid sequence controller binding")
    require(record["taskId"] == record["controller"] and flow.valid_id(record["taskId"]),
            "invalid sequence controller task")
    require(record["ticket"] == record["controller_ticket"] and record["ticket"],
            "invalid sequence controller ticket")
    require(record["threadId"] == record["thread"], "invalid sequence controller thread")
    return state


def _sequence_archive(record):
    """Archive a completed sequence before starting a new one."""
    raw = file(SEQUENCE_FILE).read_bytes()
    name = f"{SEQUENCE_FILE}.archive-{digest(raw)[:16]}.json"
    if not file(name).exists():
        save(name, raw)
    return name


def _sequence_user_ready(row, journal):
    events = journal.get("events", [])
    if not events:
        return False
    if row["receipt"]["status"] == "ready":
        return events[-1].get("status") == "ready" and events[-1].get("by_user") is True
    if row["receipt"]["status"] == "active":
        return (len(events) >= 2 and events[-1].get("status") == "active" and
                events[-2].get("status") == "ready" and events[-2].get("by_user") is True)
    return False


def _sequence_rebind(args):
    """Explicitly rebind an active sequence to the current registration."""
    with exclusive():
        record = _sequence_load()
        _sequence_validate(record, require_owner=False, check_registration=False)
        require(record["cursor"] < len(record["order"]), "only an active sequence can be rebound")
        require(not any(item.get("outcome") == "reserved" for item in record["deliveries"].values()),
                "sequence has a reserved delivery")
        state = owner(args)
        current_key = record["order"][record["cursor"]]
        current, _ = request_item(current_key)
        require(current["receipt"]["status"] in ("active", "verify"), "sequence controller is not active")
        prior_revisions = record.get("binding_revisions", [record["revision"]])
        prior_threads = record.get("binding_threads", [record["thread"]])
        old_revision = record["revision"]
        old_thread = record["thread"]
        record["owner"] = state["owner"]
        record["thread"] = state["owner"]
        record["threadId"] = state["owner"]
        record["revision"] = status()["revision"]
        record["binding_revisions"] = list(dict.fromkeys([*prior_revisions, old_revision, record["revision"]]))
        record["binding_threads"] = list(dict.fromkeys([*prior_threads, old_thread, record["thread"]]))
        record["baseline"] = baseline()
        record["controller_ticket"] = current["ticket"]
        record["ticket"] = current["ticket"]
        _sequence_validate(record)
        _sequence_save(record)
        require(_sequence_load() == record, "sequence rebind readback failed")
    return record


def _sequence_start(args):
    """Start a new explicit sequence and archive any completed prior one."""
    require(len(args.order) >= 1 and len(set(args.order)) == len(args.order),
            "sequence order must contain unique IDs")
    with exclusive():
        state = owner(args)
        rows = []
        for key in args.order:
            row, journal = request_item(key)
            rows.append((row, journal))
        first, first_journal = rows[0]
        require(first["receipt"]["status"] == "active" and _sequence_user_ready(first, first_journal),
                "first sequence item must be active from a user-ready request")
        require(first["plan"]["target"].strip().lower() != "backlog", "sequence item has no target")
        for row, journal in rows[1:]:
            require(row["receipt"]["status"] == "ready" and _sequence_user_ready(row, journal),
                    "sequence items after the controller must be user-ready")
            require(row["plan"]["target"].strip().lower() != "backlog", "sequence item has no target")
        if file(SEQUENCE_FILE).exists():
            old = _sequence_load()
            _sequence_validate(old, require_owner=False, check_registration=False)
            require(old["cursor"] >= len(old["order"]), "sequence already active")
            _sequence_archive(old)
        auth = {row["id"]: dict(ticket=row["ticket"], target=row["plan"]["target"], role=row["role"])
                for row, _ in rows}
        revision = status()["revision"]
        record = dict(version=1, owner=state["owner"], thread=state["owner"], threadId=state["owner"],
                      revision=revision, baseline=baseline(), root=digest(os.fsencode(ROOT.resolve())),
                      controller=first["id"], taskId=first["id"], controller_ticket=first["ticket"],
                      ticket=first["ticket"], dispatchId=_sequence_digest("dispatch", first["id"]),
                      messageId=_sequence_digest("message", first["id"]), order=list(args.order), cursor=0,
                      authorizations=auth, deliveries={}, binding_revisions=[revision], binding_threads=[state["owner"]],
                      notice=digest(SEQUENCE_NOTICE.encode()), created=now())
        _sequence_validate(record)
        _sequence_save(record)
        require(_sequence_load() == record, "sequence start readback failed")
    return record

def _sequence_order(row):
    order = [row["id"]]
    for key in row["plan"].get("related", []):
        if key in order: continue
        related, journal = request_item(key)
        stage = related["receipt"]["status"]
        # Related history includes completed prerequisites such as D13-2.
        # They remain evidence in the request journal and are skipped. Only a
        # currently ready, explicitly user-authorized item enters the future
        # sequence. Any other state is left for a human to inspect.
        if stage == "done":
            continue
        require(stage == "ready" and journal["events"][-1]["status"] == "ready"
                and journal["events"][-1].get("by_user") is True,
                "next sequence item is not user-authorized")
        order.append(key)
    return order

def _sequence_arm(result, args):
    if result.get("status") != "active" or not result.get("id"): return None
    row, _ = request_item(result["id"])
    if row["plan"].get("target") != "D13-3" or file(SEQUENCE_FILE).exists(): return None
    require(row["receipt"]["status"] in ("active", "verify"), "D13-3 must be active or verify")
    with exclusive():
        require(not file(SEQUENCE_FILE).exists(), "sequence already armed"); state = owner(args)
        row, _ = request_item(result["id"]); require(row["receipt"]["status"] in ("active", "verify") and row["ticket"] == result["ticket"], "sequence controller changed")
        order = _sequence_order(row); auth = {}
        for key in order:
            item, _ = request_item(key); auth[key] = dict(ticket=item["ticket"], target=item["plan"]["target"], role=item["role"])
        revision = status()["revision"]
        receiver = state["owner"]
        record = dict(version=1, owner=state["owner"], thread=receiver,
                      threadId=receiver, revision=revision,
                      baseline=baseline(), root=digest(os.fsencode(ROOT.resolve())),
                      controller=result["id"], taskId=result["id"],
                      controller_ticket=result["ticket"], ticket=result["ticket"],
                      dispatchId=_sequence_digest("dispatch", result["id"]),
                      messageId=_sequence_digest("message", result["id"]),
                      order=order, cursor=0, authorizations=auth, deliveries={},
                      binding_revisions=[revision], binding_threads=[receiver],
                      notice=digest(SEQUENCE_NOTICE.encode()), created=now())
        _sequence_validate(record); _sequence_save(record); require(_sequence_load() == record, "sequence binding readback failed")
    return record


def _sequence_arm_existing(args):
    """Bind an already-active D13-3 once after a handoff, without a new reply."""
    require(not file(SEQUENCE_FILE).exists(), "sequence already armed")
    matches = []
    for path in sorted((ROOT / LOCAL).glob("*.request.json")):
        key = path.name.split(".")[0]
        if not flow.valid_id(key):
            continue
        try:
            row, _ = request_item(key)
        except (Denied, KeyError, OSError, ValueError):
            continue
        if row["receipt"]["status"] in ("active", "verify") and row["plan"].get("target") == "D13-3":
            matches.append(row)
    require(len(matches) == 1, "one active D13-3 is required")
    row = matches[0]
    result = {"id": row["id"], "ticket": row["ticket"], "status": "active"}
    return _sequence_arm(result, args)


def _sequence_bind_existing(args):
    """Repair a missing handoff binding without changing any request receipt."""
    require(session(), "session required")
    owner(args)
    return _sequence_arm_existing(args)

def _sequence_send(executable, thread):
    result = subprocess.run([executable, "queue", "--thread", thread, "--message", SEQUENCE_NOTICE, "--resume"], cwd=ROOT, capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
    from scripts.inbox_trial import classify
    return classify(result, thread)

def _sequence_after_save(args, result):
    if args.command != "verdict" or args.role != "product" or not file(SEQUENCE_FILE).exists(): return None
    with exclusive():
        record = _sequence_load(); _sequence_validate(record, require_owner=False)
        if record["cursor"] >= len(record["order"]): return None
        key = record["order"][record["cursor"]]; row, _ = request_item(key)
        if key != result["id"] or result["status"] != "accepted": return None
        require(row["receipt"]["status"] == "accepted" and row["ticket"] == result["ticket"], "sequence acceptance changed")
        if key in record["deliveries"]: return "already_reserved"
        from scripts.inbox_trial import _cli
        executable = _cli()
        record["deliveries"][key] = dict(
            taskId=key, dispatchId=_sequence_digest("dispatch", key),
            messageId=_sequence_digest("message", key), threadId=record["thread"],
            ticket=result["ticket"], revision=record["revision"],
            outcome="reserved", updated=now())
        _sequence_save(record)
    outcome = "cancelled"
    try:
        with exclusive(): _sequence_validate(_sequence_load(), require_owner=False)
        outcome = "unknown"; outcome = _sequence_send(executable, record["thread"])
    except (Denied, KeyError, OSError, ValueError, subprocess.SubprocessError): pass
    with exclusive():
        record = _sequence_load(); require(record["deliveries"].get(key, {}).get("outcome") == "reserved", "delivery already resolved")
        record["deliveries"][key].update(outcome=outcome, updated=now()); _sequence_save(record)
    return outcome

def _sequence_claim_next(record):
    while record["cursor"] < len(record["order"]):
        key = record["order"][record["cursor"]]; row, _ = request_item(key)
        if row["receipt"]["status"] == "done": record["cursor"] += 1; continue
        if row["receipt"]["status"] != "ready": return None
        require(row["ticket"] == record["authorizations"][key]["ticket"], "next item ticket changed")
        args = parser().parse_args(["reply", key, "active", "自动接续已确认排期项", "--expect", status()["revision"], "--ticket", row["ticket"]])
        return update_request(args)
    return None

def _sequence_receive(args):
    with exclusive():
        record = _sequence_load(); _sequence_validate(record)
        require(record["thread"] == session(), "sequence receiver changed")
        require(record["cursor"] < len(record["order"]), "sequence is complete"); key = record["order"][record["cursor"]]; row, _ = request_item(key)
        notice = record["deliveries"].get(key); require(key == args.current and row["ticket"] == args.ticket and row["receipt"]["status"] == "accepted" and notice and notice["ticket"] == args.ticket and (args.manual or notice["outcome"] not in ("cancelled", "failed")), "acceptance receipt changed")
        done = parser().parse_args(["reply", key, "done", "用户验收回执已核对，按序接续", "--expect", args.expect, "--ticket", args.ticket]); closed = update_request(done)
        record["cursor"] += 1; next_result = _sequence_claim_next(record); _sequence_save(record)
        return dict(closed, action="closed", next=next_result)

def _sequence_status():
    if not file(SEQUENCE_FILE).exists(): return {"bound": False}
    record = _sequence_load()
    try:
        _sequence_validate(record)
    except Denied as exc:
        if record.get("cursor", 0) < len(record.get("order", [])):
            raise
        _sequence_validate(record, require_owner=False, check_registration=False)
        return {"bound": False, "completed": True, "stale": True, "reason": str(exc),
                "cursor": record["cursor"], "order": record["order"]}
    current = record["order"][record["cursor"]] if record["cursor"] < len(record["order"]) else None
    return dict(bound=True, current=current, cursor=record["cursor"], order=record["order"],
                controller=dict(taskId=record["taskId"], dispatchId=record["dispatchId"],
                                messageId=record["messageId"], threadId=record["threadId"],
                                ticket=record["ticket"], revision=record["revision"]),
                delivery={k: v["outcome"] for k, v in record["deliveries"].items()},
                deliveries=record["deliveries"])


# D13-3-pre runtime ledger.  This is deliberately separate from request
# receipts and sequence notifications.  It records observations made by the
# local runner, never executes a worker, and never infers that an unknown
# process is safe to take over.
RUNTIME_FILE = "runtime-ledger.json"
RUNTIME_OUTCOMES = ("reserved", "starting", "started", "queued", "completed", "failed", "unknown")
RUNTIME_MESSAGES = ("reserved", "queued", "delivered", "failed", "unknown")
RUNTIME_PROCESSES = ("unknown", "starting", "alive", "exited", "lost")
RUNTIME_REQUESTS = ("pending", "ready", "active", "verify", "accepted", "done", "blocked")


def _runtime_transition(kind, current, target):
    allowed = {
        "request": {"pending": {"ready", "active", "blocked"},
                    "ready": {"active", "blocked"},
                    "active": {"verify", "blocked"},
                    "verify": {"active", "accepted", "blocked"},
                    "accepted": {"done", "blocked"},
                    "done": set(), "blocked": set()},
        "dispatch": {"reserved": {"starting", "started", "failed", "unknown"},
                      "starting": {"started", "failed", "unknown"},
                      "started": {"completed", "failed", "unknown"},
                      "failed": {"resume_ready"}, "resume_ready": {"started"},
                      "completed": set(), "unknown": set()},
        "message": {"reserved": {"queued", "failed", "unknown"},
                     "queued": {"delivered", "failed", "unknown"},
                     "failed": {"unknown"}, "delivered": set(), "unknown": set()},
        "process": {"unknown": {"starting", "alive", "exited", "lost"},
                     "starting": {"alive", "exited", "lost"},
                     "alive": {"alive", "exited", "lost"},
                     "exited": set(), "lost": set()},
    }
    require(target == current or target in allowed[kind].get(current, set()),
            f"invalid runtime {kind} transition")


def _runtime_empty():
    return {"version": 1, "revision": 0, "updated": now(), "requests": {},
            "tasks": {}, "dispatches": {}, "messages": {}, "processes": {}, "events": {}}


def _runtime_read():
    try:
        raw = file(RUNTIME_FILE).read_bytes()
    except FileNotFoundError:
        return _runtime_empty()
    try:
        obj = json.loads(raw)
        require(isinstance(obj, dict) and obj.get("version") == 1
                and raw == encode(obj), "invalid runtime ledger")
        require(type(obj.get("revision")) is int and obj["revision"] >= 0,
                "invalid runtime revision")
        for name in ("requests", "tasks", "dispatches", "messages", "processes"):
            require(isinstance(obj.get(name), dict), "invalid runtime records")
        obj.setdefault("events", {})
        require(isinstance(obj["events"], dict), "invalid runtime events")
        for task in obj["tasks"].values():
            task.setdefault("attempts", [])
            if not task["attempts"]:
                task["attempts"].append({"attemptId": "attempt-1", "dispatchId": task["dispatchId"],
                                         "messageId": task["messageId"], "threadId": task["threadId"],
                                         "state": obj["dispatches"].get(task["dispatchId"], {}).get("state", "reserved"),
                                         "created": task.get("created", obj.get("updated", now())),
                                         "updated": task.get("updated", obj.get("updated", now()))})
            task.setdefault("currentAttemptId", task["attempts"][-1]["attemptId"])
            task.setdefault("lateEvents", [])
    except (json.JSONDecodeError, TypeError, KeyError):
        raise Denied("invalid runtime ledger") from None
    return obj


def _runtime_check_ids(record):
    for task_id, task in record["tasks"].items():
        _runtime_id(task_id, "taskId")
        require(task.get("dispatchId") in record["dispatches"], "missing runtime dispatch")
        require(task.get("messageId") in record["messages"], "missing runtime message")
        require(task.get("threadId") in record["processes"], "missing runtime process")


def _runtime_save(record, expected):
    require(record["revision"] == expected, "runtime CAS revision changed")
    record = dict(record, revision=expected + 1, updated=now())
    save(RUNTIME_FILE, encode(record))
    reread = _runtime_read()
    require(reread == record, "runtime ledger readback failed")
    return record


def _runtime_cas(args, record):
    expected = getattr(args, "cas", None)
    require(expected is not None, "runtime CAS token required")
    if expected == "empty":
        expected = "0"
    require(str(record["revision"]) == str(expected), "runtime CAS revision changed")
    return record["revision"]


def _runtime_id(value, label):
    require(isinstance(value, str) and value.strip() and len(value) <= 128,
            f"invalid runtime {label}")
    require(re.fullmatch(r"[A-Za-z0-9._:-]+", value) is not None,
            f"invalid runtime {label}")
    return value


def _runtime_summary(record, task_id):
    task = record["tasks"].get(task_id)
    require(task is not None, "unknown runtime task")
    attempt_id = task.get("currentAttemptId")
    attempt = next((item for item in task.get("attempts", [])
                    if item.get("attemptId") == attempt_id), None)
    dispatch = record["dispatches"].get(task["dispatchId"])
    message = record["messages"].get(task["messageId"])
    process = record["processes"].get(task["threadId"])
    request = record["requests"].get(task["taskId"])
    require(dispatch and message and process and request, "incomplete runtime ledger")
    return {"taskId": task["taskId"], "attemptId": attempt_id,
            "dispatchId": task["dispatchId"],
            "messageId": task["messageId"], "threadId": task["threadId"],
            "requestState": request["state"], "dispatchState": dispatch["state"],
            "messageState": message["state"], "processState": process["state"],
            "attemptState": attempt.get("state") if attempt else None,
            "lastHeartbeat": process.get("lastHeartbeat"),
            "error": task.get("error") or dispatch.get("error") or message.get("error")
            or process.get("error")}


def _runtime_owner_guard():
    info = status()
    state = info.get("state")
    require(not info["corrupt"] and state and session() == state.get("owner"),
            "runtime write requires current engineer")
    require(all(state[k] == v for k, v in baseline().items()),
            "runtime baseline changed")


def _runtime_event_identity(args, record):
    task = record["tasks"].get(args.task_id)
    require(task is not None, "unknown runtime task")
    attempt_id = args.attempt_id or task["currentAttemptId"]
    event_id = _runtime_id(args.event_id or f"{args.kind}:{args.task_id}:{args.state}:{attempt_id}", "eventId")
    event_key = _runtime_id(args.event_key or event_id, "eventKey")
    matches = [item for item in record["events"].values()
               if item.get("eventId") == event_id or item.get("eventKey") == event_key]
    for item in matches:
        same = (item.get("taskId") == args.task_id
                and item.get("attemptId") == attempt_id
                and item.get("kind") == args.kind
                and item.get("state") == args.state
                and item.get("eventKey") == event_key)
        require(same, "runtime event identity conflict")
    return task, attempt_id, event_id, event_key, bool(matches)


def _runtime_validate(record):
    for task_id, task in record["tasks"].items():
        require(task_id == task.get("taskId"), "runtime task id mismatch")
        for field in ("dispatchId", "messageId", "threadId"):
            _runtime_id(task.get(field), field)
        require(task["dispatchId"] in record["dispatches"], "missing runtime dispatch")
        require(task["messageId"] in record["messages"], "missing runtime message")
        require(task["threadId"] in record["processes"], "missing runtime process")
        require(task_id in record["requests"], "missing runtime request state")
        attempts = task.get("attempts", [])
        require(isinstance(attempts, list) and attempts, "missing runtime attempts")
        attempt_ids = set()
        for attempt in attempts:
            attempt_id = _runtime_id(attempt.get("attemptId"), "attemptId")
            require(attempt_id not in attempt_ids, "duplicate runtime attempt")
            attempt_ids.add(attempt_id)
            for field, bucket in (("dispatchId", "dispatches"), ("messageId", "messages"),
                                  ("threadId", "processes")):
                _runtime_id(attempt.get(field), field)
                require(attempt[field] in record[bucket], "missing runtime attempt record")
        require(task.get("currentAttemptId") in attempt_ids, "invalid current runtime attempt")
    for key, item in record["dispatches"].items():
        require(key == item.get("dispatchId") and item.get("state") in RUNTIME_OUTCOMES,
                "invalid runtime dispatch")
    for key, item in record["messages"].items():
        require(key == item.get("messageId") and item.get("state") in RUNTIME_MESSAGES,
                "invalid runtime message")
    for key, item in record["processes"].items():
        require(key == item.get("threadId") and item.get("state") in RUNTIME_PROCESSES,
                "invalid runtime process")
    for key, item in record["requests"].items():
        require(key == item.get("taskId") and item.get("state") in RUNTIME_REQUESTS,
                "invalid runtime request")
    for key, item in record["events"].items():
        require(key == item.get("eventId") and item.get("kind") in ("request", "dispatch", "message", "process"),
                "invalid runtime event")


def _runtime_create(args):
    _runtime_owner_guard()
    with exclusive():
        _runtime_owner_guard()
        record = _runtime_read()
        expected = _runtime_cas(args, record)
        task_id = _runtime_id(args.task_id, "taskId")
        dispatch_id = _runtime_id(args.dispatch_id or uuid.uuid4().hex, "dispatchId")
        message_id = _runtime_id(args.message_id or uuid.uuid4().hex, "messageId")
        thread_id = _runtime_id(args.thread_id or session(), "threadId")
        attempt_id = _runtime_id("attempt-1", "attemptId")
        require(task_id not in record["tasks"], "duplicate runtime task")
        require(dispatch_id not in record["dispatches"], "duplicate runtime dispatch")
        require(message_id not in record["messages"], "duplicate runtime message")
        require(thread_id not in record["processes"], "duplicate runtime process")
        timestamp = now()
        record["requests"][task_id] = {"taskId": task_id, "state": args.request_state,
                                       "updated": timestamp}
        record["tasks"][task_id] = {"taskId": task_id, "dispatchId": dispatch_id,
                                    "messageId": message_id, "threadId": thread_id,
                                    "created": timestamp, "updated": timestamp, "error": args.error,
                                    "currentAttemptId": attempt_id, "attempts": [{
                                        "attemptId": attempt_id, "dispatchId": dispatch_id,
                                        "messageId": message_id, "threadId": thread_id,
                                        "state": "reserved", "created": timestamp,
                                        "updated": timestamp}], "lateEvents": []}
        record["dispatches"][dispatch_id] = {"dispatchId": dispatch_id, "taskId": task_id,
                                              "state": "reserved", "attempt": 1,
                                              "created": timestamp, "updated": timestamp,
                                              "error": args.error}
        record["messages"][message_id] = {"messageId": message_id, "taskId": task_id,
                                           "dispatchId": dispatch_id, "state": "reserved",
                                           "created": timestamp, "updated": timestamp,
                                           "error": args.error}
        record["processes"][thread_id] = {"threadId": thread_id, "taskId": task_id,
                                           "dispatchId": dispatch_id, "state": "unknown",
                                           "lastHeartbeat": None, "created": timestamp,
                                           "updated": timestamp, "error": args.error}
        record["events"][f"create:{task_id}"] = {"eventId": f"create:{task_id}",
                                                  "taskId": task_id, "kind": "dispatch",
                                                  "attemptId": attempt_id, "eventKey": f"create:{task_id}",
                                                  "state": "reserved", "updated": timestamp}
        _runtime_validate(record)
        record = _runtime_save(record, expected)
        return _runtime_summary(record, task_id) | {"revision": record["revision"]}


def _runtime_event(args):
    _runtime_owner_guard()
    with exclusive():
        _runtime_owner_guard()
        record = _runtime_read()
        task, attempt_id, event_id, event_key, duplicate = _runtime_event_identity(args, record)
        if duplicate:
            return _runtime_summary(record, args.task_id) | {"revision": record["revision"],
                                                              "result": "duplicate", "eventId": event_id}
        expected = _runtime_cas(args, record)
        summary = _runtime_summary(record, args.task_id)
        attempt = next((item for item in task["attempts"] if item["attemptId"] == attempt_id), None)
        require(attempt is not None, "unknown runtime attempt")
        if attempt_id != task["currentAttemptId"]:
            timestamp = now()
            task.setdefault("lateEvents", []).append({"eventId": event_id, "attemptId": attempt_id,
                                                       "kind": args.kind, "state": args.state,
                                                       "status": "late", "eventKey": event_key,
                                                       "updated": timestamp})
            record["events"][event_id] = {"eventId": event_id, "taskId": args.task_id,
                                          "attemptId": attempt_id, "eventKey": event_key,
                                          "kind": args.kind, "state": args.state, "status": "late",
                                          "updated": timestamp}
            _runtime_validate(record)
            record = _runtime_save(record, expected)
            return _runtime_summary(record, args.task_id) | {"revision": record["revision"],
                                                              "result": "late", "eventId": event_id}
        require(attempt["dispatchId"] == task["dispatchId"] and attempt["messageId"] == task["messageId"]
                and attempt["threadId"] == task["threadId"], "runtime attempt does not match current")
        timestamp = now()
        if args.kind == "dispatch":
            item = record["dispatches"][task["dispatchId"]]
            require(args.state in RUNTIME_OUTCOMES, "invalid dispatch state")
        elif args.kind == "message":
            item = record["messages"][task["messageId"]]
            require(args.state in RUNTIME_MESSAGES, "invalid message state")
        elif args.kind == "process":
            item = record["processes"][task["threadId"]]
            require(args.state in RUNTIME_PROCESSES, "invalid process state")
        else:
            item = record["requests"][task["taskId"]]
            require(args.state in RUNTIME_REQUESTS, "invalid request state")
        _runtime_transition(args.kind, item["state"], args.state)
        item["state"] = args.state; item["updated"] = timestamp
        attempt["state"] = args.state
        attempt["updated"] = timestamp
        if args.error is not None:
            item["error"] = args.error
            task["error"] = args.error
        if args.kind == "process" and args.heartbeat:
            item["lastHeartbeat"] = args.heartbeat
        if args.kind == "process" and args.state in ("alive", "starting"):
            task["updated"] = timestamp
        record["events"][event_id] = {"eventId": event_id, "taskId": args.task_id,
                                      "attemptId": attempt_id, "eventKey": event_key,
                                      "kind": args.kind, "state": args.state, "status": "recorded",
                                      "updated": timestamp}
        _runtime_validate(record)
        record = _runtime_save(record, expected)
        return _runtime_summary(record, args.task_id) | {"revision": record["revision"]}


def _runtime_reconcile(task_id):
    record = _runtime_read()
    _runtime_validate(record)
    summary = _runtime_summary(record, task_id)
    dispatch_safe = summary["dispatchState"] == "failed"
    process_safe = summary["processState"] in ("starting", "exited")
    message_safe = summary["messageState"] in ("reserved", "failed")
    blocked = (summary["processState"] in ("unknown", "lost")
               or summary["dispatchState"] == "unknown"
               or summary["messageState"] == "unknown"
               or summary["messageState"] in ("queued", "delivered")
               or summary["requestState"] in ("accepted", "done"))
    return summary | {"revision": record["revision"], "safeToResume": bool(dispatch_safe and process_safe
                                                                       and message_safe and not blocked),
                      "automaticTakeover": False,
                      "action": "manual_review" if blocked else ("resume_ready" if dispatch_safe else "observe")}


def _runtime_resume(args):
    _runtime_owner_guard()
    with exclusive():
        _runtime_owner_guard()
        record = _runtime_read(); expected = _runtime_cas(args, record)
        result = _runtime_reconcile(args.task_id)
        require(result["revision"] == expected, "runtime CAS revision changed")
        require(result["safeToResume"], "runtime resume requires known safe state")
        task = record["tasks"][args.task_id]
        old_attempt = next(item for item in task["attempts"]
                           if item["attemptId"] == task["currentAttemptId"])
        next_number = len(task["attempts"]) + 1
        attempt_id = _runtime_id(f"attempt-{next_number}", "attemptId")
        dispatch_id = _runtime_id(f"{task['dispatchId']}-r{next_number}", "dispatchId")
        message_id = _runtime_id(f"{task['messageId']}-r{next_number}", "messageId")
        thread_id = _runtime_id(f"{task['threadId']}-r{next_number}", "threadId")
        timestamp = now()
        record["dispatches"][dispatch_id] = {"dispatchId": dispatch_id, "taskId": args.task_id,
                                              "attemptId": attempt_id, "state": "starting",
                                              "attempt": next_number, "created": timestamp,
                                              "updated": timestamp, "error": None}
        record["messages"][message_id] = {"messageId": message_id, "taskId": args.task_id,
                                           "dispatchId": dispatch_id, "attemptId": attempt_id,
                                           "state": "reserved", "created": timestamp,
                                           "updated": timestamp, "error": None}
        record["processes"][thread_id] = {"threadId": thread_id, "taskId": args.task_id,
                                           "dispatchId": dispatch_id, "attemptId": attempt_id,
                                           "state": "starting", "lastHeartbeat": None,
                                           "created": timestamp, "updated": timestamp, "error": None}
        task["dispatchId"] = dispatch_id; task["messageId"] = message_id; task["threadId"] = thread_id
        task["currentAttemptId"] = attempt_id
        task["error"] = None
        task["attempts"].append({"attemptId": attempt_id, "dispatchId": dispatch_id,
                                  "messageId": message_id, "threadId": thread_id,
                                  "state": "starting", "created": timestamp, "updated": timestamp,
                                  "fromAttemptId": old_attempt["attemptId"]})
        record["events"][f"resume:{args.task_id}:{attempt_id}"] = {
            "eventId": f"resume:{args.task_id}:{attempt_id}", "taskId": args.task_id,
            "attemptId": attempt_id, "eventKey": f"resume:{args.task_id}:{attempt_id}",
            "kind": "dispatch", "state": "starting", "status": "recorded", "updated": timestamp}
        _runtime_validate(record)
        record = _runtime_save(record, expected)
        return _runtime_summary(record, args.task_id) | {"revision": record["revision"],
                                                          "executed": False,
                                                          "automaticTakeover": False,
                                                          "result": "resumed"}


def primary(key, source):
    """Follow duplicate chains without recursive calls or changing a second file."""
    seen = {source}
    while True:
        require(key not in seen, "duplicate cycle")
        seen.add(key)
        row, _ = request_item(key)
        if row["receipt"]["status"] != "duplicate":
            return {"id": key, "status": row["receipt"]["status"],
                    "note": row["receipt"].get("note", ""), "target": row["plan"]["target"]}
        key = row["receipt"]["duplicate_of"]


def request_view(key):
    """Resolve the same primary chain before serving either read-only view."""
    row, journal = request_item(key)
    if row["receipt"]["status"] == "duplicate":
        row["primary"] = primary(row["receipt"]["duplicate_of"], key)
    return row, journal


def inbox(args):
    items, damaged = [], []
    if args.id:
        require(flow.valid_id(args.id), "invalid request id")
        paths = [file(f"{args.id}.request.json")]
    else:
        folder = ROOT / LOCAL
        paths = sorted(folder.glob("*.request.json"))
        # A missing original must never silently hide its surviving history.
        for receipt in sorted(folder.glob("*.receipt.json")):
            key = receipt.name.removesuffix(".receipt.json")
            if not flow.valid_id(key) or not (folder / f"{key}.request.json").exists():
                damaged.append(receipt.name)
    for path in paths:
        key = path.name.split(".")[0]
        try:
            require(path.name == f"{key}.request.json", "invalid request filename")
            row, journal = request_view(key)
            stage = row["receipt"]["status"]
            if args.id:
                row.update(history=journal["events"], legacy=journal["legacy"])
            if args.open and stage in ("done", "duplicate"):
                continue
            if (args.source and args.source != row["role"]) or (args.stage and args.stage != stage):
                continue
            if any(getattr(args, f) and getattr(args, f) != row["plan"][f]
                   for f in (*flow.CHOICES, "target")):
                continue
            items.append(row)
        except (OSError, ValueError, Denied, RecursionError):
            if args.id:
                raise Denied("missing or damaged request or primary") from None
            damaged.append(path.name)
    items.sort(key=lambda row: (row["plan"]["priority"] or "Z", row["created"], row["id"]))
    if args.brief:
        items = [dict(id=r["id"], role=r["role"], summary=r["summary"][:100],
                      stage=r["receipt"]["status"],
                      **{k: r["plan"][k] for k in (*flow.CHOICES, "target")}) for r in items]
    return {"items": items, "damaged": damaged}


def update_request(args):
    actor = session()
    require(actor, "session required")
    if getattr(args, "role", "engineer") == "engineer":
        owner(args)
    if args.command == "request":
        key = uuid.uuid4().hex
        save(f"{key}.request.json", encode(flow.intake(args, key, actor, now())))
    else:
        key = args.id
        row, journal = request_item(key)
        require(args.ticket == row["ticket"], "ticket changed, reload inbox --id")
        change = flow.event(args, row, actor, now())
        journal["events"].append(change)
        flow.replay(row, journal)
        if args.command == "duplicate":
            primary(args.primary, key)
        if args.command == "triage":
            for related in change["plan"]["related"]:
                request_item(related)
        save(f"{key}.receipt.json", encode(journal))
    result, _ = request_item(key)
    return {"id": key, "ticket": result["ticket"], "status": result["receipt"]["status"]}


def profiles(args):
    """Inspect local files only. Actual discovery and invocation belong to Codex."""
    require(tomllib is not None, "TOML reader unavailable")
    result = {"profiles": []}
    for name in ([args.name] if args.name else PROFILES):
        path = local_path(PROFILE_FILES[name])
        config = tomllib.loads(path.read_text(encoding="utf-8"))
        flags = {"apps", "plugins", "memories", "request_permissions_tool"}
        if name in ("relay_pm", "relay_journal", "relay_sync"):
            flags.add("shell_tool")
        instructions = config.get("developer_instructions")
        require(set(config) == {"name", "description", "developer_instructions", "features"}
                and config["name"] == name and isinstance(config["description"], str)
                and config["description"].strip() and isinstance(instructions, str)
                and "只读" in instructions and "父会话" in instructions
                and isinstance(config["features"], dict) and set(config["features"]) == flags
                and all(v is False for v in config["features"].values()),
                f"unexpected role configuration for {name}")
        result["profiles"].append(dict(name=name, role=PROFILES[name], access="readonly",
                                       description=config["description"]))
    if args.id:
        item, _ = request_view(args.id)
        result["request"] = dict(id=item["id"], source=item["role"], stage=item["receipt"]["status"],
                                 **{k: item["plan"][k] for k in flow.CHOICES})
    return result


def require_primary_checkout():
    require(local_path(".git").is_dir(), "use the primary checkout")
    private(LOCAL + "/")
    file("state.json")  # Check the coordination directory before even listing it.


def runtime_status(task_id=None):
    record = _runtime_read()
    _runtime_validate(record)
    if task_id:
        return _runtime_summary(record, task_id) | {"revision": record["revision"]}
    return {"revision": record["revision"], "tasks": [
        _runtime_summary(record, key) for key in sorted(record["tasks"])]}


def run(args):
    require_primary_checkout()
    cmd = args.command
    if cmd == "status":
        return {"self": session(), **status()}
    if cmd == "inbox":
        return inbox(args)
    if cmd == "sequence-status":
        return _sequence_status()
    if cmd == "sequence-bind-existing":
        cfg = write_config()
        check_location(local_path(LOCAL), cfg)
        owner(args)
        try:
            return {"sequence": {"bound": True, **_sequence_bind_existing(args)}}
        except (Denied, KeyError, ValueError, OSError) as exc:
            return {"sequence": {"bound": False,
                                  "error": f"{type(exc).__name__}: {exc}"}}
    if cmd in ("sequence-rebind", "sequence-start"):
        cfg = write_config()
        check_location(local_path(LOCAL), cfg)
        owner(args)
        try:
            result = _sequence_rebind(args) if cmd == "sequence-rebind" else _sequence_start(args)
            return {"sequence": {"bound": True, **result}}
        except (Denied, KeyError, ValueError, OSError) as exc:
            return {"sequence": {"bound": False,
                                  "error": f"{type(exc).__name__}: {exc}"}}
    if cmd == "sequence-receive":
        return _sequence_receive(args)
    if cmd == "runtime-status":
        return runtime_status(args.task_id)
    if cmd == "runtime-reconcile":
        return _runtime_reconcile(args.task_id)
    if cmd == "runtime-create":
        return _runtime_create(args)
    if cmd == "runtime-event":
        return _runtime_event(args)
    if cmd == "runtime-resume":
        return _runtime_resume(args)
    if cmd == "roles":
        return profiles(args)
    cfg = write_config()
    check_location(local_path(LOCAL), cfg)
    if cmd == "check":
        check_paths(args.role, args.paths, cfg)
        if args.role == "engineer":
            scope = owner(args)["paths"]
            require(set(args.paths) <= set(scope), "file not in the registered task")
        return {"allowed": True}
    if cmd == "audit":
        scope = owner(args)["paths"]
        require(not git("ls-files", "--unmerged"), "unresolved Git conflicts")
        changed = set()
        for query in (("diff", "--name-only", "-z", "--no-renames", "HEAD"),
                      ("diff", "--cached", "--name-only", "-z", "--no-renames"),
                      ("ls-files", "--others", "--exclude-standard", "-z")):
            changed.update(filter(None, git(*query).split("\0")))
        require(changed <= set(scope), "out-of-scope changes, inspect git status -uall")
        check_paths("engineer", scope, cfg)
        current(args)
        return {"changed": sorted(changed)}
    if cmd in ("claim", "plan", "takeover"):
        require(session() and args.task.strip(), "session and task required")
        check_paths("engineer", args.paths, cfg)
    with exclusive():
        if cmd in ("request", "triage", "confirm", "duplicate", "verdict", "reply"):
            result = update_request(args)
        else:
            result = register(args)
    if cmd == "plan" and args.task.strip().startswith("D13-3"):
        try:
            args.expect = result["revision"]
            result["sequence"] = {"bound": True, **_sequence_arm_existing(args)}
        except (Denied, KeyError, ValueError, OSError) as exc:
            result["sequence"] = {"bound": False,
                                    "error": f"{type(exc).__name__}: {exc}"}
    if cmd == "reply" and getattr(args, "status", None) == "active":
        # D13-3 becomes the durable controller only after its active receipt
        # is saved.  Fail closed if a related item is no longer user-ready.
        try:
            _sequence_arm(result, args)
        except (Denied, KeyError, ValueError, OSError):
            # The request itself is already durable.  A missing binding is
            # recoverable by the engineer, while no extra receipt is guessed.
            pass
    if (cmd in ("confirm", "verdict") and args.role == "product"
            and result["status"] in ("ready", "accepted")):
        # The receipt is already committed. Notification failures never roll it back.
        try:
            from scripts import inbox_events
            notice = inbox_events.after_save(args, result)
        except Exception:
            notice = "check_required"
        try:
            sequence_notice = _sequence_after_save(args, result)
            if sequence_notice is not None:
                notice = sequence_notice if notice is None else {"pilot": notice, "sequence": sequence_notice}
        except Exception:
            notice = "check_required" if notice is None else {"pilot": notice, "sequence": "check_required"}
        if notice is not None:
            result["notice"] = notice
    return result


def request_commands(sub):
    for cmd in ("inbox", "request", "triage", "confirm", "duplicate", "verdict", "reply"):
        p = sub.add_parser(cmd)
        if cmd == "inbox":
            view = p.add_mutually_exclusive_group()
            view.add_argument("--id", help="show one ticket and its full history")
            view.add_argument("--brief", action="store_true", help="compact list for handoffs")
            p.add_argument("--open", action="store_true", help="omit done and duplicate items")
            p.add_argument("--source", choices=flow.SOURCES)
            p.add_argument("--stage", choices=("pending", *flow.FROM))
        elif cmd == "verdict":
            p.add_argument("role", choices=("product",))
        elif cmd != "reply":
            p.add_argument("role", choices=flow.SOURCES if cmd == "request" else flow.PLANNERS)
        if cmd == "confirm":
            p.add_argument("--delegate-review", action="store_true",
                           help="explicit user delegation for this proposal only")
        if cmd != "inbox":
            p.add_argument("--expect", help="mandatory registration revision for engineer")
        if cmd in ("request", "triage", "inbox"):
            for field, choices in flow.CHOICES.items():
                p.add_argument("--" + field, choices=choices)
        if cmd in ("inbox", "triage"):
            p.add_argument("--target", help="version, hotfix identifier or backlog")
        if cmd in ("request", "triage"):
            for field in ("steps", "expected", "criteria"):
                p.add_argument("--" + field)
        if cmd == "triage":
            p.add_argument("--related", nargs="*", help="replace linked IDs, omit IDs to clear")
        if cmd == "request":
            p.add_argument("summary")
        elif cmd != "inbox":
            p.add_argument("id")
            if cmd == "reply":
                p.add_argument("status", choices=flow.REPLIES)
            if cmd == "verdict":
                p.add_argument("status", choices=("accepted", "returned"))
            if cmd == "duplicate":
                p.add_argument("primary")
            p.add_argument("note")
            p.add_argument("--ticket", help="required current ticket from inbox")
            p.add_argument("--by-user", action="store_true", help="only for explicit user decisions")


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    request_commands(sub)
    roles = sub.add_parser("roles", help="inspect local Codex role files without invoking agents")
    roles.add_argument("name", nargs="?", choices=PROFILES)
    roles.add_argument("--id", help="include only non-narrative request metadata")
    sub.add_parser("sequence-status")
    bind = sub.add_parser("sequence-bind-existing", allow_abbrev=False)
    bind.add_argument("--expect", required=True)
    rebind = sub.add_parser("sequence-rebind", allow_abbrev=False)
    rebind.add_argument("--expect", required=True)
    rebind.add_argument("--by-user", required=True, action="store_true")
    start = sub.add_parser("sequence-start", allow_abbrev=False)
    start.add_argument("--expect", required=True)
    start.add_argument("--by-user", required=True, action="store_true")
    start.add_argument("--order", nargs="+", required=True)
    seq = sub.add_parser("sequence-receive", allow_abbrev=False)
    for name in ("expect", "current", "ticket"):
        seq.add_argument("--" + name, required=True)
    seq.add_argument("--manual", action="store_true")
    sub.add_parser("runtime-status").add_argument("--task-id")
    rec = sub.add_parser("runtime-reconcile", allow_abbrev=False)
    rec.add_argument("--task-id", required=True)
    create = sub.add_parser("runtime-create", allow_abbrev=False)
    create.add_argument("--cas", required=True)
    create.add_argument("--task-id", required=True)
    create.add_argument("--request-state", choices=RUNTIME_REQUESTS, default="pending")
    create.add_argument("--dispatch-id")
    create.add_argument("--message-id")
    create.add_argument("--thread-id")
    create.add_argument("--error")
    event = sub.add_parser("runtime-event", allow_abbrev=False)
    event.add_argument("--cas", required=True)
    event.add_argument("--task-id", required=True)
    event.add_argument("--kind", choices=("request", "dispatch", "message", "process"), required=True)
    event.add_argument("--state", required=True)
    event.add_argument("--event-id")
    event.add_argument("--event-key")
    event.add_argument("--attempt-id")
    event.add_argument("--heartbeat")
    event.add_argument("--error")
    resume = sub.add_parser("runtime-resume", allow_abbrev=False)
    resume.add_argument("--cas", required=True)
    resume.add_argument("--task-id", required=True)
    for cmd in ("status", "check", "audit",
                "claim", "plan", "release", "takeover", "reset"):
        p = sub.add_parser(cmd)
        if cmd in ("claim", "takeover", "reset"):
            p.add_argument("--by-user", required=True, action="store_true",
                           help="use only on explicit user appointment or reset")
        if cmd != "status":
            p.add_argument("--expect", required=cmd != "check", help="previous revision")
        if cmd in ("claim", "plan", "takeover"):
            p.add_argument("--task", required=True)
        if cmd == "check":
            p.add_argument("role", choices=(*NOTES, "readonly"))
        if cmd in ("check", "claim", "plan", "takeover"):
            p.add_argument("paths", nargs="+", help="exact repository-relative paths with /")
    return cli


def main():
    args = parser().parse_args()
    try:
        # PowerShell may redirect stdout through a legacy code page.
        print(json.dumps(run(args)))
        return 0
    except (Denied, OSError, ValueError, subprocess.SubprocessError, RecursionError) as exc:
        message = str(exc) if isinstance(exc, (Denied, flow.Invalid)) else "check local paths, data and Git status"
        print(json.dumps({"error": message}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
