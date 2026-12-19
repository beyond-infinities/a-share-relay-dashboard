"""Local review parent command. Read by date or save one JSON change from stdin."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from scripts import agent_coordination as desk
from src.review_discussion import THREAD, append_change, load_review_discussion
from src.review_report import DISCUSSION_LIMIT, _unique_fields, _valid_date, load_review_report


def _read(root: Path, day: str):
    report = load_review_report(day, data_dir=root)
    if report.status != "ready":
        raise desk.Denied("draft_unavailable")
    state = load_review_discussion(day, report, data_dir=root)
    if state.status not in ("missing", "ready"):
        raise desk.Denied("discussion_" + state.status)
    return report, state


def _guard(cfg, day: str) -> Path:
    desk.require(not cfg.data_dir.as_posix().startswith("//"), "network_path")
    folder = cfg.data_dir / "review_reports"
    paths = [folder / (day + suffix) for suffix in (".json", ".discussion.json")]
    if folder.is_relative_to(desk.ROOT):
        names = [p.relative_to(desk.ROOT).as_posix() for p in paths]
        desk.run(desk.parser().parse_args(["check", "review", *names]))
    else:
        # External configured stores have no path in the repository's Git index.
        desk.require(desk.local_path(".git").is_dir(), "primary_checkout_required")
        desk.private(desk.LOCAL + "/")
        desk.check_location(desk.local_path(desk.LOCAL), cfg)
        for path in paths:
            desk.check_location(path, cfg)
            desk.require(not path.resolve().is_relative_to(desk.ROOT.resolve()), "ambiguous_path")
    return paths[-1]


def _save(cfg, args, change: dict):
    day = args.date
    target = _guard(cfg, day)
    thread = os.environ.get("CODEX_THREAD_ID", "").lower()
    with desk.exclusive():
        report, state = _read(cfg.data_dir, day)
        if state.revision != args.expect:
            raise desk.Denied("revision_conflict")
        raw = append_change(day, report.revision, state, change, by_user=args.by_user,
                            thread=thread if THREAD.fullmatch(thread) else "")
        temp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
        try:
            with temp:
                temp.write(raw)
                temp.flush()
                os.fsync(temp.fileno())
            # A report may also be edited outside the discussion command.
            _, latest = _read(cfg.data_dir, day)
            if latest.revision != args.expect:
                raise desk.Denied("revision_conflict")
            os.replace(temp.name, target)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        report, saved = _read(cfg.data_dir, day)
        if saved.revision != sha256(raw).hexdigest():
            raise desk.Denied("readback_failed")
        return report, saved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--date", required=True, metavar="YYYYMMDD")
    parser.add_argument("--expect", help="保存一条标准输入 JSON 变更，须匹配刚读取的 revision")
    parser.add_argument("--by-user", action="store_true", help="仅用于用户明确确认的单项决定")
    parser.add_argument("--question", help="只读定位题号，需同时指定原稿指纹")
    parser.add_argument("--draft")
    args = parser.parse_args(argv)
    if not _valid_date(args.date) or (args.by_user and not args.expect):
        parser.error("请核对日期与确认参数")
    if (args.question is not None or args.draft is not None) and (
            not args.question or not args.draft or args.expect is not None):
        parser.error("接续查询需同时指定 --question 和 --draft，不能同时写入")
    try:
        cfg = desk.write_config()
        if args.expect is not None:
            raw = sys.stdin.buffer.read(DISCUSSION_LIMIT + 1)
            if len(raw) > DISCUSSION_LIMIT:
                raise ValueError
            change = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
            report, state = _save(cfg, args, change)
        else:
            report, state = _read(cfg.data_dir, args.date)
        questions = state.questions
        if args.question:
            questions = [q for q in questions if q["id"] == args.question]
            if args.draft != report.revision or len(questions) != 1:
                raise desk.Denied("question_mismatch")
        result = dict(trade_date=args.date, draft=report.revision, revision=state.revision,
                      status=state.status, source=state.source, questions=questions,
                      decisions=state.decisions, current=state.current,
                      next=state.next_question, omissions=state.omissions,
                      stage_end=state.stage_end)
    except desk.Denied as exc:
        reason = str(exc)
        safe = {"revision_conflict", "discussion_stale", "discussion_invalid", "discussion_unreadable",
                "draft_unavailable", "readback_failed", "question_mismatch"}
        print(json.dumps({"error": reason if reason in safe else "check_failed_or_busy"}), file=sys.stderr)
        return 1
    except (ValueError, TypeError, KeyError, RecursionError, OSError, RuntimeError, subprocess.SubprocessError):
        print(json.dumps({"error": "invalid_change_or_io_failure"}), file=sys.stderr)
        return 1
    print(json.dumps(result, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
