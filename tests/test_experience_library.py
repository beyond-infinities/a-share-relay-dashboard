from dataclasses import replace
from types import SimpleNamespace
import pytest

from src.config import load_local_config
from src.experience_workspace import Workspace, WorkspaceError
from src.storage import duckdb_concepts as concepts
from src.storage.duckdb_core import get_history_connection, init_history_db


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    db = tmp_path / "history.duckdb"
    cfg = replace(load_local_config(), history_db_path=db, market_db_path=tmp_path / "market.db",
                  data_dir=tmp_path, log_dir=tmp_path / "logs")
    api = Workspace(cfg.market_db_path, db, cfg)
    init_history_db(db)
    with get_history_connection(db) as conn:
        conn.execute("INSERT INTO stock_meta(code,bs_code,name,updated_at) VALUES "
                     "('600001','a','甲','1'),('600002','b','乙','1')")
    concepts.upsert_concept_members("EM_1", "原标签", ["600001"], db_path=db)
    concepts.upsert_concept_members("CUSTOMx1", "非精选", ["600001"], db_path=db)
    calls = []

    def submit(title, options, **kw):
        calls.append(options)
        return True, SimpleNamespace(job_id="fake")

    monkeypatch.setattr(api.jobs, "submit_pipeline", submit)
    return api, calls


def test_library_match_save_overlap_replace_and_delete(lib, monkeypatch):
    api, calls = lib
    assert not api.request("themes", {})["data"]["rows"]
    spec = {"name": "主题", "text": "甲、600001，乙  缺失"}
    preview = api.themes("theme-preview", spec)
    assert len(preview["matched"]) == 2 and preview["unmatched"] == ["缺失"]
    assert calls == []
    saved = api.themes("theme-save", dict(spec, revision=preview["revision"]))
    assert saved["job"] == "fake" and len(calls) == 1
    options = calls[0]
    assert options.rebuild_waves and options.wave_incremental_days == 60
    assert not (options.sync_eod or options.sync_concepts or options.sync_5m or options.refresh_trades)
    row = api.themes("themes", {})["rows"][0]
    assert row["members"] == preview["matched"]
    with pytest.raises(WorkspaceError):
        api.themes("theme-save", dict(spec, revision=preview["revision"]))
    monkeypatch.setattr(api.jobs, "submit_pipeline", lambda *a, **kw: (False, "busy"))
    spec["text"] = "甲"
    second = api.themes("theme-preview", spec)
    assert api.themes("theme-save", dict(spec, revision=second["revision"]))["job"] is None
    for code in (saved["code"], "EM_1", "CUSTOMx1"):
        with pytest.raises(WorkspaceError):
            api.themes("theme-delete", dict(code=code, revision=row["revision"]))
    current = api.themes("themes", {})["rows"][0]
    api.themes("theme-delete", dict(code=saved["code"], revision=current["revision"]))
    assert not api.themes("themes", {})["rows"]
    with get_history_connection(api.history, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM stock_concepts").fetchone()[0] == 2


def test_library_missing_unknown_and_rollback(lib, monkeypatch):
    api, calls = lib
    args = dict(name="题材", text="无")
    with pytest.raises(WorkspaceError):
        api.themes("theme-save", dict(args, revision=api.themes("theme-preview", args)["revision"]))
    args["text"] = "甲"
    revision = api.themes("theme-preview", args)["revision"]

    def fail(conn, *values):
        conn.execute("DELETE FROM stock_concepts")
        raise RuntimeError

    monkeypatch.setattr(concepts, "_replace_members", fail)
    with pytest.raises(RuntimeError):
        api.themes("theme-save", dict(args, revision=revision))
    with get_history_connection(api.history, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM stock_concepts").fetchone()[0] == 2
    api.history = api.history.parent / "missing.duckdb"
    assert not api.themes("themes", {})["stocks"]
    assert not calls and not api.history.exists()


def test_legacy_theme_retains_id_and_rejects_ambiguity(lib):
    api, _ = lib
    concepts.upsert_concept_members("CUSTOM_ASCEND", "旧题材", ["600001"], db_path=api.history)
    args = dict(name="旧题材", text="乙")
    p = api.themes("theme-preview", args)
    assert p["code"] == "CUSTOM_ASCEND" and p["previous"]
    api.themes("theme-save", dict(args, revision=p["revision"]))
    rows = api.themes("themes", {})["rows"]
    assert len(rows) == 1 and rows[0]["members"] == [{"code": "600002", "name": "乙"}]
    concepts.upsert_concept_members("CUSTOM_TWO", "旧题材", ["600002"], db_path=api.history)
    with pytest.raises(WorkspaceError):
        api.themes("theme-preview", args)


def test_existing_invalid_config_cannot_fall_back_for_writes(tmp_path, monkeypatch):
    config_path = tmp_path / "invalid.toml"
    config_path.write_text("[broken", encoding="utf-8")
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(config_path))
    cfg = load_local_config(base_dir=tmp_path)
    assert not cfg.config_loaded
    api = Workspace(cfg.market_db_path, cfg.history_db_path, cfg)
    with pytest.raises(WorkspaceError):
        api.check_write()
