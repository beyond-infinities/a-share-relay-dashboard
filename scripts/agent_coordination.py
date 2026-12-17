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


def ignored(name):
    try:
        return bool(git("check-ignore", "--", name))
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
                         or name.startswith(("src/", "ui/", "tests/", "scripts/", "docs/",
                                             ".agents/skills/", ".agents/rules/"))),
                    "outside engineering files")
            require(not path.resolve().is_relative_to(cfg.data_dir.resolve()) and not ignored(name),
                    "private or ignored path")


def file(name):
    return local_path(f"{LOCAL}/{name}")


@contextmanager
def exclusive():
    """Lock one byte on a stable file, never the file being replaced."""
    file("write.lock").parent.mkdir(exist_ok=True)
    with file("write.lock").open("a+b") as handle:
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


def run(args):
    require(local_path(".git").is_dir(), "use the primary checkout")
    private(LOCAL + "/")
    file("state.json")  # Check the coordination directory before even listing it.
    cmd = args.command
    if cmd == "status":
        return {"self": session(), **status()}
    if cmd == "inbox":
        return inbox(args)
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
            return register(args)
    if (cmd in ("confirm", "verdict") and args.role == "product"
            and result["status"] in ("ready", "accepted")):
        # The receipt is already committed. Notification failures never roll it back.
        try:
            from scripts import inbox_events
            notice = inbox_events.after_save(args, result)
        except Exception:
            notice = "check_required"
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
