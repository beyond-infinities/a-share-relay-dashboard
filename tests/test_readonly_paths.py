"""Special filenames must refer to the same database for reads and writes."""

from contextlib import closing
import sqlite3

import duckdb
import pytest

from src.diagnostics import _open_sqlite_ro, collect_readonly_diagnostics
from src.migrations import get_sqlite_schema_status


def test_read_only_uri_preserves_path_and_mode(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    names = ["中文 空格#1.db", "a%20b.db", "a b.db"]
    for version, name in enumerate(names, 1):
        with closing(sqlite3.connect(name)) as conn:
            conn.execute(f"PRAGMA user_version={version}")
            conn.execute(f"CREATE TABLE marker{version} (v INT)")
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    for version, name in enumerate(names, 1):
        report = collect_readonly_diagnostics(db_path=name, history_db_path="absent.duckdb")
        assert report.sqlite_schema["current_version"] == version
        assert report.sqlite_counts == {f"marker{version}": 0}
        with closing(_open_sqlite_ro(tmp_path / name)) as conn:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute(f"INSERT INTO marker{version} VALUES (1)")
    assert not get_sqlite_schema_status("absent#0.db").exists
    with pytest.raises(sqlite3.OperationalError):
        _open_sqlite_ro(tmp_path / "absent#0.db")
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_diagnostic_counts_escape_table_identifiers(tmp_path):
    market = tmp_path / "market.db"
    history = tmp_path / "history.duckdb"
    with closing(sqlite3.connect(market)) as conn, duckdb.connect(str(history)) as duck:
        for db in (conn, duck):
            db.execute('CREATE TABLE "select" (v INT)')
            db.execute('CREATE TABLE "sqlite""x" (v INT)')
            db.execute('CREATE TABLE "quoted "" field" (v INT)')
            db.execute('INSERT INTO "quoted "" field" VALUES (1)')
        conn.commit()
    report = collect_readonly_diagnostics(db_path=market, history_db_path=history)
    assert report.sqlite_counts == report.duckdb_counts == {"select": 0, 'quoted " field': 1, 'sqlite"x': 0}
    assert report.sqlite_schema["table_count"] == 3


def test_migration_backs_up_a_legacy_table_with_a_literal_quote(tmp_path):
    from src.db import init_db

    path = tmp_path / "中文 #1.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute('CREATE TABLE "sqlite""x" (v INT)')
        conn.execute('INSERT INTO "sqlite""x" VALUES (13)')
    init_db(path)
    backup, = list((tmp_path / "backups").glob("*.db"))
    with closing(_open_sqlite_ro(backup)) as old:
        assert old.execute('SELECT v FROM "sqlite""x"').fetchall()[0][0] == 13
        assert not old.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()


@pytest.mark.parametrize("name", ["market", "market[2]"])
def test_backup_rotation_is_scoped_and_keeps_the_new_copy(tmp_path, name):
    import os
    from src.migrations import backup_sqlite_database

    path = tmp_path / (name + ".db")
    folder = tmp_path / "backups"
    folder.mkdir()
    unrelated = [folder / row for row in (
        f"{name}_v2_v1_20250101_010101_000001.db", f"{name}_vdata_custom.db",
        f"{name}_v1_20250101_010101_000001.db", "market2_v1_auto_20250101_010101_000001.db",
        "market2_v1_20250101_010101_000001.db", f"{name}_v2_20250101_010101_123456.db.bak",
    )]
    for other in unrelated:
        other.write_bytes(b"unrelated")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE marker (v INT)")
        old = backup_sqlite_database(conn, path, old_version=0, keep=1)
        os.utime(old, (2100000000, 2100000000))
        conn.execute("INSERT INTO marker VALUES (7)")
        conn.commit()
        new = backup_sqlite_database(conn, path, old_version=1, keep=1)
    assert new.exists() and not old.exists()
    assert all(other.read_bytes() == b"unrelated" for other in unrelated)
    with closing(_open_sqlite_ro(new)) as result:
        assert result.execute("SELECT v FROM marker").fetchone()[0] == 7


def test_same_stem_backups_and_preexisting_file_are_never_overwritten(tmp_path, monkeypatch):
    from datetime import datetime
    from unittest.mock import Mock
    from src import migrations

    db = tmp_path / "market.db"
    other = tmp_path / "market.sqlite"
    instant = datetime(2024, 1, 10, 18, 0)
    monkeypatch.setattr(migrations, "datetime", Mock(now=Mock(return_value=instant)))
    with closing(sqlite3.connect(db)) as first, closing(sqlite3.connect(other)) as second:
        first.execute("CREATE TABLE original (v INT)")
        second.execute("CREATE TABLE other (v INT)")
        saved = migrations.backup_sqlite_database(first, db, old_version=0, keep=1)
        original = saved.read_bytes()
        alternate = migrations.backup_sqlite_database(second, other, old_version=0, keep=1)
        assert alternate != saved and alternate.is_file()
        first.execute("CREATE TABLE newer (v INT)")
        with pytest.raises(FileExistsError):
            migrations.backup_sqlite_database(first, db, old_version=0, keep=1)
        assert saved.read_bytes() == original


def test_failed_backup_does_not_rotate_or_leave_an_empty_copy(tmp_path):
    from unittest.mock import Mock
    from src.migrations import backup_sqlite_database

    path = tmp_path / "market.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE marker (v INT)")
        old = backup_sqlite_database(conn, path, old_version=1, keep=1)
    with pytest.raises(sqlite3.OperationalError):
        backup_sqlite_database(Mock(backup=Mock(side_effect=sqlite3.OperationalError)), path, old_version=2, keep=1)
    assert list(old.parent.iterdir()) == [old]


def test_legacy_backup_with_unknown_source_extension_is_retained(tmp_path):
    from src.migrations import backup_sqlite_database

    folder = tmp_path / "backups"
    folder.mkdir()
    legacy = folder / "market_v1_20250101_010101_000001.db"
    with closing(sqlite3.connect(tmp_path / "market.sqlite")) as source:
        source.execute("CREATE TABLE other (v INT)")
        with closing(sqlite3.connect(legacy)) as dst:
            source.backup(dst)
    before = legacy.read_bytes()
    path = tmp_path / "market.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE marker (v INT)")
        latest = backup_sqlite_database(conn, path, old_version=2, keep=1)
    assert latest.is_file() and legacy.read_bytes() == before
