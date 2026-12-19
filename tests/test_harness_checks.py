"""Synthetic checks for the worktree test summary."""

import pytest

from scripts.harness_checks import summarize


def _round(token="round-a", job="a"):
    check = dict(passed=4, elapsedMs=12, suite="targeted", logId="log-a")
    return dict(token=token, checks={job: check}, elapsedMs=15, attempts=1)


def test_final_attempts_count_executions_and_separate_wall_time():
    first = _round()
    first["checks"]["b"] = dict(passed=4, elapsedMs=10, suite="full", logId="log-b")
    first["attempts"] = 2
    second = _round("round-b", "c")
    second.update(attempts=3, elapsedMs=18)
    assert summarize([first, second]) == dict(
        rounds=2, jobs=3, passed=12, failedJobs=0, retries=3,
        wallMs=33, workerMs=34, peakJobs=2, ok=True,
    )


def test_empty_history_has_no_success():
    assert summarize([]) == dict(
        rounds=0, jobs=0, passed=0, failedJobs=0, retries=0,
        wallMs=0, workerMs=0, peakJobs=0, ok=False,
    )


def test_zero_passed_counts_as_failed_even_if_later_round_passes():
    first = _round()
    first["checks"]["a"].update(passed=0, elapsedMs=0)
    result = summarize([first, _round("round-b", "b")])
    assert result["passed"] == 4
    assert result["failedJobs"] == 1
    assert result["ok"] is False


@pytest.mark.parametrize("second", [_round("round-a", "b"), _round("round-b", "a")])
def test_duplicate_round_or_job_rejected(second):
    with pytest.raises(ValueError, match="duplicate"):
        summarize([_round(), second])


@pytest.mark.parametrize("rounds", [
    (), [None], [{}], [dict(_round(), checks={})], [dict(_round(), checks=[])],
    [_round(token=" ")], [_round(job=1)], [dict(_round(), attempts=0)],
    [dict(_round(), attempts=True)], [dict(_round(), elapsedMs=-1)],
])
def test_invalid_rounds(rounds):
    with pytest.raises(ValueError):
        summarize(rounds)


@pytest.mark.parametrize("change", [
    dict(passed=True), dict(passed=-1), dict(passed="2"), dict(elapsedMs=1.5),
    dict(suite="private-suite"), dict(suite=[]), dict(logId=None),
])
def test_invalid_check_does_not_echo_input(change):
    row = _round()
    row["checks"]["a"].update(change)
    with pytest.raises(ValueError) as error:
        summarize([row])
    assert all(value not in str(error.value) for value in ("private-suite", "round-a", "log-a"))
