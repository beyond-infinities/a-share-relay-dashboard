"""Read-only candidate identity and routing for one registered engineering session."""

from __future__ import annotations

import argparse
import stat

from scripts import agent_coordination as desk


def candidate(expect: str, task_id: str = "", *, include_paths=False) -> dict:
    """Include the staged blobs, deletions and exact worktree bytes, even for new files."""
    args = desk.parser().parse_args(["audit", "--expect", expect])
    changed = desk.run(args)["changed"]
    staged = desk.git("diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z", "HEAD")
    files = []
    for name in changed:
        path = desk.local_path(name)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            files.append([name, None])
        else:
            desk.require(stat.S_ISREG(mode), "candidate must contain ordinary files")
            files.append([name, mode, desk.digest(path.read_bytes())])
    desk.owner(args)
    manifest = dict(registration=expect, task=task_id, index=staged, files=files)
    digest = desk.digest(desk.encode(manifest))
    result = {"candidate": digest, "changedCount": len(files)}
    if include_paths:
        result.update(paths=changed, manifest=manifest)
    return result


def checked_review(args, row, journal) -> dict:
    desk.require(desk.flow.delegated(journal), "review was not delegated")
    proof = {name: (getattr(args, name, "") or "").strip()
             for name in ("reviewer", "evidence", "tests", "candidate", "review_result", "test_result")}
    if stamp := row["receipt"].get("validation"):
        tests = desk.flow.test_summary(stamp)
        desk.require(proof["tests"] in ("", tests) and proof["test_result"] in ("", "passed"),
                     "test evidence conflicts with validation")
        proof.update(tests=tests, test_result="passed")
    desk.require(proof["review_result"] == proof["test_result"] == "passed",
                 "independent review and tests must both pass")
    desk.require(all(proof.values()), "reviewer, evidence, tests and candidate are required")
    desk.require(row["receipt"].get("candidate") == proof["candidate"], "review candidate changed")
    return proof


def _select(items):
    """Suggest at most one confirmed item. Never pick an order by priority alone."""
    ready = [r for r in items if r["stage"] == "ready"]
    if any(r["stage"] in ("active", "verify", "accepted", "returned") for r in items):
        return {"next": "inspect_inbox"}
    if len(ready) == 1:
        return {"next": "start", "requestId": ready[0]["id"], "ticket": ready[0]["ticket"]}
    if ready:
        return {"next": "choose_order"}
    return {"next": "review_inbox" if items else "idle"}


def overview(view, *, brief=False) -> dict:
    """A single no-write read for the parent. Never expose request bodies or reviewer notes."""
    info = desk.run(desk.parser().parse_args(["status"]))
    owner = bool(info["self"] and info["self"] == (info["state"] or {}).get("owner"))
    result = {"revision": info["revision"], "ownerMatch": owner, "next": "check_registration"}
    if brief:
        result["audited"] = False
    if info["corrupt"] or not owner:
        return result
    # The initial status command guarded this checkout for these read-only projections.
    inbox = desk.inbox(desk.parser().parse_args(["inbox", "--open"]))
    items = [dict(id=r["id"], ticket=r["ticket"], stage=r["receipt"]["status"]) for r in inbox["items"]]
    result.update({"openCount": len(items)} if brief else {"open": items},
                  damagedCount=len(inbox["damaged"]))
    if inbox["damaged"]:
        return result | {"next": "inspect_damage"}
    try:
        sequence = desk._sequence_status()
    except (desk.Denied, OSError, ValueError, KeyError, TypeError):
        return result | {"next": "check_sequence"}
    if sequence.get("current"):
        return result | {"next": "continue_sequence", "requestId": sequence["current"]}
    try:
        current = view(argparse.Namespace(id=None))
    except (desk.Denied, OSError, ValueError, KeyError, TypeError):
        return result | {"next": "manual_recovery"}
    try:
        if brief:
            desk.owner(argparse.Namespace(command="check", expect=info["revision"]))
        else:
            result.update(candidate(info["revision"], current.get("taskId", "")))
    except (desk.Denied, OSError, ValueError):
        return result | {"next": "check_workspace"}
    if not current["bound"]:
        return result | ({"next": "manual_recovery"} if current["orphans"] else _select(items))
    stage = current["requestStage"]
    runtime = current.get("runtime") or {}
    if stage == "done" and current["phase"] == "done" and runtime.get("requestState") == "done":
        return result | _select(items)
    result.update({k: current[k] for k in ("requestId", "ticket", "requestStage", "phase", "next")})
    if stage == "done":
        result["next"] = "recover_close"
    elif current["phase"] == "reserved":
        result["next"] = "close_request" if stage == "accepted" else "recover_start"
    elif not runtime:
        result["next"] = "manual_recovery"
    elif stage == "verify":
        if current["phase"] != "verify":
            result["next"] = "recover_verify"
        elif brief and current.get("candidate"):
            result["next"] = "inspect_candidate"
        elif current.get("candidate") and current["candidate"] != result["candidate"]:
            result["next"] = "rework"
    if any(r["id"] != current["requestId"] and r["stage"] in ("active", "verify", "accepted", "returned")
           for r in items):
        result["next"] = "inspect_inbox"
    return result
