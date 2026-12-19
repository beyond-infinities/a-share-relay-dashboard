"""Advisory only. Compare full file snapshots against previously validated job scopes."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath


def _delta(base, actual):
    """Count a rename as one deletion and one addition."""
    modified = {p for p in base.keys() & actual.keys() if base[p] != actual[p]}
    return modified | (base.keys() ^ actual.keys())


def _conflicts(groups):
    """Count cross-job path pairs, including file/directory collisions in either order."""
    files, directories = Counter(), Counter()
    count = 0
    for paths in groups:
        folded = [PurePosixPath(name.casefold()) for name in paths]
        # Compare only with earlier jobs. Siblings can share a directory.
        for path in folded:
            count += files[path] + directories[path]
            count += sum(files[parent] for parent in path.parents)
        files.update(folded)
        directories.update(parent for path in folded for parent in path.parents)
    return count


def diagnose(
    base: Mapping[str, str],
    parent: Mapping[str, str],
    snapshots: Mapping[str, Mapping[str, str]],
    scopes: Mapping[str, Sequence[str]],
) -> dict:
    """Return counts only. Report job IDs solely for assigned workers with a snapshot."""
    issues = Counter(
        missing_worker=len(scopes.keys() - snapshots.keys()),
        extra_worker=len(snapshots.keys() - scopes.keys()),
        parent_changed=len(_delta(base, parent)),
    )
    if not scopes and not snapshots:
        issues["no_workers"] += 1

    changes = {}
    for key in sorted(scopes.keys() & snapshots.keys()):
        actual = snapshots[key]
        paths = _delta(base, actual)
        changes[key] = paths
        if not paths:
            issues["no_change"] += 1
        issues["deleted"] += len(paths.difference(actual))
        issues["out_of_scope"] += len(paths.difference(scopes[key]))

    issues["path_conflict"] = _conflicts(changes.values())
    counts = dict(+issues)
    return {"ok": not counts, "issues": counts, "changed": {k: len(v) for k, v in changes.items()}}
