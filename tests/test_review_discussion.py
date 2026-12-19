"""Synthetic v1 reports and a separate, temporary review workspace."""
from __future__ import annotations

from io import BytesIO
import json
import sys
from types import SimpleNamespace

import pytest

from scripts import agent_coordination as desk
from scripts import review_discussion as cli
from src.config import REPO_ROOT
from src.review_discussion import append_change, load_review_discussion
from src.review_report import load_review_report


DAY, OTHER = "20240108", "20240109"
THREAD = "00000000-0000-4000-8000-000000000012"
EXAMPLE = (REPO_ROOT / "docs/review_report.example.json").read_bytes()


def question(key, priority=1, section="relay"):
    return dict(id=key, section=section, title="同名题", priority=priority)


def start(*questions, source="unverified"):
    return dict(op="start", questions=list(questions), source=source)


def minute(key, section="relay", summary="第一条纪要", pending=True):
    return dict(op="minute", id=key, section=section, summary=summary, pending=pending, disagreement="分歧保留")


@pytest.fixture
def workspace(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(desk, "ROOT", tmp_path)
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(tmp_path / "config.toml"))
    monkeypatch.setenv("ASHARE_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(desk, "git", lambda *args: args[-1] if args[0] == "check-ignore" else "")
    folder = tmp_path / "data/review_reports"
    folder.mkdir(parents=True)
    report = folder / f"{DAY}.json"
    report.write_bytes(EXAMPLE)
    (folder / f"{OTHER}.json").write_bytes(EXAMPLE.replace(DAY.encode(), OTHER.encode()))

    def run(change=None, *, day=DAY, expect=None, user=False, error=False, extra=()):
        args = ["--date", day, *extra]
        if change is not None:
            raw = json.dumps(change, ensure_ascii=False).encode("utf-8")
            monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(raw)))
            args.extend(["--expect", expect])
        if user:
            args.append("--by-user")
        result = cli.main(args)
        out, err = capsys.readouterr()
        if error:
            assert result == 1 and not out and str(tmp_path) not in err
            return json.loads(err)["error"]
        assert result == 0 and not err, (result, err)
        return json.loads(out)

    return SimpleNamespace(run=run, root=folder.parent, report=report,
                           path=folder / f"{DAY}.discussion.json")


def test_empty_then_append_reorder_continue_and_preserve_minutes(workspace, monkeypatch):
    w = workspace
    before = w.run()
    assert before["status"] == "missing" and not w.path.exists()
    row = w.run(start(), expect=before["revision"])
    assert row["status"] == "ready" and row["questions"] == []
    row = w.run(dict(op="add", question=question("a", 4)), expect=row["revision"])
    row = w.run(minute("a"), expect=row["revision"])
    row = w.run(dict(op="add", question=question("b", 2)), expect=row["revision"])
    b, a = row["questions"]
    assert b["id"] == "b" and b["minutes"] == [] and a["minutes"] == [minute("a")]
    assert a["thread"] == THREAD and not row["decisions"]
    row = w.run(dict(op="priority", id="a", priority=1), expect=row["revision"])
    a = dict(a, priority=1)
    assert row["questions"] == [a, b]
    row = w.run(minute("b", pending=False), expect=row["revision"])
    assert row["questions"][0] == a and row["questions"][1]["minutes"] == [minute("b", pending=False)]
    monkeypatch.setenv("CODEX_THREAD_ID", "not-a-url")
    row = w.run(minute("a", summary="补充记录"), expect=row["revision"])
    assert row["questions"][0]["minutes"][0]["disagreement"] == "分歧保留"
    assert len(row["questions"][0]["minutes"]) == 2 and not row["decisions"]
    assert w.run() == w.run() == row
    assert w.report.read_bytes() == EXAMPLE
    assert not list(w.root.glob("*.db"))


def test_current_next_disposition_and_stage_end_are_persisted(workspace):
    w = workspace
    row = w.run(start(question("a"), question("b", 2)), expect=w.run()["revision"])
    assert row["current"] is None and row["next"] == "a" and row["omissions"] == ["a", "b"]
    row = w.run(dict(op="focus", id="a"), expect=row["revision"])
    assert row["current"] == "a" and row["next"] == "a"
    row = w.run(minute("a", pending=False), expect=row["revision"])
    assert row["current"] == "b" and row["next"] == "b" and row["omissions"] == ["b"]
    row = w.run(dict(op="resolve", id="b", status="deferred", reason="等待补证"),
                expect=row["revision"])
    assert row["current"] is None and row["next"] is None and row["omissions"] == []
    assert row["questions"][1]["disposition"] == "deferred"
    w.run(dict(op="focus", id="a"), expect=row["revision"], error=True)
    row = w.run(dict(op="stage_end", omissions=[], next=None, can_switch=True),
                expect=row["revision"])
    assert row["stage_end"] == {"omissions": [], "next": None, "can_switch": True}
    row = w.run(dict(op="add", question=question("c", 3)), expect=row["revision"])
    assert row["stage_end"] is None and row["next"] == "c" and row["omissions"] == ["c"]
    w.run(dict(op="stage_end", omissions=[], next=None, can_switch=True),
          expect=row["revision"], error=True)


def test_binding_by_date_section_id_and_draft(workspace):
    w = workspace
    row = w.run(start(question("q"), question("other")), expect=w.run()["revision"])
    second = w.run(start(question("q")), day=OTHER, expect=w.run(day=OTHER)["revision"])
    lookup = ["--question", "q", "--draft", row["draft"]]
    assert w.run(day=OTHER, extra=lookup, error=True) == "question_mismatch"
    assert w.run(minute("q"), day=OTHER, expect=row["revision"], error=True) == "revision_conflict"
    w.run(minute("q", "themes"), expect=row["revision"], error=True)
    w.run(dict(op="add", question=question("q")), expect=row["revision"], error=True)
    new = w.run(minute("q"), expect=row["revision"])
    assert w.run(extra=lookup)["questions"] == [new["questions"][0]]
    assert w.run(day=OTHER) == second
    assert w.run(minute("other"), expect=row["revision"], error=True) == "revision_conflict"
    w.run(minute("q"), expect=new["revision"], error=True)
    assert w.run() == new


def test_supplied_report_and_replayed_state_cannot_move_to_another_day(workspace):
    w = workspace
    row = w.run(start(question("q")), expect=w.run()["revision"])
    state = load_review_discussion(DAY)
    assert load_review_discussion(OTHER, load_review_report(DAY)).status == "invalid"
    with pytest.raises(ValueError):
        append_change(OTHER, row["draft"], state, minute("q"), thread=THREAD)
    with pytest.raises(ValueError):
        append_change(DAY, w.run(day=OTHER)["draft"], state, minute("q"), thread=THREAD)
    assert w.run() == row


def test_external_store_uses_the_configured_location_and_guard(workspace, monkeypatch):
    w = workspace
    # Use a second checkout root inside the fixture so all files stay below tmp_path.
    checkout = w.root.parent / "checkout"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr(desk, "ROOT", checkout)
    config = checkout / "config.toml"
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(config))
    config.write_text('[paths]\nforbidden_legacy_paths=["../data"]', encoding="utf-8")
    rev = w.run()["revision"]
    w.run(start(), expect=rev, error=True)
    assert not w.path.exists()
    config.write_text("[paths]", encoding="utf-8")
    assert w.run(start(), expect=rev)["status"] == "ready" and w.path.is_file()


@pytest.mark.parametrize("source", ["unverified", "screenshot"])
def test_evidence_downgrade_keeps_history_and_requires_reverification(workspace, source):
    w = workspace
    row = w.run(start(question("t", section="trades"), question("a"), source="checked"),
                expect=w.run()["revision"])
    checked = minute("t", "trades", pending=False)
    row = w.run(checked, expect=row["revision"])
    row = w.run(minute("a", pending=False), expect=row["revision"])
    row = w.run(dict(op="source", source=source), expect=row["revision"])
    lookup = ["--question=t", "--draft", row["draft"]]
    trade = w.run(extra=lookup)["questions"][0]
    assert trade["pending"] and trade["minutes"] == [checked]
    assert row["questions"][1]["pending"] is False
    row = w.run(dict(op="source", source="checked"), expect=row["revision"])
    assert w.run(extra=lookup)["questions"][0] == trade
    verified = minute("t", "trades", summary="补核了此前缺失的成交记录", pending=False)
    row = w.run(verified, expect=row["revision"])
    assert row["questions"][0]["pending"] is False
    assert row["questions"][0]["minutes"] == [checked, verified]
    w.run(verified, expect=row["revision"], error=True)


def test_lookup_with_option_like_question_ids(workspace):
    w = workspace
    row = w.run(start(question("-q"), question("--help")), expect=w.run()["revision"])
    for q in row["questions"]:
        args = ["--question=" + q["id"], "--draft", row["draft"]]
        assert w.run(extra=args)["questions"] == [q]


@pytest.mark.parametrize("source", ["unverified", "screenshot"])
def test_trade_gaps_do_not_block_market_or_promote_confirmations(workspace, source):
    w = workspace
    row = w.run(start(question("a"), question("t", 2, "trades"), source=source), expect=w.run()["revision"])
    row = w.run(minute("a", pending=False), expect=row["revision"])
    w.run(minute("t", "trades", pending=False), expect=row["revision"], error=True)
    row = w.run(minute("t", "trades"), expect=row["revision"])
    assert row["questions"][1]["minutes"][0]["pending"] and row["decisions"] == []
    decision = dict(op="confirm", target="plan", decision="用户确认这条预案")
    w.run(decision, expect=row["revision"], error=True)
    w.run(dict(decision, target="all"), user=True, expect=row["revision"], error=True)
    w.run(dict(op="source", source="checked"), user=True, expect=row["revision"], error=True)
    row = w.run(decision, user=True, expect=row["revision"])
    row = w.run(dict(op="source", source="checked"), expect=row["revision"])
    assert row["decisions"] == [decision] and row["questions"][1]["minutes"][0]["pending"]
    assert w.report.read_bytes() == EXAMPLE and not (w.root.parent / "TRADING_PRINCIPLES.local.md").exists()


def test_stale_draft_and_broken_sidecar_are_not_overwritten(workspace):
    w = workspace
    row = w.run(start(question("a")), expect=w.run()["revision"])
    original = w.path.read_bytes()
    w.report.write_bytes(EXAMPLE + b" ")
    assert w.run(minute("a"), expect=row["revision"], error=True) == "discussion_stale"
    assert w.path.read_bytes() == original and w.report.read_bytes() == EXAMPLE + b" "
    w.report.write_bytes(EXAMPLE)
    for raw in [b"{", original.replace(b'"schema_version":1', b'"schema_version":2'),
                original.replace(THREAD.encode(), b"https://invalid"), original.replace(DAY.encode(), OTHER.encode()),
                original + b" " * (256 * 1024), original.replace(b'"source"', b'"op":"start","source"')]:
        w.path.write_bytes(raw)
        w.run(minute("a"), expect=row["revision"], error=True)
        assert w.path.read_bytes() == raw
        report = load_review_report(DAY)
        assert report.status == "ready" and not load_review_discussion(DAY, report).questions


def test_competing_writers_and_failed_save_leave_prior_version(workspace, monkeypatch):
    w = workspace
    row = w.run(start(question("a")), expect=w.run()["revision"])
    before = w.path.read_bytes()
    with desk.exclusive():
        assert w.run(minute("a"), expect=row["revision"], error=True) == "check_failed_or_busy"
    with monkeypatch.context() as local:
        def fail(*args):
            raise PermissionError(str(w.path))

        local.setattr(cli.os, "replace", fail)
        w.run(minute("a"), expect=row["revision"], error=True)
    assert w.path.read_bytes() == before and len(list(w.report.parent.iterdir())) == 3
    assert w.run(minute("a"), expect=row["revision"])["questions"][0]["minutes"] == [minute("a")]


def test_guard_denies_blocked_tracked_and_damaged_config(workspace, monkeypatch):
    w = workspace
    cfg = w.root.parent / "config.toml"
    rev = w.run()["revision"]
    for body in ("[bad", '[paths]\nforbidden_legacy_paths=["data"]'):
        cfg.write_text(body, encoding="utf-8")
        w.run(start(), expect=rev, error=True)
    cfg.write_text("[paths]", encoding="utf-8")
    monkeypatch.setattr(desk, "git", lambda *args: "tracked" if args[0] == "ls-files" else args[-1])
    w.run(start(), expect=rev, error=True)
    assert not w.path.exists()
