"""Run offline tests in isolated public copies and verify exact node coverage."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from scripts import agent_coordination as desk
from scripts import harness_worktrees as trees
from scripts.harness_shard import partition


SUMMARY = re.compile(rb"=+ (\d+) passed, (\d+) deselected in [0-9.]+s(?: \([0-9:]+\))? =+")


def _sources(snapshot):
    hashes = trees.public_files()
    desk.require(desk.digest(desk.encode(hashes)) == snapshot["public"], "test snapshot changed")
    for entry in snapshot["manifest"]["files"]:
        name, mode = entry[:2]
        if mode is None:
            desk.require(len(entry) == 2 and name not in hashes, "deleted candidate file reappeared")
        else:
            desk.require(len(entry) == 3 and hashes.get(name) == entry[2], "candidate file changed before copying")
    content = {}
    for name, expected in hashes.items():
        data = desk.local_path(name).read_bytes()
        desk.require(desk.digest(data) == expected, "source changed during test snapshot")
        content[name] = data
    return content


def _run(folder, index, jobs, files):
    started = time.monotonic()
    out = folder / f"part-{index}"
    out.mkdir()
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        root = Path(tmp)
        for name, data in files.items():
            target = root / name
            target.parent.mkdir(exist_ok=True, parents=True)
            with target.open("xb") as stream:
                stream.write(data)
        # Missing explicit config is an error in the workspace. Each copy
        # instead gets its own default, empty data directory and test home.
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC", "LANG", "LC_ALL",
        }}
        env.update(COLUMNS="100", PYTHONNOUSERSITE="1", TMP=tmp, TEMP=tmp, TMPDIR=tmp,
                   HOME=tmp, USERPROFILE=tmp, PYTHONDONTWRITEBYTECODE="1")
        with (out / "pytest.log").open("x+b") as log:
            subprocess.run([sys.executable, "-B", str(root / "scripts" / "harness_shard.py"),
                            str(index), str(jobs), str(out)], cwd=root, env=env, timeout=1800,
                           check=True, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            log.seek(max(0, log.tell() - 4096))
            match = SUMMARY.fullmatch(log.read().strip().split(b"\n")[-1])
        report = json.loads((out / "results.json").read_bytes())
        desk.require(match and isinstance(report, dict) and int(match[1]) == len(report["passed"])
                     and int(match[1]) + int(match[2]) == len(report["nodes"]), "incomplete shard summary")
    return dict(report, elapsedMs=int((time.monotonic() - started) * 1000))


def verify_coverage(reports):
    nodes = reports[0]["nodes"]
    desk.require(isinstance(nodes, list) and nodes and all(isinstance(k, str) for k in nodes)
                 and len(nodes) == len(set(nodes)), "invalid full test collection")
    for row, expected in zip(reports, partition(nodes, len(reports)), strict=True):
        desk.require(row["nodes"] == nodes and expected and isinstance(row["passed"], list)
                     and sorted(row["passed"]) == sorted(expected), "shard collection or coverage mismatch")
    return len(nodes)


def run(folder, jobs, snapshot):
    desk.require(type(jobs) is int and 2 <= jobs <= 4, "expected 2 to 4 isolated test jobs")
    files = _sources(snapshot)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(_run, folder, i, jobs, files) for i in range(jobs)]
        reports = [f.result() for f in futures]
    count = verify_coverage(reports)
    with (folder / "shards.json").open("x", encoding="utf8") as output:
        json.dump([dict(passed=len(r["passed"]), elapsedMs=r["elapsedMs"]) for r in reports], output)
    return count
