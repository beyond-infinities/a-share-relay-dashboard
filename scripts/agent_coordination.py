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

from src.config import DEFAULT_CONFIG_FILENAME, load_local_config

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ".agent-local"
NOTES = {"product": "DISCUSSIONS.local.md", "review": "TRADING_PRINCIPLES.local.md",
         "sync": "STATUS.local.md", "engineer": "ENGINEERING.local.md"}
SOURCES = ("product", "review", "sync")
STATES = ("active", "deferred", "done")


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
              and re.fullmatch(r"[0-9]{8}\.json", path.name)):
            datetime.strptime(path.stem, "%Y%m%d")
            private(name)
        else:
            require(role == "engineer", "outside this role's scope")
            lower = name.lower()
            require((".local." not in lower or name == "config.local.example.toml")
                    and not lower.endswith((".db", ".duckdb", ".sqlite", ".sqlite3", ".csv", ".xlsx"))
                    and (name in {"AGENTS.md", "GEMINI.md", "DECISIONS.md", "STATUS.md", "README.md",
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


def inbox():
    items, damaged = [], []
    for path in sorted((ROOT / LOCAL).glob("*.request.json")):
        key = path.name.split(".")[0]
        try:
            item = request_item(key)
            receipt = file(f"{key}.receipt.json")
            if receipt.exists():
                reply = parse(receipt.read_bytes(), ("id", "status", "note", "updated", "owner"))
                if reply["id"] != key or reply["status"] not in STATES:
                    raise ValueError("invalid receipt")
                item["receipt"] = reply
            else:
                item["receipt"] = {"status": "pending"}
            items.append(item)
        except (OSError, ValueError, Denied, RecursionError):
            damaged.append(path.name)
    return {"items": sorted(items, key=lambda row: row["created"]), "damaged": damaged}


def request_item(key):
    require(re.fullmatch("[0-9a-f]{32}", key), "invalid request id")
    item = parse(file(f"{key}.request.json").read_bytes(), ("id", "role", "summary", "created"))
    require(item["id"] == key and item["role"] in SOURCES, "invalid request")
    return item


def run(args):
    require(local_path(".git").is_dir(), "use the primary checkout")
    private(LOCAL + "/")
    file("state.json")  # Check the coordination directory before even listing it.
    cmd = args.command
    if cmd == "status":
        return {"self": session(), **status()}
    if cmd == "inbox":
        return inbox()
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
        if cmd == "request":
            require(args.summary.strip(), "empty request")
            key = uuid.uuid4().hex
            save(f"{key}.request.json", encode(dict(id=key, role=args.role,
                                                     summary=args.summary, created=now())))
            return {"id": key}
        if cmd == "reply":
            owner(args)
            request_item(args.id)
            require(args.note.strip(), "receipt needs a note")
            save(f"{args.id}.receipt.json", encode(dict(id=args.id, status=args.status,
                 note=args.note, updated=now(), owner=session())))
            return {"id": args.id, "status": args.status}
        return register(args)


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    for cmd in ("status", "inbox", "check", "audit", "request", "reply",
                "claim", "plan", "release", "takeover", "reset"):
        p = sub.add_parser(cmd)
        if cmd in ("claim", "takeover", "reset"):
            p.add_argument("--by-user", required=True, action="store_true",
                           help="use only on explicit user appointment or reset")
        if cmd not in ("status", "inbox", "request"):
            p.add_argument("--expect", required=cmd != "check", help="previous revision")
        if cmd in ("claim", "plan", "takeover"):
            p.add_argument("--task", required=True)
        if cmd in ("request", "check"):
            p.add_argument("role", choices=SOURCES if cmd == "request" else (*NOTES, "readonly"))
        if cmd in ("check", "claim", "plan", "takeover"):
            p.add_argument("paths", nargs="+", help="exact repository-relative paths with /")
        if cmd == "request":
            p.add_argument("summary")
        if cmd == "reply":
            p.add_argument("id")
            p.add_argument("status", choices=STATES)
            p.add_argument("note")
    return cli


def main():
    args = parser().parse_args()
    try:
        # PowerShell may redirect stdout through a legacy code page.
        print(json.dumps(run(args)))
        return 0
    except (Denied, OSError, ValueError, subprocess.SubprocessError, RecursionError) as exc:
        message = str(exc) if isinstance(exc, Denied) else "check local paths, data and Git status"
        print(json.dumps({"error": message}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
