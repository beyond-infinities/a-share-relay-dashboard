"""Local Git worktrees with private refs and a byte-for-byte public project snapshot."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from scripts import agent_coordination as desk
from scripts import harness_queue as queue


def _git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_ALLOW_PROTOCOL="file", GIT_OPTIONAL_LOCKS="0")
    process = subprocess.run(["git", "-c", f"safe.directory={root.as_posix()}", "-c", "core.hooksPath=" + os.devnull,
                              "-c", "core.longpaths=true", *args], cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=60, check=True)
    return process.stdout.decode("utf-8").strip()


def folder(token):
    desk.require(desk.flow.valid_id(token), "invalid worktree run")
    path = desk.file("wt-" + token)
    desk.check_location(path, desk.write_config())
    return path


def directory(token, key):
    desk.require(desk.flow.valid_id(token) and isinstance(key, str) and queue.ID.fullmatch(key), "invalid worker")
    return desk.file("wt-" + token + "/job-" + key)


def branch(token, key):
    return f"harness/{token}/{key}"


def fingerprint(path):
    return desk.digest(path.read_bytes())


def public_files():
    """Only tracked and audited, non-ignored public paths. Do not walk the private directory."""
    files = {}
    cfg = desk.write_config()
    names = set(desk.git("ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0"))
    for name in sorted(names - {""}):
        path = desk.local_path(name)
        if not path.exists():
            continue
        desk.check_location(path, cfg)
        lower = name.lower()
        desk.require(path.is_file() and not path.resolve().is_relative_to(cfg.data_dir.resolve())
                     and not lower.startswith(("data/", ".agent-local/", ".venv/"))
                     and not lower.endswith((".db", ".sqlite", ".sqlite3", ".duckdb", ".csv", ".xlsx"))
                     and not any(p.startswith(".env") for p in lower.split("/"))
                     and (".local." not in lower or name == "config.local.example.toml"),
                     "unexpected private or non-file path in snapshot")
        files[name] = fingerprint(path)
    return files


def create(token, jobs, head, files):
    """No commits, remotes, index writes or worktree registrations in the original Git repository."""
    root = folder(token)
    desk.require(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head), "invalid Git baseline")
    root.mkdir()
    store = root / "base.git"
    _git(root, "init", "--bare", "--quiet", "base.git")
    _git(store, "fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules",
         desk.ROOT.as_posix(), f"{head}:refs/heads/source")
    for job in jobs:
        key = job["id"]
        target = directory(token, key)
        _git(store, "worktree", "add", "--quiet", "--no-checkout", "-b", branch(token, key),
             target.as_posix(), head)
        _git(target, "read-tree", "HEAD")
        for name in files:
            source = desk.local_path(name)
            output = target / name
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as stream:
                stream.write(source.read_bytes())
            if os.name != "nt":
                output.chmod(stat.S_IMODE(source.stat().st_mode) & 0o777)
        desk.require(scan(token, key, head) == files, "snapshot changed during worktree creation")


def scan(token, key, head):
    """Include even ignored outputs. Never follow worker-created links or trust another Git index."""
    root = folder(token)
    target = directory(token, key)
    metadata = desk.file(f"wt-{token}/job-{key}/.git")
    expected = root / "base.git" / "worktrees" / ("job-" + key)
    pointer = metadata.read_text(encoding="utf-8").strip()
    desk.require(pointer.startswith("gitdir: ") and Path(pointer[8:]) == expected,
                 "worktree registration changed")
    desk.require(_git(target, "symbolic-ref", "--short", "HEAD") == branch(token, key)
                 and _git(target, "rev-parse", "HEAD") == head, "worker branch or HEAD changed")
    _git(target, "diff", "--cached", "--quiet", "HEAD")
    files = {}
    pending = [target]
    while pending:
        for child in pending.pop().iterdir():
            if child == metadata:
                continue
            relative = child.relative_to(target).as_posix()
            path = desk.file(f"wt-{token}/job-{key}/{relative}")
            if path.is_dir():
                pending.append(path)
            else:
                files[relative] = fingerprint(path)
    return files


def apply_file(name, content, before):
    """Crash-safe per file. A resumed integration rechecks already written bytes."""
    path = desk.local_path(name)
    desk.require(path.parent.is_dir(), "missing integration directory")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            path = desk.local_path(name)
            if before is None:
                desk.require(not path.exists(), "new file already exists")
                if os.name == "nt":
                    temp.rename(path)
                else:
                    os.link(temp, path)
            else:
                desk.require(fingerprint(path) == before, "integration target changed")
                temp.chmod(stat.S_IMODE(path.stat().st_mode))
                os.replace(temp, path)
        finally:
            handle.close()
            temp.unlink(missing_ok=True)
