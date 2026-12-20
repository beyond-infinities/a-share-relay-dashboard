"""Deterministic selection of at most two disjoint jobs from one approved request."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from scripts import agent_coordination as desk


TIERS = ("small", "module", "parallel", "architecture")
STATES = ("waiting", "open", "passed", "integrated")
ID = re.compile(r"[a-z][a-z0-9_-]{0,23}")
ROOTS = ("scripts/", "src/", "tests/", "docs/", "ui/", "frontend/src/")
EXTENSIONS = {".py", ".md", ".ts", ".tsx", ".css", ".js", ".jsx"}


def route(tier, interfaces_ready=False):
    desk.require(tier in TIERS, "unknown work tier")
    if tier == "small":
        return "solo"
    if tier == "module":
        return "solo_review"
    return "worktrees" if interfaces_ready else "agree_interfaces"


def _safe_file(name):
    desk.require(isinstance(name, str) and name.startswith(ROOTS)
                 and PurePosixPath(name).suffix in EXTENSIONS
                 and re.fullmatch(r"[a-zA-Z0-9_./-]+", name)
                 and all(part and not part.startswith(".") and not part.endswith(".")
                         and part.lower() not in ("data", "node_modules", "__pycache__")
                         for part in name.split("/"))
                 and ".local." not in name.lower(), "invalid worker file")
    desk.local_path(name)


def declared_jobs(spec, parent=()):
    """Validate a complete, explicit declaration before changing the registration."""
    desk.require(isinstance(spec, list) and spec, "specify a nonempty task list")
    jobs, taken = {}, {name.casefold() for name in parent}
    for item in spec:
        desk.require(isinstance(item, dict) and set(item) <= {"id", "paths", "needs"}, "invalid task")
        key, paths, needs = item.get("id"), item.get("paths"), item.get("needs", [])
        desk.require(isinstance(key, str) and ID.fullmatch(key) and key not in jobs, "invalid or repeated task id")
        desk.require(isinstance(paths, list) and paths and isinstance(needs, list)
                     and all(isinstance(k, str) for k in needs) and len(needs) == len(set(needs)),
                     "invalid paths or dependencies")
        for name in paths:
            _safe_file(name)
            folded = name.casefold()
            desk.require(folded not in taken, "overlapping worker file")
            desk.require(not any(folded.startswith(p + "/") or p.startswith(folded + "/") for p in taken),
                         "worker file/directory collision")
            taken.add(folded)
        jobs[key] = dict(id=key, paths=sorted(paths), needs=needs, state="waiting")
    pending = list(jobs)
    ordered = []
    while pending:
        ready = [key for key in pending if set(jobs[key]["needs"]) <= set(ordered)]
        desk.require(ready, "unknown or cyclic dependency")
        ordered.extend(ready)
        pending = [key for key in pending if key not in ready]
    return [jobs[key] for key in ordered]


def parse_jobs(spec, allowed):
    jobs = declared_jobs(spec)
    desk.require(all(p in allowed for job in jobs for p in job["paths"]), "unregistered worker file")
    return jobs


def ready(jobs):
    done = {job["id"] for job in jobs if job["state"] == "integrated"}
    if any(job["state"] in ("open", "passed") for job in jobs):
        return []
    return [job for job in jobs if job["state"] == "waiting" and set(job["needs"]) <= done][:2]
