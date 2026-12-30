"""Synthetic, isolated regression tests for the private journal surface."""

from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import sqlite3
from threading import Thread

import pandas as pd
import pytest

from scripts import experience_frontend as server
from src import experience_journal as journal
from src.config import load_local_config
from src.db import save_day_snapshot, update_daily_note
from src.review_report import SECTION_TITLES, load_review_report
from src.storage import sqlite_market

DAY, OTHER = "20240108", "20240105"
DATE = {"date": DAY}


def _seed(path, day):
    save_day_snapshot(
        day, dict(zt_count=2, lianban_count=1, max_height=3, emotion_phase="修复", emotion_score=61,
                  prev_lb_count=int(day == DAY), prev_zt_count=int(day == DAY),
                  zb_rate=33.3, zb_count=1, dt_count=1, prev_lb_avg_pct=1.25, prev_lb_win_rate=50),
        pd.DataFrame([dict(code="600001", name="示例甲", industry="软件", lianban_count=3, seal_amount=1e8),
                      dict(code="600002", name="示例乙", industry="电子", lianban_count=1, seal_amount=2e7)]),
        pd.DataFrame([dict(code="600003", name="示例丙", yesterday_lianban=2, today_promoted=0,
                           today_lianban=0, pct_chg=-8.2)]) if day == DAY else pd.DataFrame(),
        pd.DataFrame(), pd.DataFrame(),
        pd.DataFrame([dict(from_tier=2, tier_label="二进三", from_count=2, promoted_count=1,
                           promotion_rate=50, avg_pct=1.25, win_rate=50, promoted_stocks_json="[]")]),
        db_path=path,
    )


@pytest.fixture()
def cfg(tmp_path):
    config = replace(load_local_config(), data_dir=tmp_path, market_db_path=tmp_path / "market.db",
                     history_db_path=tmp_path / "history.duckdb", log_dir=tmp_path / "logs")
    for day in (DAY, OTHER):
        _seed(config.market_db_path, day)
        update_daily_note(day, "私有笔记", config.market_db_path)
    return config


@pytest.fixture()
def api(cfg):
    return journal.Journal(cfg.market_db_path, cfg.history_db_path, cfg).request


def _report(root):
    folder = root / "review_reports"
    folder.mkdir()
    path = folder / f"{DAY}.json"
    path.write_text(json.dumps(dict(schema_version=1, trade_date=DAY,
                                    **{k: f"{v}的合成内容" for k, v in SECTION_TITLES.items()})), encoding="utf-8")
    rev = load_review_report(DAY, data_dir=root).revision
    events = [
        dict(op="start", source="screenshot", questions=[
            dict(id="q1", priority=1, title="交易证据是否齐全？", section="trades"),
            dict(id="q2", priority=2, title="接力表现能否延续？", section="relay"),
        ]),
        dict(op="minute", id="q1", section="trades", summary="仅有委托截图", disagreement="待查成交", pending=True),
        dict(op="confirm", target="report", decision="仅确认原稿"),
    ]
    (folder / f"{DAY}.discussion.json").write_text(json.dumps(dict(
        schema_version=1, trade_date=DAY, draft=rev, events=[dict(thread="", change=e) for e in events],
    )), encoding="utf-8")
    return path


def test_brief_and_private_fields_are_separate(cfg, api):
    packet = api("journal", DATE)
    assert packet["note"] == "私有笔记" and packet["trade_date"] == DAY
    brief = packet["brief"]
    assert "私有笔记" not in brief and "2024-01-08" in brief and "示例甲" in brief
    assert "1/2 (50.0%)" in brief and "≤-8%)**: 1 家" in brief
    assert "样本 **待核**" in api("journal", {"date": OTHER})["brief"]
    assert "私有笔记" not in str(api("review", DATE))
    assert not (cfg.data_dir / "review_reports").exists()


def test_save_is_dated_compare_and_swap_and_accepts_empty(api):
    rev = api("journal", DATE)["revision"]
    clear = dict(**DATE, revision=rev, note="")
    saved = api("note", clear)
    assert saved["status"] == "saved" and "note" not in saved
    assert api("journal", DATE)["note"] == ""
    for day in (DAY, OTHER, "20240109"):
        with pytest.raises(journal.JournalError) as exc:
            api("note", dict(clear, date=day, note="覆盖"))
        assert exc.value.status == (404 if day == "20240109" else 409)
    api("note", dict(clear, revision=saved["revision"], note="  新笔记\n"))
    assert api("journal", DATE)["note"] == "  新笔记\n"
    assert api("journal", {"date": OTHER})["note"] == "私有笔记"


def test_refresh_keeps_save_immediately_before_first_write(cfg, api, monkeypatch):
    rev = api("journal", DATE)["revision"]
    original = sqlite_market._replace_pool_rows

    def interleave(conn, table, *args):
        if table == "zt_pool":
            api("note", dict(**DATE, revision=rev, note="刷新中保存"))
        original(conn, table, *args)

    monkeypatch.setattr(sqlite_market, "_replace_pool_rows", interleave)
    _seed(cfg.market_db_path, DAY)
    assert api("journal", DATE)["note"] == "刷新中保存"


def test_missing_and_unpaired_paths_do_not_fall_back_to_config(cfg):
    other = cfg.data_dir / "absent.db"
    api = journal.Journal(other, cfg.history_db_path, cfg).request
    with pytest.raises(journal.JournalError):
        api("note", dict(**DATE, note="x", revision="0" * 64))
    assert not other.exists()
    api = journal.Journal(cfg.market_db_path, other, cfg).request
    for key in ("review", "draft"):
        with pytest.raises(journal.JournalError) as exc:
            api(key, DATE)
        assert exc.value.status == 403


def test_review_only_exposes_matching_minutes_and_keeps_draft_independent(api, cfg, monkeypatch):
    path = _report(cfg.data_dir)
    report = path.read_bytes()
    view = api("review", DATE)
    d = view["discussion"]
    assert d["status"] == "ready" and not d["checked"] and "events" not in d
    assert d["questions"][0]["minutes"][0]["pending"]
    assert [bool(x["entries"]) for x in d["decisions"]] == [True, False, False]
    assert api("draft", DATE)["status"] == "created"
    assert api("draft", DATE)["status"] == "deduped"
    assert path.read_bytes() == report and api("journal", DATE)["note"] == "私有笔记"
    path.write_bytes(report + b" ")
    assert api("review", DATE)["discussion"] == {"status": "stale"}
    path.write_bytes(report.replace(DAY.encode(), OTHER.encode()))
    view = api("review", DATE)
    assert view["report"] == {"status": "date_mismatch", "sections": []}
    assert view["draft"]["status"] == "ready" and "仅有委托" not in str(view)
    draft = path.with_suffix(".draft.json")
    contents = json.loads(draft.read_bytes())
    contents["intraday"]["unexpected"] = "private"
    draft.write_text(json.dumps(contents), encoding="utf-8")
    assert "private" not in str(api("review", DATE))
    contents["sections"]["market"] = "\ud800"
    draft.write_text(json.dumps(contents), encoding="utf-8")
    assert api("review", DATE)["draft"]["status"] == "invalid"
    damaged = draft.read_bytes()
    monkeypatch.setattr(journal, "sync_review_code", lambda *a, **kw: pytest.fail("invalid draft"))
    assert api("draft", DATE)["status"] == "invalid_existing"
    assert draft.read_bytes() == damaged
    with pytest.raises(journal.JournalError):
        api("intraday", dict(**DATE, revision=contents["source_revision"], code="600001", approval=""))


def test_forbidden_draft_directory_uses_bound_config(cfg):
    folder = cfg.data_dir / "review_reports"
    protected = replace(cfg, forbidden_legacy_paths=(str(folder),))
    api = journal.Journal(cfg.market_db_path, cfg.history_db_path, protected).request
    assert api("draft", DATE)["status"] == "failed"
    assert not folder.exists()


def test_draft_conflict_rejected_for_both_actions(api, monkeypatch):
    from src.review_draft import DraftWriteResult

    rev = api("draft", DATE)["revision"]
    monkeypatch.setattr(journal, "sync_review_code", lambda *a, **kw: "cached")
    monkeypatch.setattr(journal, "generate_review_draft", lambda *a, **kw: DraftWriteResult("conflict", DAY))
    for key, args in (("draft", DATE), ("intraday", dict(**DATE, revision=rev, code="600001", approval=""))):
        with pytest.raises(journal.JournalError) as exc:
            api(key, args)
        assert exc.value.status == 409


def test_intraday_requires_missing_candidate_and_consumes_approval_once(api, cfg, monkeypatch):
    calls = []

    def fake_sync(day, code, *, approved, config):
        assert config == cfg
        calls.append((day, code, approved))
        return "cached" if approved else "approval_required"

    monkeypatch.setattr(journal, "sync_review_code", fake_sync)
    rev = api("draft", DATE)["revision"]
    args = dict(**DATE, revision=rev, code="600001", approval="")
    prompt = api("intraday", args)
    assert prompt["status"] == "approval_required"
    approved = dict(args, approval=prompt["approval"])
    for override in (dict(revision="b" * 64), dict(code="600002"), dict(code="600099"),
                     dict(approval=True), dict(date=OTHER)):
        with pytest.raises(journal.JournalError):
            api("intraday", dict(approved, **override))
    assert api("intraday", approved)["status"] == "deduped"
    with pytest.raises(journal.JournalError):
        api("intraday", approved)
    assert calls == [(DAY, "600001", False), (DAY, "600001", True)]


def test_config_change_during_handler_creation_never_binds(monkeypatch, cfg):
    blocked = replace(cfg, forbidden_legacy_paths=(str(cfg.data_dir),))
    monkeypatch.setattr(server, "load_local_config", lambda: cfg)
    monkeypatch.setattr("src.experience_workspace.load_local_config", lambda: blocked)
    monkeypatch.setattr(server, "ThreadingHTTPServer", lambda *a: pytest.fail("unexpected listener"))
    before = cfg.market_db_path.read_bytes()
    with pytest.raises(ValueError, match="configuration changed"):
        server.run_server(port=0, db_path=cfg.market_db_path, history_db_path=cfg.history_db_path)
    assert cfg.market_db_path.read_bytes() == before


def test_http_private_boundaries_and_sanitized_errors(monkeypatch, cfg):
    monkeypatch.setattr(server, "load_local_config", lambda: cfg)
    monkeypatch.setattr("src.experience_workspace.load_local_config", lambda: cfg)
    handler = server.make_handler(cfg.market_db_path, cfg.history_db_path)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as http:
        worker = Thread(target=http.serve_forever, daemon=True)
        worker.start()
        origin = f"http://127.0.0.1:{http.server_port}"

        def send(path, status, body=None, **headers):
            with closing(HTTPConnection(*http.server_address, timeout=5)) as conn:
                defaults = {"X-Relay-Journal": "1", "Origin": origin, "Content-Type": "application/json"}
                conn.request("POST" if body is not None else "GET", server.JOURNAL + path, body, defaults | headers)
                res = conn.getresponse()
                assert res.status == status and res.getheader("Cache-Control") == "no-store"
                raw = res.read().decode()
                if status != 200:
                    assert "SECRET" not in raw and str(cfg.data_dir) not in raw
                return json.loads(raw)

        try:
            query = f"?date={DAY}"
            for q in ("", "?date=20240231", query + "&date=" + DAY, query + "&extra=1"):
                send(q, 400)
            for headers in ({"Host": "other.invalid"}, {"Origin": "null"}, {"X-Relay-Journal": "0"},
                            {"Sec-Fetch-Site": "cross-site"}):
                send(query, 403, **headers)
            packet = send(query, 200)
            report = _report(cfg.data_dir)
            discussion = report.with_suffix(".discussion.json")
            before = (report.read_bytes(), discussion.read_bytes())
            review = send("/review" + query, 200)
            assert review["discussion"]["status"] == "ready"
            assert review["discussion"]["revision"] == json.loads(before[1])["draft"]
            assert json.dumps(str(cfg.data_dir))[1:-1] not in json.dumps(review)
            assert set(server.JOURNAL_WRITES.values()) == {"note", "draft", "intraday", "plan"}
            # Unknown routes reject before reading the body. Unread bytes can reset
            # the connection on Windows, so probe routing with an empty POST.
            for path in ("/review", "/report", "/discussion", "/minute"):
                assert send(path, 404, b"") == {"error": "not_found"}
            send("/draft", 400, json.dumps(dict(**DATE, op="minute", summary="SECRET")))
            send("/note", 400, json.dumps(dict(**DATE, note="SECRET", op="minute",
                                                revision=review["discussion"]["revision"])))
            assert send("/draft", 200, json.dumps(DATE))["status"] == "created"
            body = json.dumps(dict(**DATE, revision=packet["revision"], note="SECRET"))
            send("/note", 403, body, Origin="http://other.invalid")
            send("/note", 400, body, **{"Content-Type": "text/plain"})
            send("/note", 400, body[:-1] + ',"note":"extra"}')
            send("/note", 400, body.replace('"SECRET"', "null"))
            with monkeypatch.context() as drift:
                changed = replace(cfg, forbidden_legacy_paths=(str(cfg.data_dir),))
                drift.setattr("src.experience_workspace.load_local_config", lambda: changed)
                assert send("/note", 403, body)["error"] == "unpaired"
                # A custom server may bind a handler directly during the same switch.
                drift.setattr(handler.workspace, "_startup", changed)
                assert send("/note", 403, body)["error"] == "unpaired"
                assert send(query, 200)["revision"] == packet["revision"]
            assert send("/note", 200, body)["status"] == "saved"
            assert (report.read_bytes(), discussion.read_bytes()) == before
            send("/note", 409, body)
            with closing(sqlite3.connect(cfg.market_db_path)) as db:
                db.execute("DROP TABLE daily_summary")
                db.commit()
            send("/note", 503, body)
        finally:
            http.shutdown()
            worker.join()
