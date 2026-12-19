from __future__ import annotations

import json
from pathlib import Path
import threading
from http.client import HTTPConnection

import pandas as pd
import duckdb

from scripts.experience_frontend import HTML, build_api_payload, make_handler, run_server
from src.db import init_db, save_day_snapshot, update_daily_note
from src.experience_readonly import load_day_data_readonly


def _seed_db(path: Path) -> None:
    init_db(path)
    save_day_snapshot(
        "20261219",
        {
            "zt_count": 2,
            "lianban_count": 2,
            "dt_count": 1,
            "zb_count": 1,
            "zb_rate": 33.3,
            "max_height": 3,
            "prev_zt_count": 1,
            "prev_zt_avg_pct": 2.1,
            "prev_zt_win_rate": 100.0,
            "prev_lb_count": 1,
            "prev_lb_avg_pct": 2.1,
            "prev_lb_win_rate": 100.0,
            "promo_1_to_2_rate": 50.0,
            "promo_2_to_3_rate": None,
            "promo_lb_rate": 50.0,
            "sh_index_close": 3311.2,
            "sh_index_pct": 0.8,
            "total_amount": 123456789.0,
            "emotion_score": 62.0,
            "emotion_phase": "主升发酵期",
            "synced_at": "2026-12-19 15:40:00",
        },
        pd.DataFrame([
            {
                "code": "600001", "name": "甲公司", "industry": "软件", "lianban_count": 3,
                "amount": 100000000, "float_mv": 5000000000, "seal_amount": 50000000,
                "first_seal_time": "09:35", "last_seal_time": "14:20", "bomb_count": 1,
                "turnover_rate": 8.0, "limit_stat": "3/3",
                "daily_attribution": "算力扩散、液冷服务器",
            },
            {
                "code": "000002", "name": "乙公司", "industry": "汽车", "lianban_count": 1,
                "amount": 50000000, "float_mv": 2000000000, "seal_amount": 20000000,
                "first_seal_time": "10:01", "last_seal_time": "10:01", "bomb_count": 0,
                "turnover_rate": 4.0, "limit_stat": "1/1",
            },
        ]),
        pd.DataFrame([
            {"code": "600009", "name": "丁公司", "industry": "软件", "yesterday_lianban": 2,
             "today_promoted": 0, "today_lianban": 0, "pct_chg": -4.2, "amount": 70000000},
        ]),
        pd.DataFrame(),
        pd.DataFrame(),
        pd.DataFrame([
            {"from_tier": 1, "tier_label": "昨日1板", "from_count": 2, "promoted_count": 1,
             "promotion_rate": 50.0, "avg_pct": 2.1, "win_rate": 50.0,
             "promoted_stocks_json": "[]"},
        ]),
        db_path=path,
    )
    update_daily_note("20261219", "private note", db_path=path)


def test_readonly_loader_and_http_api_do_not_mutate_database(tmp_path: Path):
    db = tmp_path / "market.db"
    _seed_db(db)
    before = db.stat().st_mtime_ns
    loaded = load_day_data_readonly("20261219", db)
    assert loaded and loaded["summary"]["notes"] == "private note"
    assert db.stat().st_mtime_ns == before

    payload = build_api_payload("date=20261219&min_lianban=2&show_first_board=1", db)
    assert payload["status"] == "ready"
    assert payload["filters"]["show_first_board"] is True
    assert [row["code"] for row in payload["relay"]["ladder"]] == ["600001"]
    assert payload["relay"]["ladder"][0]["daily_attribution"] == ["算力扩散", "液冷服务器"]
    assert [row["code"] for row in payload["relay"]["first_board"]] == ["000002"]
    assert "notes" not in payload["home"]
    assert db.stat().st_mtime_ns == before
    assert make_handler(db).db_path == db


def test_frontend_shell_and_missing_snapshot_are_safe(tmp_path: Path):
    missing = tmp_path / "missing.db"
    assert "只读独立前端试点" in HTML and "今日高标" in HTML and "当日归因" in HTML and "题材观察" in HTML and "异动空间观察" in HTML and "/api/home-relay" in HTML
    payload = build_api_payload("date=20261219", missing)
    assert payload["status"] == "missing"
    assert payload["reason"] == "snapshot_missing_or_date_mismatch"
    assert not missing.exists()


def test_versioned_api_alias_returns_same_readonly_contract(tmp_path: Path):
    db = tmp_path / "market.db"
    _seed_db(db)
    server = __import__("http.server").server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(db))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        conn.request("GET", "/api/v1/home-relay?date=20261219")
        response = conn.getresponse()
        payload = json.loads(response.read().decode("utf-8"))
        conn.close()
        assert response.status == 200 and payload["kind"] == "home_relay_readonly"
        assert payload["theme_observation"]["status"] in {"missing", "ready"}
        assert payload["anomaly_space"]["status"] in {"missing", "ready"}
        assert payload["cycle_observation"]["status"] in {"missing", "ready", "pending"}
    finally:
        server.shutdown()
        server.server_close()


def test_server_rejects_non_loopback_binding():
    try:
        run_server(host="0.0.0.0", port=0)
    except ValueError as exc:
        assert "localhost" in str(exc)
    else:  # pragma: no cover - guard against accidentally exposing the pilot
        raise AssertionError("non-loopback binding must be rejected")


def test_cancelled_navigation_does_not_retry_response():
    from unittest.mock import Mock
    from scripts.experience_frontend import ExperienceRequestHandler

    handler = Mock()
    handler.wfile.write.side_effect = ConnectionAbortedError()
    ExperienceRequestHandler._send(handler, b"data", "application/json")
    assert handler.close_connection is True
    handler.wfile.write.assert_called_once_with(b"data")


def test_concept_labels_are_read_only_and_overlap(tmp_path: Path):
    db = tmp_path / "market.db"
    history = tmp_path / "history.duckdb"
    _seed_db(db)
    conn = duckdb.connect(str(history))
    try:
        conn.execute("CREATE TABLE concept_meta (concept_code VARCHAR, concept_name VARCHAR, is_noise INTEGER, member_count INTEGER)")
        conn.execute("CREATE TABLE stock_concepts (concept_code VARCHAR, code VARCHAR)")
        conn.execute("INSERT INTO concept_meta VALUES ('EM_A', '算力', 0, 3), ('EM_B', '机器人', 0, 5)")
        conn.execute("INSERT INTO stock_concepts VALUES ('EM_A', '600001'), ('EM_B', '600001')")
    finally:
        conn.close()

    before = history.stat().st_mtime_ns
    payload = build_api_payload("date=20261219&concept=%E7%AE%97%E5%8A%9B", db, history)
    assert payload["status"] == "ready"
    assert payload["relay"]["ladder"][0]["concept_tags"] == ["算力", "机器人"]
    assert history.stat().st_mtime_ns == before


def test_workspace_correction_is_day_bound_and_revisioned(tmp_path):
    from dataclasses import replace
    import pytest
    from src.config import load_local_config
    from src.experience_workspace import Workspace, WorkspaceError
    from src.storage.sqlite_market import load_daily_attributions

    db = tmp_path / "market.db"
    _seed_db(db)
    cfg = replace(load_local_config(), data_dir=tmp_path, market_db_path=db,
                  history_db_path=tmp_path / "history.duckdb", log_dir=tmp_path / "logs")
    api = Workspace(db, cfg.history_db_path, cfg)
    scope = dict(date="20261219", code="600001")
    first = api.request("correction-read", scope)["data"]
    args = dict(**scope, topic="算力扩散", correction="服务器", revision=first["revision"])
    for patch in ({"code": "600009"}, {"date": "20261218"}, {"code": "000002"}):
        with pytest.raises(WorkspaceError):
            api.request("correction-save", {**args, **patch})
    assert api.request("correction-save", args)["data"]["correction"] == "服务器"
    with pytest.raises(WorkspaceError):
        api.request("correction-save", dict(args, correction="旧窗口覆盖"))
    new = api.request("correction-read", scope)["data"]
    api.request("correction-save", dict(args, correction="", revision=new["revision"]))
    rows = load_daily_attributions(scope["date"], db_path=db)
    row = rows[rows.topic == "算力扩散"].iloc[0]
    assert not row.user_correction and len(json.loads(row.correction_history_json)) == 2
    labels = build_api_payload("date=20261219", db)["relay"]["ladder"][0]["daily_attribution"]
    assert labels == ["算力扩散", "液冷服务器"]


def test_scoped_correction_endpoint_writes_only_attribution_record(tmp_path: Path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from dataclasses import replace
    import pytest
    from scripts import experience_frontend
    from src.config import load_local_config
    from src.experience_workspace import WorkspaceError

    db = tmp_path / "market.db"
    _seed_db(db)
    history = tmp_path / "history.duckdb"
    cfg = replace(load_local_config(), data_dir=tmp_path, market_db_path=db,
                  history_db_path=history, log_dir=tmp_path / "logs")
    monkeypatch.setattr(experience_frontend, "load_local_config", lambda: cfg)
    handler = make_handler(db, history)
    server = __import__("http.server").server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        body = json.dumps(
            {"trade_date": "20261219", "code": "600001", "topic": "算力扩散", "correction": "AI服务器"},
            ensure_ascii=False,
        ).encode("utf-8")
        conn.request("POST", "/api/attribution-corrections", body=body, headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        payload = json.loads(response.read().decode("utf-8"))
        conn.close()
        assert response.status == 200 and payload["ok"] is True
        refreshed = build_api_payload("date=20261219&min_lianban=2", db)
        assert refreshed["relay"]["ladder"][0]["daily_attribution"][0] == "AI服务器"
        assert "notes" not in refreshed["home"]
        def classic():
            conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            conn.request("POST", "/api/attribution-corrections", body=body, headers={"Content-Type": "application/json"})
            status = conn.getresponse().status
            conn.close()
            return status

        api = handler.workspace
        api.config = replace(cfg, forbidden_legacy_paths=(str(tmp_path),), market_db_path=tmp_path / "other.db")
        before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
        assert classic() == 403
        api.config = replace(cfg, forbidden_legacy_paths=(str(tmp_path),))
        assert classic() == 403
        assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
        api.config = cfg
        for broken in ("[", "{}", "[4]"):
            with closing(sqlite3.connect(db)) as sql, sql:
                sql.execute("UPDATE zt_daily_attributions SET correction_history_json=? WHERE topic='算力扩散'", (broken,))
            assert classic() == 400
            scope = dict(date="20261219", code="600001")
            rev = api.request("correction-read", scope)["data"]["revision"]
            with pytest.raises(WorkspaceError):
                api.request("correction-save", dict(**scope, topic="算力扩散", correction="新值", revision=rev))
            with closing(sqlite3.connect(db)) as sql:
                assert sql.execute("""SELECT correction_history_json,user_correction FROM zt_daily_attributions
                                      WHERE topic='算力扩散'""").fetchone() == (broken, "AI服务器")
    finally:
        server.shutdown()
        server.server_close()


def test_classic_corrections_remain_reachable_with_built_assets(tmp_path, monkeypatch):
    from http.server import ThreadingHTTPServer
    from scripts import experience_frontend

    assert "\\`" not in HTML and 'Number.isFinite(value)' in HTML
    (tmp_path / "index.html").write_text("built", encoding="utf-8")
    monkeypatch.setattr(experience_frontend, "FRONTEND_DIST", tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tmp_path / "empty.db"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for url, expected in [("/", "built"), ("/?classic=1&trade-date=20261219", HTML)]:
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            conn.request("GET", url)
            assert conn.getresponse().read().decode("utf-8") == expected
            conn.close()
    finally:
        server.shutdown()
        server.server_close()
