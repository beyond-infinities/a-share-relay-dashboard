"""Aggregate final worktree checks without retaining task, round or log identifiers."""


def _identifier(value: object) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError("invalid check identifier")
    return value


def _count(value: object, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError("invalid check count or duration")
    return value


def summarize(rounds: list[dict]) -> dict[str, int | bool]:
    """Count test executions, including overlap between suites, on each last attempt."""
    if type(rounds) is not list:
        raise ValueError("expected a list of check rounds")

    tokens, jobs = set(), set()
    passed = failed = retries = wall_ms = worker_ms = peak = 0
    for row in rounds:
        if type(row) is not dict or row.keys() != {"token", "checks", "elapsedMs", "attempts"}:
            raise ValueError("invalid check round")
        token = _identifier(row["token"])
        if token in tokens:
            raise ValueError("duplicate check round")
        tokens.add(token)
        checks = row["checks"]
        if type(checks) is not dict or not checks:
            raise ValueError("expected a nonempty set of checks")
        peak = max(peak, len(checks))
        retries += _count(row["attempts"], minimum=1) - 1
        wall_ms += _count(row["elapsedMs"])

        for job, check in checks.items():
            if _identifier(job) in jobs:
                raise ValueError("duplicate check job")
            jobs.add(job)
            if type(check) is not dict or check.keys() != {"passed", "elapsedMs", "suite", "logId"}:
                raise ValueError("invalid job check")
            if type(check["suite"]) is not str or check["suite"] not in ("targeted", "full"):
                raise ValueError("invalid check suite")
            _identifier(check["logId"])
            count = _count(check["passed"])
            passed += count
            failed += int(count == 0)
            worker_ms += _count(check["elapsedMs"])

    return dict(rounds=len(rounds), jobs=len(jobs), passed=passed, failedJobs=failed,
                retries=retries, wallMs=wall_ms, workerMs=worker_ms, peakJobs=peak,
                ok=bool(jobs) and failed == 0)
