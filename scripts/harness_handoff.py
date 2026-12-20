"""Bounded local wait for explicit, content-bound returns from an open worktree round."""

import time

from scripts import agent_coordination as desk


MARKER = ".harness-return"


def receipt(token, job, hashes):
    """The worker writes this single ASCII line last, without changing its Git index."""
    parts = [token, job["id"], *(hashes[name] for name in job["paths"])]
    return " ".join(parts).encode("ascii")


def check_snapshot(token, job, snapshot, required):
    marker = snapshot.pop(MARKER, None)
    if marker is None and not required:
        return
    desk.require(marker and all(name in snapshot for name in job["paths"]) and
                 marker == desk.digest(receipt(token, job, snapshot)), "missing or stale worktree return")


def wait(board, seconds, current):
    """Never hold the controller lock while waiting. Only the parent can consume a return."""
    desk.require(0 <= seconds <= 1800, "invalid handoff timeout")
    token = board["token"]
    jobs = [j for j in board["jobs"] if j["state"] == "open"]
    desk.require(jobs and not board.get("attempts") and not board.get("watchClaimed"),
                 "automatic check already consumed")
    started = time.monotonic()
    while True:
        arrivals = []
        for job in jobs:
            path = desk.file(f"wt-{token}/job-{job['id']}/{MARKER}")
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            size = len(receipt(token, job, dict.fromkeys(job["paths"], "0" * 64)))
            desk.require(stat.st_size <= size, "invalid return length")
            if stat.st_size == size:
                arrivals.append(stat.st_mtime_ns)
        elapsed = time.monotonic() - started
        if len(arrivals) == len(jobs):
            return dict(waitMs=int(elapsed * 1000), detectedMs=max(0, (time.time_ns() - max(arrivals)) // 1000000))
        if elapsed >= seconds:
            return None
        time.sleep(min(.25, seconds - elapsed))
        desk.require(current(), "worktree round changed during wait")
