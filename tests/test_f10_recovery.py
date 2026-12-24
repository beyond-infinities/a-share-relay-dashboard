"""F10 source failures must never look like verified empty concept lists."""
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from src import concept_sync as cs, pipeline
from src.experience_sync import _job
from src.storage import duckdb_concepts as store
from src.storage.duckdb_core import get_history_connection


def snapshot(db):
    with get_history_connection(db, read_only=True) as conn:
        return [conn.execute("SELECT * FROM " + table + " ORDER BY ALL").fetchall()
                for table in ("stock_concepts", "concept_meta", "stock_f10_checkpoint", "concept_daily")]


@pytest.mark.parametrize("payload", [
    {}, {"ssbk": None}, {"ssbk": {}}, {"ssbk": [{}]}, {"ssbk": [{"IS_PRECISE": None}]},
    {"ssbk": [dict(IS_PRECISE=1, BOARD_CODE="BK0123")]},
    {"ssbk": [dict(IS_PRECISE=1, BOARD_CODE="BK0123", BOARD_NAME="算力"), None]},
])
def test_malformed_response_preserves_old_links_and_checkpoint(monkeypatch, tmp_path, payload):
    db = tmp_path / "test.duckdb"
    store.upsert_f10_stock_concepts({"000001": [("BK0001", "old")]}, db_path=db)
    before = snapshot(db)
    response = Mock(status_code=200)
    response.json.return_value = payload
    session = Mock()
    session.get.return_value = response
    monkeypatch.setattr(cs, "http_session", lambda **kw: nullcontext(session))
    monkeypatch.setattr(cs.time, "sleep", lambda *_: None)
    report = cs.sync_f10_incremental_concepts(codes=["000001"], force=True, db_path=db)
    assert report.errors and not report.synced_boards
    assert snapshot(db) == before


def test_checkpoint_must_match_and_batch_must_commit_together(tmp_path):
    db = tmp_path / "test.duckdb"
    store.upsert_f10_stock_concepts({"000001": [("BK1", "old")], "000002": []}, db_path=db)
    before = snapshot(db)
    with get_history_connection(db) as conn:
        conn.execute("CREATE UNIQUE INDEX simulate_failure ON stock_f10_checkpoint(tag_count)")
    with pytest.raises(Exception, match="(?i)(unique|constraint|duplicate)"):
        store.upsert_f10_stock_concepts({"1": []}, db_path=db)
    assert snapshot(db) == before
    with get_history_connection(db) as conn:
        conn.execute("DELETE FROM stock_concepts WHERE code='000001'")
    assert store.load_f10_tagged_codes(db) == {"000002"}


def test_partial_refresh_does_not_reactivate_unrelated_noise(tmp_path, monkeypatch):
    db = tmp_path / "test.duckdb"
    store.upsert_f10_stock_concepts({"000003": [("Old", "old")]}, db_path=db)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE concept_meta SET is_noise=1, updated_at='before'")
    monkeypatch.setattr(cs, "_fetch_one_stock_f10_concepts", lambda c, *_:
                        (c, [("New", "new")], "failed" if c == "000002" else None))
    report = cs.sync_f10_incremental_concepts(codes=["000001", "000002"], db_path=db)
    assert report.synced_boards == 1 and report.errors
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT is_noise,updated_at FROM concept_meta WHERE concept_code='EM_Old'").fetchone() == (
            1, "before")


def test_failed_f10_cli_does_not_score(monkeypatch, capsys):
    import sys
    from src import theme_engine

    monkeypatch.setattr(sys, "argv", ["sync", "--source", "f10", "--bypass-proxy"])
    monkeypatch.setattr(cs, "sync_f10_incremental_concepts", Mock(return_value=cs.ConceptSyncReport(
        total_boards=2, synced_boards=1, errors=["private"])))
    score = Mock(return_value=(0, 0))
    monkeypatch.setattr(theme_engine, "build_theme_waves_and_dragons", score)
    with pytest.raises(SystemExit) as exc:
        cs.main()
    assert exc.value.code != 0 and not score.called and "private" not in capsys.readouterr().out


def test_partial_force_refresh_keeps_shared_noise_hidden(tmp_path, monkeypatch):
    db = tmp_path / "test.duckdb"
    shared = [("Tiny", "too small")]
    store.upsert_f10_stock_concepts({"000001": shared, "000002": shared}, db_path=db)
    cs.rebuild_concept_daily(db, min_members=4)
    assert store.load_stock_concept_tags_map(db_path=db) == {}
    monkeypatch.setattr(cs, "_fetch_one_stock_f10_concepts", lambda c, *_:
                        (c, shared, "failed" if c == "000002" else None))
    report = cs.sync_f10_incremental_concepts(codes=["000001", "000002"], force=True, db_path=db)
    assert report.errors and report.synced_boards == 1
    assert store.load_stock_concept_tags_map(db_path=db) == {}


@pytest.mark.parametrize("n", [0, 1, 2])
def test_pipeline_keeps_valid_batches_but_exposes_failure(monkeypatch, tmp_path, n):
    db = tmp_path / "test.duckdb"
    codes = ["000001", "000002"]
    monkeypatch.setattr(pipeline, "collect_recent_active_codes", lambda **kw: codes)
    monkeypatch.setattr(cs, "_fetch_one_stock_f10_concepts", lambda c, *_:
                        (c, [], "invalid source" if c in codes[:n] else None))
    wave = Mock(return_value=(0, 0))
    monkeypatch.setattr(pipeline, "build_theme_waves_and_dragons", wave)
    options = pipeline.PipelineOptions(sync_eod=False, rebuild_waves=True, refresh_trades=False)

    def run():
        return pipeline.run_unified_sync_pipeline(options, db_path=tmp_path / "test.db", history_db_path=db)

    report = run()
    assert report.all_ok == (not n)
    assert wave.call_count == int(not n)
    assert store.load_f10_tagged_codes(db) == set(codes[n:])
    from dataclasses import asdict
    job = _job(dict(job_id="a"*10, job_type="pipeline", started_at="2026-12-01 12:00:00",
                    db_delta={}, elapsed_sec=1, status="failed" if n else "completed", **asdict(report)))
    assert job["partial_write"] == (n == 1)
    assert job["steps"][0]["issue"] == ("f10_incomplete" if n else "")
    assert job["steps"][1]["skipped"] == bool(n)
    assert "invalid source" not in str(job)
    fetch = Mock(side_effect=lambda c, *_: (c, [], None))
    monkeypatch.setattr(cs, "_fetch_one_stock_f10_concepts", fetch)
    assert run().all_ok and fetch.call_count == n
    assert run().all_ok and fetch.call_count == n
