"""Local, date-bound journal actions. Keep private content out of market responses."""

from __future__ import annotations

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import re
import secrets
import sqlite3
import threading

from src.analytics import build_broken_high_boards, generate_daily_brief
from src.config import LocalConfig
from src.experience_readonly import load_day_data_readonly
from src.review_discussion import DECISIONS, DISPOSITIONS, TRADE_SOURCES, load_review_discussion
from src.review_draft import ReviewDraft, generate_review_draft, load_review_draft
from src.review_intraday import sync_review_code
from src.review_plans import PlanConflict, append_plan, read_plans
from src.review_report import SECTION_TITLES, _valid_date, load_review_report


def _check(ok, status=400):
    if not ok:
        raise JournalError(status)


class JournalError(Exception):
    def __init__(self, status: int):
        self.status = status


def _revision(day: str, note: str) -> str:
    return sha256((day + "\n" + note).encode()).hexdigest()


def _brief(day: str, data: dict) -> str:
    try:
        prev = data["prev_zt_pool"]
        return generate_daily_brief(
            f"{day[:4]}-{day[4:6]}-{day[6:]}", data["summary"], data["zt_pool"],
            data["tier_promotions"], build_broken_high_boards(prev, min_yesterday_lb=2), prev,
        )
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return ""


def _discussion(day, report, root):
    if report.status != "ready":
        return {"status": "missing"}
    state = load_review_discussion(day, report, data_dir=root)
    if state.status != "ready":
        return {"status": state.status}
    questions = []
    for item in state.questions:
        minutes = [{k: m[k] for k in ("summary", "disagreement", "pending")} for m in item["minutes"]]
        questions.append({
            **{k: item[k] for k in ("id", "section", "title", "thread", "pending", "disposition_reason")},
            "minutes": minutes, "disposition": DISPOSITIONS.get(item["disposition"], ""),
        })
    return dict(
        status="ready", revision=state.draft, source=TRADE_SOURCES[state.source],
        checked=state.source == "checked", thread=state.thread, questions=questions,
        current=state.current, next_question=state.next_question, stage_end=state.stage_end,
        decisions=[dict(title=label, entries=[d["decision"] for d in state.decisions if d["target"] == key])
                   for key, label in DECISIONS.items()],
    )


def _codes(draft: ReviewDraft) -> list[str]:
    info = draft.intraday or {}
    return info.get("missing_codes", []) + info.get("overflow_codes", [])


def _draft(draft: ReviewDraft):
    if draft.status != "ready":
        return {"status": draft.status}
    return dict(status="ready", generated_at=draft.generated_at, revision=draft.source_revision,
                warnings=draft.warnings, codes=_codes(draft),
                sections=[dict(key=k, title=SECTION_TITLES[k], body=v) for k, v in draft.sections])


class Journal:
    """One per local server. Bind all private files and action receipts to its configuration."""

    def __init__(self, market: Path, history: Path, config: LocalConfig):
        self.path = market.resolve()
        self.config = config
        self.paired = (self.path == config.market_db_path.resolve()
                       and history.resolve() == config.history_db_path.resolve())
        self._draft_lock = threading.Lock()
        self._approval = None

    def _snapshot(self, day):
        data = load_day_data_readonly(day, self.path)
        _check(data and data["summary"].get("trade_date") == day, 404)
        return data

    def _review(self, day):
        _check(self.paired, 403)
        # The three-second poll needs neither market pools nor personal notes.
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as conn:
            _check(conn.execute("SELECT 1 FROM daily_summary WHERE trade_date=?", (day,)).fetchone(), 404)
        root = self.config.data_dir
        report = load_review_report(day, data_dir=root)
        sections = [dict(key=key, title=title, body=body)
                    for key, (title, body) in zip(SECTION_TITLES, report.sections)]
        return dict(report=dict(status=report.status, sections=sections),
                    discussion=_discussion(day, report, root),
                    draft=_draft(load_review_draft(day, config=self.config)))

    def _save(self, day, note, revision):
        _check(isinstance(note, str) and isinstance(revision, str) and re.fullmatch("[a-f0-9]{64}", revision))
        new_revision = _revision(day, note)
        # mode=rw never creates an empty database if the file has moved.
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=30)) as conn, conn:
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT notes FROM daily_summary WHERE trade_date=?", (day,)).fetchone()
            _check(row, 404)
            _check(_revision(day, row[0] or "") == revision, 409)
            changed = conn.execute("UPDATE daily_summary SET notes=? WHERE trade_date=?", (note, day))
            _check(changed.rowcount == 1, 409)
        return dict(status="saved", revision=new_revision)

    def _refresh(self, day, args):
        _check(self.paired, 403)
        _check(self._draft_lock.acquire(blocking=False), 409)
        try:
            data = self._snapshot(day)
            if "code" in args:
                code, version, token = args["code"], args["revision"], args["approval"]
                _check(all(isinstance(v, str) for v in (code, version, token)) and re.fullmatch("[0-9]{6}", code))
                draft = load_review_draft(day, config=self.config)
                pool = data["zt_pool"]
                _check(draft.status == "ready" and draft.source_revision == version and code in _codes(draft)
                       and "code" in pool and code in set(pool["code"].astype(str).str.zfill(6)), 409)
                if token:
                    _check(self._approval == (day, version, code, token), 409)
                self._approval = None
                result = sync_review_code(day, code, approved=bool(token), config=self.config)
                if result == "approval_required":
                    token = secrets.token_hex(16)
                    self._approval = (day, version, code, token)
                    return dict(status=result, approval=token)
                if result not in ("synced", "cached"):
                    return dict(status="intraday_failed")
                data = self._snapshot(day)
            self._approval = None
            result = generate_review_draft(day, data, config=self.config)
            _check(result.status != "conflict", 409)
            return dict(status=result.status, revision=result.source_revision)
        finally:
            self._draft_lock.release()

    def request(self, action: str, args: dict) -> dict:
        fields = {
            "plans": {"date"}, "plan": {"date", "source", "revision", "change"},
            "journal": {"date"}, "review": {"date"}, "note": {"date", "revision", "note"},
            "draft": {"date"}, "intraday": {"date", "revision", "code", "approval"},
        }
        _check(isinstance(args, dict) and set(args) == fields[action] and _valid_date(args["date"]))
        day = args["date"]
        _check(self.path.is_file(), 404)
        if action in ("plans", "plan"):
            _check(self.paired, 403)
            self._snapshot(day)
            try:
                result = (read_plans(self.config, day) if action == "plans" else
                          append_plan(self.config, day, args["source"], args["revision"], args["change"]))
            except PlanConflict:
                raise JournalError(409) from None
            except (ValueError, OSError, RecursionError):
                raise JournalError(422) from None
        elif action == "journal":
            data = self._snapshot(day)
            note = data["summary"].get("notes") or ""
            result = dict(brief=_brief(day, data), note=note, revision=_revision(day, note))
        elif action == "review":
            result = self._review(day)
        else:
            for blocked in self.config.forbidden_legacy_paths:
                _check(not self.path.is_relative_to((self.config.repo_root / blocked).resolve()), 403)
            if action == "note":
                result = self._save(day, args["note"], args["revision"])
            else:
                result = self._refresh(day, args)
        return {"kind": "draft" if action == "intraday" else action, "schema_version": 1,
                "trade_date": day, "status": "ready", **result}
