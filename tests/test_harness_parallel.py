"""Synthetic collections exercise the same partition and coverage gates used by full validation."""

import pytest

from scripts import agent_coordination as desk
from scripts import harness_parallel as parallel
from scripts.harness_shard import partition


NODES = [f"tests/test_{name}.py::test_case[{i}]" for name in
         ("ui_smoke", "quick_sync", "new_module", "history_sync", "harness_review") for i in range(3)]


def examples(jobs):
    return [{"nodes": list(NODES), "passed": selected} for selected in partition(NODES, jobs)]


@pytest.mark.parametrize("jobs", [2, 3, 4])
def test_complete_partition_preserves_order_and_unknown_modules(jobs):
    reports = examples(jobs)
    assert parallel.verify_coverage(reports) == len(NODES)
    assert all(len(row["passed"]) % 3 == 0 for row in reports)


@pytest.mark.parametrize("problem", ["missing", "overlap", "same_length", "collection", "empty", "duplicate"])
def test_reject_partial_or_inconsistent_reports(problem):
    reports = examples(2)
    first, second = reports
    if problem == "missing":
        first["passed"].pop()
    elif problem == "overlap":
        second["passed"].append(first["passed"][0])
    elif problem == "same_length":
        second["passed"][0] = first["passed"][0]
    elif problem == "collection":
        second["nodes"].reverse()
    elif problem == "empty":
        first["nodes"].clear()
    else:
        first["nodes"].append(first["nodes"][0])
    with pytest.raises(desk.Denied):
        parallel.verify_coverage(reports)


@pytest.mark.parametrize("extra", [b", 1 warning", b", 1 skipped", b", 1 failed"])
def test_only_clean_summary_qualifies(extra):
    assert parallel.SUMMARY.fullmatch(b"==== 2 passed, 5 deselected in 1.25s ====")
    assert not parallel.SUMMARY.fullmatch(b"==== 2 passed, 5 deselected" + extra + b" in 1.25s ====")


def test_parallel_run_keeps_logs_and_does_not_accept_one_failed_child(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(parallel, "_sources", lambda snapshot: {})
    def fail(folder, index, jobs, files):
        if index:
            raise subprocess.TimeoutExpired("local tests", 10)
        return examples(jobs)[index]
    monkeypatch.setattr(parallel, "_run", fail)
    with pytest.raises(subprocess.TimeoutExpired):
        parallel.run(tmp_path, 2, {})
    assert not (tmp_path / "shards.json").exists()


@pytest.mark.parametrize("current", [{}, {"a.py": "changed"}, {"a.py": "ok", "extra.py": "new"}])
def test_temporary_changes_cannot_replace_a_reviewed_test_snapshot(monkeypatch, current):
    files = {"a.py": "ok"}
    monkeypatch.setattr(parallel.trees, "public_files", lambda: current)
    original = dict(public=desk.digest(desk.encode(files)), manifest={"files": [["a.py", 1, "ok"]]})
    with pytest.raises(desk.Denied, match="snapshot changed"):
        parallel._sources(original)
    original["public"] = desk.digest(desk.encode(current))
    original["manifest"]["files"].append(["extra.py", None])
    with pytest.raises(desk.Denied, match="candidate file"):
        parallel._sources(original)


def test_deleted_candidate_uses_two_element_manifest_entry(monkeypatch):
    hashes = {}
    monkeypatch.setattr(parallel.trees, "public_files", lambda: hashes)
    snapshot = dict(public=desk.digest(desk.encode(hashes)), manifest={"files": [["removed.py", None]]})
    assert parallel._sources(snapshot) == {}
    hashes["removed.py"] = "restored"
    snapshot["public"] = desk.digest(desk.encode(hashes))
    with pytest.raises(desk.Denied, match="deleted candidate file reappeared"):
        parallel._sources(snapshot)
