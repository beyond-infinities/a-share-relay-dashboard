"""Opt-in local runner. No scheduler registration, trade import or delivery on import."""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from hashlib import sha256
import json
import os
import re

from src.config import LocalConfig
from src.experience_readonly import load_day_data_readonly
from src.fetcher import get_trade_calendar
from src.quick_sync import _checked_config, coverage_gaps
from src.sync_target import read_target_evidence
from src.review_draft import generate_review_draft, load_review_draft
from src.review_files import read_json, review_path, write_json
from src.review_report import _valid_date
from src.review_schedule import CST, due_dates, sync_day, verified
from src.sync_jobs import _lock_stores


def _check_record(record, day, stores):
    if (record.keys() != {"version", "day", "stores", "stage", "job", "issues", "revision", "prior_jobs"}
            or type(record["version"]) is not int or record["version"] != 1
            or record["day"] != day or record["stores"] != stores
            or record["stage"] not in ("syncing", "blocked", "synced", "done")
            or not isinstance(record["prior_jobs"], list)
            or not all(isinstance(job, str) and re.fullmatch("[a-zA-Z0-9_-]{1,96}", job)
                       for job in record["prior_jobs"])
            or not isinstance(record["issues"], list)
            or not all(isinstance(x, str) and re.fullmatch("[a-z0-9_]+", x) for x in record["issues"])
            or not isinstance(record["job"], str) or not re.fullmatch("[a-zA-Z0-9_-]{0,96}", record["job"])
            or (record["stage"] in ("synced", "done") and not record["job"])
            or not isinstance(record["revision"], str)
            or not re.fullmatch("[a-f0-9]{64}" if record["stage"] == "done" else "", record["revision"])):
        raise ValueError("invalid_checkpoint")


def _process(cfg: LocalConfig, day: str, retry: bool) -> dict:
    path = review_path(cfg, day + ".automation.json")
    stores = sha256(json.dumps([str(p.resolve()) for p in (cfg.market_db_path, cfg.history_db_path)]).encode()).hexdigest()
    record = read_json(path)
    if record is not None:
        _check_record(record, day, stores)
    else:
        record = dict(version=1, day=day, stores=stores, stage="new", prior_jobs=[], job="", issues=[], revision="")

    def checkpoint(stage, **values):
        record.update(stage=stage, **values)
        _check_record(record, day, stores)
        write_json(path, record)

    def report(state):
        return dict(day=day, state=state, job=record["job"], issues=record["issues"])

    if record["stage"] == "done" and retry and "attribution_failed" in record["issues"]:
        record.update(stage="blocked", revision="")
    if record["stage"] == "done":
        draft = load_review_draft(day, config=cfg)
        if draft.status != "ready":
            return report("check_draft")
        return report("skipped" if draft.source_revision == record["revision"] else "draft_changed")
    if record["stage"] in ("syncing", "blocked") and not retry:
        return report("check_sync")
    if record["stage"] != "synced":
        if record["job"]:
            record["prior_jobs"].append(record["job"])
        checkpoint("syncing", job="", issues=[])
        receipt = sync_day(cfg, day)
        if receipt.get("job_status") == "not_started":
            checkpoint("blocked", issues=["not_started"])
            return report("not_started")
        ok = verified(day, receipt)
        checkpoint("synced" if ok else "blocked", job=receipt.get("job_id", ""),
                   issues=receipt.get("missing", []) + receipt.get("warnings", []))
        if not ok:
            return report("check_sync")

    # Resume draft-only after an interrupted write. The sync manager also uses these locks.
    with _lock_stores(cfg.market_db_path, cfg.history_db_path):
        data = load_day_data_readonly(day, cfg.market_db_path)
        if not data or data["summary"].get("trade_date") != day:
            return report("check_snapshot")
        evidence = read_target_evidence(day, cfg.market_db_path, cfg.history_db_path)
        gaps = coverage_gaps(day, evidence["eod"], evidence["history"], evidence["concepts"])
        if gaps:
            return report("check_snapshot") | {"issues": record["issues"] + gaps}
        result = generate_review_draft(day, data, config=cfg)
        if result.status not in ("created", "updated", "deduped") or result.trade_date != day:
            return report("check_draft")
        checkpoint("done", revision=result.source_revision)
    return report("drafted")


def run(cfg: LocalConfig, start: str, now: datetime, *, retry: str = "") -> list[dict]:
    """One worker per report directory. An explicit retry is scoped to one day only."""
    if not _valid_date(start) or (retry and not _valid_date(retry)):
        raise ValueError("invalid_date")
    with _lock_stores(review_path(cfg, "automation")):
        days = due_dates(start, get_trade_calendar(cfg.bypass_proxy), now)
        if retry:
            if retry not in days:
                raise ValueError("invalid_retry")
            days = [retry]
        rows = []
        for day in days:
            try:
                rows.append(_process(cfg, day, retry == day))
            except Exception:
                # An uncertain sync stays 'syncing'. Never retry blindly in the next invocation.
                rows.append(dict(day=day, state="unverified"))
                break
        return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="盘后快同步与本地草稿，按交易日补跑", allow_abbrev=False)
    parser.add_argument("--start", required=True, metavar="YYYYMMDD")
    parser.add_argument("--sync", action="store_true", required=True, help="已授权联网并写本机双库与草稿")
    parser.add_argument("--retry", default="", metavar="YYYYMMDD", help="核对历史任务后，明确允许重试单日")
    args = parser.parse_args(argv)
    try:
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            rows = run(_checked_config(), args.start, datetime.now(CST), retry=args.retry)
    except Exception:
        print(json.dumps({"status": "not_verified", "imported_trades": False}))
        return 1
    print(json.dumps({"days": rows, "imported_trades": False}))
    return int(any(r["state"] not in ("drafted", "skipped", "draft_changed")
                   or (r["state"] == "drafted" and "attribution_failed" in r.get("issues", [])) for r in rows))


if __name__ == "__main__":
    raise SystemExit(main())
