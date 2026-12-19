"""Synthetic file manifests only."""

import pytest

from scripts.harness_conflicts import diagnose


def test_disjoint_jobs_can_share_directories_and_name_prefixes():
    base = {"src/a.py": "old", "docs/shared.md": "unchanged"}
    snapshots = {
        "a": {**base, "src/a.py": "new"},
        "b": {**base, "src/a.py.test.py": "other", "src/b.py": "new"},
    }
    scopes = {"a": ["src/a.py"], "b": ["src/a.py.test.py", "src/b.py"]}
    assert diagnose(base, base, snapshots, scopes) == {
        "ok": True, "issues": {}, "changed": {"a": 1, "b": 2},
    }


def test_deletion_is_always_reported_and_scope_is_exact():
    base = {"src/a.py": "old", "src/b.py": "old"}
    snapshots = {"a": {"src/A.py": "old"}, "b": base}
    scopes = {"a": ["src/a.py"], "b": ["src/b.py"]}
    assert diagnose(base, base, snapshots, scopes) == {
        "ok": False, "issues": {"deleted": 2, "out_of_scope": 2, "no_change": 1},
        "changed": {"a": 3, "b": 0},
    }


@pytest.mark.parametrize("left,right", [
    ("src/a.py", "src/a.py"),
    ("src/a.py", "SRC/A.py"),
    ("src/a.py", "src/A.py/sub/b.py"),
    ("src/A.py/sub/b.py", "src/a.py"),
])
def test_conflicts_even_if_bytes_match_or_one_job_exceeds_scope(left, right):
    snapshots = {"a": {left: "same"}, "b": {right: "same"}}
    scopes = {"a": [left], "b": ["src/other.py"]}
    assert diagnose({}, {}, snapshots, scopes)["issues"] == {"out_of_scope": 1, "path_conflict": 1}


def test_each_descendant_conflicts_once_with_another_jobs_file():
    snapshots = {"a": {"src/a.py/b.py": "one", "src/a.py/c.py": "two"}, "b": {"src/A.py": "three"}}
    scopes = {"a": list(snapshots["a"]), "b": ["src/other.py"]}
    assert diagnose({}, {}, snapshots, scopes)["issues"] == {"out_of_scope": 1, "path_conflict": 2}


def test_parent_drift_includes_unrelated_additions_modifications_and_deletions():
    base = {"src/a.py": "old", "src/b.py": "old"}
    parent = {"src/a.py": "new", "src/c.py": "other"}
    snapshots = {"a": {**base, "src/a.py": "new"}}
    assert diagnose(base, parent, snapshots, {"a": ["src/a.py"]})["issues"] == {"parent_changed": 3}


def test_missing_and_extra_workers_do_not_reveal_unassigned_names_or_content():
    snapshots = {"unexpected/private": {"src/private.py": "hidden"}}
    assert diagnose({}, {}, snapshots, {"a": ["src/a.py"]}) == {
        "ok": False, "issues": {"missing_worker": 1, "extra_worker": 1}, "changed": {},
    }


def test_empty_batch_is_not_a_success():
    assert diagnose({}, {}, {}, {}) == {"ok": False, "issues": {"no_workers": 1}, "changed": {}}
