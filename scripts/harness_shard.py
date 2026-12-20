"""Run one isolated full-collection pytest shard. No authority to submit a receipt."""

import json
import os
from pathlib import Path
import sys


# Relative scheduling hints only. Every unknown module participates as a unit.
# The expensive worktree cases each create a separate function-scoped repository.
COST = {
    "ui_smoke": 60, "quick_sync": 12, "history_sync": 10, "harness_review": 9,
    "data_readiness": 7, "experience_anomaly": 7, "review_intraday": 5, "harness_pipeline": 6,
    "agent_coordination": 5, "harness_validation": 5, "inbox_events": 4,
    "harness_team::test_integration_conflicts_and_resume": 29,
    "harness_team::test_dependency_sees_integrated_parent": 21,
    "harness_team::test_permissions_queue_and_verify_guard": 10,
    "harness_team::test_watch_waits_for_explicit_returns_and_only_checks_once": 18,
    "harness_team::test_prepare_collect_and_next_round": 30,
}


def partition(nodes, jobs):
    groups = {}
    for node in nodes:
        module, _, case = node.partition("::")
        key = module.removeprefix("tests/test_").removesuffix(".py")
        if key == "harness_team":
            key += "::" + case.split("[")[0]
        groups.setdefault(key, []).append(node)
    weights = {k: COST.get(k, max(1, len(v) / 6)) for k, v in groups.items()}
    loads = [0] * jobs
    picked = {}
    for key in sorted(groups, key=lambda k: (-weights[k], k)):
        index = loads.index(min(loads))
        loads[index] += weights[key]
        picked.update(dict.fromkeys(groups[key], index))
    return [[n for n in nodes if picked[n] == i] for i in range(jobs)]


def main(index, jobs, folder):
    sys.path[0] = os.getcwd()
    import pytest

    evidence = dict(nodes=[], passed=[])

    class Selector:
        @pytest.hookimpl(tryfirst=True)
        def pytest_collection_modifyitems(self, config, items):
            evidence["nodes"] = [item.nodeid for item in items]
            selected = set(partition(evidence["nodes"], jobs)[index])
            rest = [item for item in items if item.nodeid not in selected]
            items[:] = [item for item in items if item.nodeid in selected]
            config.hook.pytest_deselected(items=rest)

        def pytest_runtest_logreport(self, report):
            if report.when == "call" and report.passed:
                evidence["passed"].append(report.nodeid)

    status = pytest.main(["-v", "--durations=10", "-p", "no:cacheprovider", "--color=no", "--tb=short",
                          "-o", "addopts=", "--basetemp=" + str(folder / "temp")], plugins=[Selector()])
    if status == 0:
        with (folder / "results.json").open("x", encoding="utf8") as output:
            json.dump(evidence, output)
    return status


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])))
