"""Offline drift-detection tests enforcing docs/DATA_CONTRACTS.md and dev-standards rules."""

from __future__ import annotations

import ast
from pathlib import Path
import re

from src.config import REPO_ROOT
from src.db import get_connection, init_db
from src.history_store import get_history_connection, init_history_db


def _list_src_dataclasses() -> set[str]:
    names: set[str] = set()
    for py_file in sorted((REPO_ROOT / "src").rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for dec in node.decorator_list:
                is_dc = (isinstance(dec, ast.Name) and dec.id == "dataclass") or (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Name)
                    and dec.func.id == "dataclass"
                )
                if is_dc:
                    names.add(node.name)
    return names


def test_every_sqlite_and_duckdb_table_is_documented_in_data_contracts(tmp_path: Path):
    contracts_path = REPO_ROOT / "docs" / "DATA_CONTRACTS.md"
    assert contracts_path.is_file(), "Missing single-source-of-truth docs/DATA_CONTRACTS.md"
    contracts_text = contracts_path.read_text(encoding="utf-8")

    # 1. Inspect every real SQLite table created by init_db()
    sql_db = tmp_path / "market.db"
    init_db(sql_db)
    with get_connection(sql_db) as conn:
        sqlite_tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
    assert len(sqlite_tables) >= 13
    for tbl in sorted(sqlite_tables):
        assert f"`{tbl}`" in contracts_text, (
            f"SQLite table '{tbl}' is missing from docs/DATA_CONTRACTS.md — update the contract registry & changelog!"
        )

    # 2. Inspect every real DuckDB table created by init_history_db()
    duck_db = tmp_path / "history.duckdb"
    init_history_db(duck_db)
    with get_history_connection(duck_db, read_only=True) as conn:
        duck_tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='main'"
            ).fetchall()
        }
    assert len(duck_tables) >= 15
    for tbl in sorted(duck_tables):
        assert f"`{tbl}`" in contracts_text, (
            f"DuckDB table '{tbl}' is missing from docs/DATA_CONTRACTS.md — update the contract registry & changelog!"
        )


def test_every_src_dataclass_is_documented_in_data_contracts():
    contracts_text = (REPO_ROOT / "docs" / "DATA_CONTRACTS.md").read_text(encoding="utf-8")
    dataclasses = _list_src_dataclasses()
    assert len(dataclasses) >= 15

    for dc_name in sorted(dataclasses):
        assert f"`{dc_name}`" in contracts_text, (
            f"Dataclass '{dc_name}' in src/*.py is missing from docs/DATA_CONTRACTS.md!"
        )


def test_data_contracts_changelog_and_governance_rule_links():
    contracts_text = (REPO_ROOT / "docs" / "DATA_CONTRACTS.md").read_text(encoding="utf-8")
    assert "Contract Changelog" in contracts_text
    assert "`v1.12.0`" in contracts_text
    assert "schema_migrations" in contracts_text
    assert "sync_jobs_YYYYMM.jsonl" in contracts_text

    rule_path = REPO_ROOT / ".agents" / "rules" / "dev-standards-and-contracts.md"
    assert rule_path.is_file()
    rule_text = rule_path.read_text(encoding="utf-8")
    assert re.search(r"^trigger:\s*always_on\s*$", rule_text, flags=re.MULTILINE)
    assert "DATA_CONTRACTS.md" in rule_text

    agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    gemini_text = (REPO_ROOT / "GEMINI.md").read_text(encoding="utf-8")
    assert "docs/DATA_CONTRACTS.md" in agents_text
    assert "docs/DATA_CONTRACTS.md" in gemini_text
    assert "dev-standards-and-contracts.md" in gemini_text
