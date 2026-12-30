"""Run against temporary stores and newly started interpreters only."""
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys

import duckdb
import pytest


def _fresh(script):
    source = "import sys\nsys.path.insert(0, sys.argv[1])\n" + script
    subprocess.run([sys.executable, "-I", "-B", "-c", source, str(Path(__file__).resolve().parents[1])],
                   check=True, timeout=60)


def test_connection_import_does_not_initialize_schema_layer():
    _fresh("""
from src.storage import duckdb_connection
assert not {"src.migrations", "src.storage.duckdb_core", "src.history_store"}.intersection(sys.modules)
""")


def test_one_lock_and_one_read_handle_across_status_evidence_and_facades(tmp_path, monkeypatch):
    from src import history_store, migrations
    from src.storage import availability, duckdb_connection as driver, duckdb_core as core

    db = tmp_path / "history.duckdb"
    assert not migrations.get_duckdb_schema_status(db).exists and not db.exists()
    assert history_store.get_history_connection is core.get_history_connection is driver.get_history_connection
    assert core.HistoryBusyError is driver.HistoryBusyError
    assert core.history_read_request is driver.history_read_request
    assert history_store._get_db_lock(db) is core._get_db_lock(db) is driver._get_db_lock(db)
    core.init_history_db(db)
    before = db.stat().st_mtime_ns
    original = duckdb.connect
    opened = []

    def count(path, *, read_only):
        opened.append(read_only)
        return original(path, read_only=read_only)

    monkeypatch.setattr(driver.duckdb, "connect", count)
    with core.history_read_request(db):
        with history_store.get_history_connection(db, read_only=True) as conn:
            assert conn.execute("SELECT 1").fetchone() == (1,)
        assert migrations.get_duckdb_schema_status(db).is_up_to_date
        availability.load_research_evidence("20240103", datetime(2024, 1, 3, 8, tzinfo=timezone.utc), db)
    assert opened == [True] and db.stat().st_mtime_ns == before


def test_new_reservation_while_opening_closes_handle(tmp_path, monkeypatch):
    from src.storage import duckdb_connection as driver, duckdb_core as core

    path = tmp_path / "sample.duckdb"
    core.init_history_db(path)
    states = iter([False, True])
    handles = []
    connect = duckdb.connect

    def remember(*args, **kwargs):
        conn = connect(*args, **kwargs)
        handles.append(conn)
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(driver, "reserved_elsewhere", lambda path: next(states))
        patch.setattr(driver.duckdb, "connect", remember)
        with pytest.raises(core.HistoryBusyError):
            with core.get_history_connection(path, read_only=True):
                pytest.fail("a newly reserved file reached the caller")
    assert len(handles) == 1
    with pytest.raises(duckdb.Error):
        handles[0].execute("SELECT 1")
    with driver.get_history_connection(path) as conn:
        conn.execute("CREATE TABLE marker AS SELECT 1 AS n")


def test_failed_upgrade_is_not_cached_or_retried_by_inspection(tmp_path):
    from src import migrations
    from src.storage import duckdb_core as core

    db = tmp_path / "v4.duckdb"
    with duckdb.connect(str(db)) as conn:
        migrations.run_duckdb_migrations(conn, migrations=migrations.DUCKDB_MIGRATIONS[:4])
        conn.execute("CREATE TABLE concept_versions AS SELECT 123 AS keep")
    with pytest.raises(duckdb.Error):
        core.init_history_db(db)
    assert migrations.get_duckdb_schema_status(db).current_version == 4
    with core.get_history_connection(db) as conn:
        assert conn.execute("SELECT * FROM concept_versions").fetchall() == [(123,)]
        conn.execute("ALTER TABLE concept_versions RENAME TO original_rows")
    core.init_history_db(db)
    assert migrations.get_duckdb_schema_status(db).is_up_to_date
    with core.get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT * FROM original_rows").fetchall() == [(123,)]


@pytest.mark.parametrize("first", ["strategies", "strategy_engine", "research_runs"])
def test_registry_simulator_and_archive_import_independently(first):
    _fresh(f"""
from src import {first}
if '{first}' == 'strategies':
    assert not {{"src.strategy_engine", "src.history_store", "src.research_runs"}}.intersection(sys.modules)
if '{first}' == 'strategy_engine':
    assert "src.research_runs" not in sys.modules
if '{first}' == 'research_runs':
    from dataclasses import asdict
    from src.strategies import STRATEGY_REGISTRY
    model = next(iter(STRATEGY_REGISTRY.values()))
    params = model.default_params()
    config = research_runs.BacktestConfig("20240108", "20240112")
    archive = dict(asdict(config), **params, replay=dict(strategy=model.name, parameters=list(params)))
    restored = research_runs.replay_settings(archive, config.start_date, config.end_date)
    assert restored == (model, params, config)
    assert "src.strategy_engine" not in sys.modules

from src import strategy_engine as engine, strategy_contract as contract, strategies, research_runs, research_trace
assert engine.BacktestConfig is contract.BacktestConfig is research_runs.BacktestConfig
assert engine.BaseStrategy is contract.BaseStrategy is strategies.BaseStrategy
assert engine.ParamSpec is contract.ParamSpec is strategies.ParamSpec
assert engine.RunTrace is research_runs.RunTrace is research_trace.RunTrace
assert strategies.STRATEGY_REGISTRY
assert all(isinstance(model, engine.BaseStrategy) for model in strategies.STRATEGY_REGISTRY.values())
""")


def test_trade_matching_and_evidence_can_run_without_ledger():
    _fresh("""
from src import trade_matching, trade_execution_evidence
assert not {"src.trade_ledger", "src.trade_analytics", "src.history_store", "src.db"}.intersection(sys.modules)
from src import trade_analytics, trade_ledger
assert trade_matching.match_round_trips is trade_execution_evidence.match_round_trips
assert trade_matching.match_round_trips is trade_ledger.match_round_trips is trade_analytics.match_round_trips
assert trade_matching.summarize_round_trips is trade_analytics.summarize_round_trips
""")


def test_src_imports_stay_acyclic():
    """Count function-local imports too, using the test planner's import resolution."""
    import ast
    from graphlib import TopologicalSorter

    from scripts.harness_test_plan import _imports, _module

    root = Path(__file__).resolve().parents[1]
    files = [p.relative_to(root).as_posix() for p in (root / "src").rglob("*.py")]
    modules = {_module(p) for p in files}
    graph = TopologicalSorter()
    for path in sorted(files):
        tree = ast.parse((root / path).read_bytes(), filename=path)
        for name in _imports(path, tree):
            while name:
                if name in modules:
                    graph.add(_module(path), name)
                name = name.rpartition(".")[0]
    graph.prepare()  # CycleError includes the offending chain.
