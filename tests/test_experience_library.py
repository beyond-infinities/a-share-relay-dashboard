from dataclasses import replace
from types import SimpleNamespace
import pytest

from src.config import load_local_config
from src.experience_workspace import Workspace, WorkspaceError
from src.storage import duckdb_concepts as concepts
from src.storage.duckdb_core import get_history_connection, init_history_db
from src.storage.store_locks import reserve_stores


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


def test_stock_search_reads_only_local_directory(lib):
    api, calls = lib

    def search(query):
        return api.request("stock-search", dict(query=query))["data"]

    assert search(" 甲 ") == search("600001") == dict(
        rows=[dict(code="600001", name="甲")], available=True, more=False)
    assert not search("%")["rows"] and search("_")["available"]
    with get_history_connection(api.history) as db:
        db.executemany("INSERT INTO stock_meta(code,bs_code,name,updated_at) VALUES (?,?,?,?)",
                       [(str(600100 + i), str(i), "A股样本", "1") for i in range(20)] +
                       [("600120", "20", "A", "1")])
    assert search("a")["rows"][0] == dict(code="600120", name="A")
    page = search("600")
    assert page["more"] and len(page["rows"]) == 20 and page["rows"][0]["code"] == "600001"
    for value in ("", "  ", "a" * 33, None, 123):
        with pytest.raises(WorkspaceError):
            search(value)
    api.history = api.history.parent / "absent.duckdb"
    assert search("乙") == dict(rows=[], available=False, more=False)
    assert not calls and not api.history.exists() and not api.market.exists()


def test_theme_preview_binds_input_and_stock_mapping(lib):
    api, calls = lib
    args = dict(name="主题", text="甲")
    args["revision"] = api.themes("theme-preview", args)["revision"]
    with pytest.raises(WorkspaceError):
        api.themes("theme-save", dict(args, text="乙"))
    with get_history_connection(api.history) as conn:
        conn.execute("UPDATE stock_meta SET name=CASE code WHEN '600001' THEN '乙' ELSE '甲' END")
    with pytest.raises(WorkspaceError) as error:
        api.themes("theme-save", args)
    assert error.value.status == 409 and not calls and not api.themes("themes", {})["rows"]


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
    assert api.themes("theme-delete", dict(code=saved["code"], revision=current["revision"]))["job"] is None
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


@pytest.mark.parametrize("action", ["theme-save", "theme-delete"])
def test_theme_revision_and_members_rollback_together(lib, monkeypatch, action):
    api, calls = lib
    code = "CUSTOM_ORIGINAL"
    concepts.upsert_concept_members(code, "旧题材", ["600001"], db_path=api.history)
    original = api.themes("themes", {})["rows"]
    args = dict(name="旧题材", text="乙")
    if action == "theme-save":
        args["revision"] = api.themes("theme-preview", args)["revision"]
    else:
        args = dict(code=code, revision=original[0]["revision"])

    def history():
        with get_history_connection(api.history, read_only=True) as db:
            return db.execute("SELECT * FROM concept_versions WHERE concept_code=?", [code]).fetchall()

    before = history()
    assert before
    record = concepts.availability.record_themes

    def fail_after_history(*params):
        record(*params)
        raise RuntimeError("after version insert")

    monkeypatch.setattr(concepts.availability, "record_themes", fail_after_history)
    with pytest.raises(RuntimeError, match="after version insert"):
        api.request(action, args)
    assert not calls and history() == before
    assert api.themes("themes", {})["rows"] == original


def test_queue_failure_after_theme_commit_does_not_undo_members(lib, monkeypatch):
    api, calls = lib
    args = dict(name="示例", text="甲")
    preview = api.request("theme-preview", args)["data"]

    def failed_submit(*params, **kwargs):
        with reserve_stores(api.history):
            calls.append(api.themes("themes", {})["rows"])
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(api.jobs, "submit_pipeline", failed_submit)
    saved = api.request("theme-save", dict(args, revision=preview["revision"]))["data"]
    assert saved == {"code": preview["code"], "job": None}
    assert len(calls) == 1 and calls[0][0]["members"] == preview["matched"]
    assert api.request("themes", {})["data"]["rows"] == calls[0]
