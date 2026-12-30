"""Versioned schema migration engine and pre-upgrade backup guards for SQLite and DuckDB.

Compatibility policy (enforced alongside docs/DATA_CONTRACTS.md):
- Class A (Safe Additive · Default): CREATE TABLE IF NOT EXISTS, ALTER TABLE ADD COLUMN
  with defaults/nullable, CREATE INDEX IF NOT EXISTS, JSON extension keys (`extra_json`).
- Class B (Derived Recomputation): Recompute derived analytics tables (`hist_market_daily`,
  `theme_waves`, `dragon_candidates`) without touching raw bars or user asset tables.
- Class C (Breaking · Prohibited by default): Primary key changes, column drops, or unit
  changes require an approved ADR in DECISIONS.md, pre-migration backup, and idempotent
  data migration script.

Protected user-asset tables that migrations MUST NEVER drop or truncate:
- SQLite: `daily_summary.notes`, `trade_executions`, `trade_round_trips` subjective tags,
  `strategy_runs`, `sync_job_logs`, `ui_usage_events`.
- DuckDB: `daily_bars`, `CUSTOM_*` rows in `concept_meta` / `stock_concepts`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable

import duckdb

SQLITE_SCHEMA_VERSION = 4
DUCKDB_SCHEMA_VERSION = 5
SQLITE_BACKUP_KEEP = 3


@dataclass
class MigrationStep:
    """One versioned, idempotent schema migration step."""

    version: int
    name: str
    compat_class: str  # "A" | "B" | "C"
    notes: str
    apply_fn: Callable[[Any], None]


@dataclass
class SchemaStatus:
    """Read-only snapshot of a local database's schema version and migration history."""

    engine: str
    db_path: str
    exists: bool
    current_version: int
    target_version: int
    table_count: int = 0
    migrations_applied: list[dict[str, Any]] = field(default_factory=list)
    is_up_to_date: bool = False


# ---------------------------------------------------------------------------
# SQLite helpers & migration registry
# ---------------------------------------------------------------------------


def sqlite_user_tables(conn: sqlite3.Connection) -> set[str]:
    """The underscore in SQLite's reserved prefix is literal."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND lower(name) NOT GLOB 'sqlite_*'"
    )
    return {str(row[0]) for row in rows}


def sqlite_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def sqlite_table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not sqlite_table_exists(conn, table):
        return set()
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r[1]) for r in rows}


def ensure_sqlite_columns(
    conn: sqlite3.Connection,
    table: str,
    col_defs: dict[str, str],
) -> list[str]:
    """Idempotently add missing Class-A columns to an existing SQLite table."""
    existing = sqlite_table_columns(conn, table)
    if not existing:
        return []
    added: list[str] = []
    for col_name, col_def in col_defs.items():
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
            added.append(col_name)
    return added


def get_sqlite_current_version(conn: sqlite3.Connection) -> int:
    """Return the highest applied SQLite schema version across PRAGMA user_version and schema_migrations."""
    pragma_row = conn.execute("PRAGMA user_version").fetchone()
    pragma_ver = int(pragma_row[0]) if pragma_row and pragma_row[0] is not None else 0
    tbl_ver = 0
    if sqlite_table_exists(conn, "schema_migrations"):
        row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
        tbl_ver = int(row[0]) if row and row[0] is not None else 0
    return max(pragma_ver, tbl_ver)


def backup_sqlite_database(
    conn: sqlite3.Connection,
    db_path: Path | str,
    *,
    old_version: int,
    keep: int = SQLITE_BACKUP_KEEP,
) -> Path | None:
    """Create an atomic WAL-safe online backup of SQLite before a schema upgrade and rotate old copies."""
    path = Path(db_path)
    if not path.exists() or path.stat().st_size == 0:
        return None
    backup_dir = path.parent / "backups"
    # Avoid sharing a rotation set between e.g. market.db and market.sqlite.
    if path.suffix != ".db":
        backup_dir = backup_dir / path.name
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    # Older releases dropped the source extension. Their files cannot be
    # safely assigned to one rotation set, even when the stem matches.
    backup_file = backup_dir / f"{path.stem}_v{old_version}_auto_{ts}.db"
    # Never open an existing backup for writing, even after a clock rollback.
    backup_file.touch(exist_ok=False)
    try:
        dst = sqlite3.connect(str(backup_file))
        try:
            conn.backup(dst)
        finally:
            dst.close()
    except BaseException:
        backup_file.unlink(missing_ok=True)
        raise

    if keep > 0:
        # Match only this database's generated names. Glob syntax also
        # interprets brackets in valid filenames and can select other stores.
        pattern = re.compile(re.escape(path.stem) + r"_v[0-9]+_auto_[0-9]{8}_[0-9]{6}_[0-9]{6}\.db")
        existing = sorted(
            (p for p in backup_dir.iterdir() if p != backup_file and pattern.fullmatch(p.name)
             and not p.is_symlink() and p.is_file()),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        # Reserve a slot for the just-completed backup regardless of mtimes.
        for stale in existing[keep - 1:]:
            try:
                stale.unlink()
            except OSError:
                pass

    return backup_file


def _sqlite_m1_baseline(conn: sqlite3.Connection) -> None:
    """V1 baseline: ensure legacy trade_round_trips / daily_summary / sync_job_logs additive columns exist."""
    ensure_sqlite_columns(
        conn,
        "trade_round_trips",
        {
            "entry_amount_ratio": "REAL",
            "entry_sector_rank": "INTEGER",
            "entry_bs_diagnosis": "TEXT NOT NULL DEFAULT ''",
            "exit_bs_diagnosis": "TEXT NOT NULL DEFAULT ''",
            "post_exit_3d_max_pct": "REAL",
            "strategy_tag": "TEXT NOT NULL DEFAULT ''",
            "mistake_tag": "TEXT NOT NULL DEFAULT ''",
            "review_note": "TEXT NOT NULL DEFAULT ''",
        },
    )
    ensure_sqlite_columns(
        conn,
        "daily_summary",
        {
            "notes": "TEXT NOT NULL DEFAULT ''",
        },
    )
    ensure_sqlite_columns(
        conn,
        "sync_job_logs",
        {
            "schema_version": "INTEGER NOT NULL DEFAULT 1",
            "extra_json": "TEXT NOT NULL DEFAULT '{}'",
        },
    )


def _sqlite_m2_daily_attribution(conn: sqlite3.Connection) -> None:
    """V2 Class-A addition for the raw same-day limit-up reason field."""
    ensure_sqlite_columns(
        conn,
        "zt_pool",
        {"daily_attribution": "TEXT NOT NULL DEFAULT ''"},
    )


def _sqlite_m3_daily_attribution_records(conn: sqlite3.Connection) -> None:
    """V3 Class-A table for source evidence, AI drafts, and scoped user corrections."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS zt_daily_attributions (
            trade_date TEXT NOT NULL,
            code TEXT NOT NULL,
            topic TEXT NOT NULL DEFAULT '',
            raw_reason TEXT NOT NULL DEFAULT '',
            source_name TEXT NOT NULL DEFAULT '',
            source_ref TEXT NOT NULL DEFAULT '',
            source_time TEXT NOT NULL DEFAULT '',
            evidence_time TEXT NOT NULL DEFAULT '',
            source_status TEXT NOT NULL DEFAULT 'pending',
            ai_judgment TEXT NOT NULL DEFAULT '',
            user_correction TEXT NOT NULL DEFAULT '',
            correction_history_json TEXT NOT NULL DEFAULT '[]',
            corrected_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (trade_date, code, topic)
        );
        CREATE INDEX IF NOT EXISTS idx_zt_daily_attr_date ON zt_daily_attributions(trade_date);
        CREATE INDEX IF NOT EXISTS idx_zt_daily_attr_code ON zt_daily_attributions(trade_date, code);
        """
    )


def _sqlite_m4_daily_attribution_event_time(conn: sqlite3.Connection) -> None:
    """V4 Class-A field for rejecting late messages as same-day causal evidence."""
    ensure_sqlite_columns(
        conn,
        "zt_daily_attributions",
        {"limit_up_time": "TEXT NOT NULL DEFAULT ''"},
    )


SQLITE_MIGRATIONS: tuple[MigrationStep, ...] = (
    MigrationStep(
        version=1,
        name="baseline_v1_11_0_sqlite_versioning",
        compat_class="A",
        notes="Establish schema_migrations baseline and ensure additive legacy columns on market.db",
        apply_fn=_sqlite_m1_baseline,
    ),
    MigrationStep(
        version=2,
        name="daily_attribution_v2_zt_pool",
        compat_class="A",
        notes="Keep optional same-day limit-up reason evidence without changing existing rows",
        apply_fn=_sqlite_m2_daily_attribution,
    ),
    MigrationStep(
        version=3,
        name="daily_attribution_v3_evidence_corrections",
        compat_class="A",
        notes="Store source provenance, AI drafts, and per-day per-stock topic corrections separately from raw行情",
        apply_fn=_sqlite_m3_daily_attribution_records,
    ),
    MigrationStep(
        version=4,
        name="daily_attribution_v4_event_time_guard",
        compat_class="A",
        notes="Record limit-up event time so later messages cannot become same-day causal evidence",
        apply_fn=_sqlite_m4_daily_attribution_event_time,
    ),
)


def run_sqlite_migrations(
    conn: sqlite3.Connection,
    db_path: Path | str,
    *,
    had_existing_tables: bool = False,
    create_backup: bool = True,
    migrations: tuple[MigrationStep, ...] = SQLITE_MIGRATIONS,
) -> tuple[list[int], Path | None]:
    """Run all pending SQLite schema migrations idempotently; returns (applied_versions, backup_path)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT ''
        )
        """
    )
    current_ver = get_sqlite_current_version(conn)
    pending = [m for m in sorted(migrations, key=lambda s: s.version) if m.version > current_ver]
    if not pending:
        # Even setting the same value writes a WAL frame and invalidates read caches.
        if current_ver > 0 and conn.execute("PRAGMA user_version").fetchone()[0] < current_ver:
            conn.execute(f"PRAGMA user_version = {int(current_ver)}")
        return [], None

    backup_path: Path | None = None
    if create_backup and had_existing_tables:
        backup_path = backup_sqlite_database(conn, db_path, old_version=current_ver)

    applied: list[int] = []
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for step in pending:
        step.apply_fn(conn)
        conn.execute(
            """
            INSERT OR REPLACE INTO schema_migrations (version, name, applied_at, notes)
            VALUES (?, ?, ?, ?)
            """,
            (int(step.version), step.name, now_str, f"[Class {step.compat_class}] {step.notes}"),
        )
        conn.execute(f"PRAGMA user_version = {int(step.version)}")
        applied.append(int(step.version))

    return applied, backup_path


def get_sqlite_schema_status(db_path: Path | str) -> SchemaStatus:
    """Inspect SQLite schema version and applied migrations strictly in read-only mode."""
    path = Path(db_path)
    if not path.exists():
        return SchemaStatus(
            engine="sqlite",
            db_path=str(path),
            exists=False,
            current_version=0,
            target_version=SQLITE_SCHEMA_VERSION,
            is_up_to_date=False,
        )
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    try:
        tables = sqlite_user_tables(conn)
        cur_ver = get_sqlite_current_version(conn)
        applied_rows: list[dict[str, Any]] = []
        if "schema_migrations" in tables:
            for r in conn.execute(
                "SELECT version, name, applied_at, notes FROM schema_migrations ORDER BY version ASC"
            ).fetchall():
                applied_rows.append(
                    {
                        "version": int(r[0]),
                        "name": str(r[1]),
                        "applied_at": str(r[2]),
                        "notes": str(r[3]),
                    }
                )
        return SchemaStatus(
            engine="sqlite",
            db_path=str(path),
            exists=True,
            current_version=cur_ver,
            target_version=SQLITE_SCHEMA_VERSION,
            table_count=len(tables),
            migrations_applied=applied_rows,
            is_up_to_date=(cur_ver >= SQLITE_SCHEMA_VERSION),
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DuckDB helpers & migration registry
# ---------------------------------------------------------------------------


def duckdb_table_exists(conn: duckdb.DuckDBPyConnection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_schema = 'main' AND table_name = ?",
        [table],
    ).fetchone()
    return row is not None


def duckdb_table_columns(conn: duckdb.DuckDBPyConnection, table: str) -> set[str]:
    if not duckdb_table_exists(conn, table):
        return set()
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'main' AND table_name = ?",
        [table],
    ).fetchall()
    return {str(r[0]) for r in rows}


def ensure_duckdb_columns(
    conn: duckdb.DuckDBPyConnection,
    table: str,
    col_defs: dict[str, str],
) -> list[str]:
    """Idempotently add missing Class-A columns to an existing DuckDB table."""
    existing = duckdb_table_columns(conn, table)
    if not existing:
        return []
    added: list[str] = []
    for col_name, col_def in col_defs.items():
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
            added.append(col_name)
    return added


def get_duckdb_current_version(conn: duckdb.DuckDBPyConnection) -> int:
    if not duckdb_table_exists(conn, "schema_migrations"):
        return 0
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _duckdb_m1_baseline(conn: duckdb.DuckDBPyConnection) -> None:
    """V1 baseline: ensure additive columns exist across legacy history.duckdb tables without altering rows."""
    ensure_duckdb_columns(
        conn,
        "daily_bars",
        {
            "tradestatus": "INTEGER DEFAULT 1",
            "is_st": "INTEGER DEFAULT 0",
            "is_zt": "INTEGER DEFAULT 0",
            "is_dt": "INTEGER DEFAULT 0",
            "touched_zt": "INTEGER DEFAULT 0",
            "lianban_count": "INTEGER DEFAULT 0",
        },
    )
    ensure_duckdb_columns(
        conn,
        "concept_meta",
        {
            "is_noise": "INTEGER DEFAULT 0",
        },
    )
    ensure_duckdb_columns(
        conn,
        "dragon_candidates",
        {
            "close_above_vwap": "INTEGER",
            "above_vwap_ratio": "DOUBLE",
            "intraday_div_to_zt": "INTEGER",
            "first_mover_rank": "INTEGER",
        },
    )


def _duckdb_m2_derived_state(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS derived_refresh_state (
            stage VARCHAR PRIMARY KEY,
            inputs VARCHAR NOT NULL,
            outputs VARCHAR NOT NULL
        )
    """)


def _duckdb_m3_smart_pending(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS smart_gap_pending (
            target_date VARCHAR NOT NULL,
            trade_date VARCHAR NOT NULL,
            code VARCHAR NOT NULL,
            PRIMARY KEY (target_date, trade_date, code)
        )
    """)


def _duckdb_m4_wave_progress(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS wave_refresh_progress (
            id INTEGER PRIMARY KEY CHECK (id=1),
            completed_date VARCHAR NOT NULL,
            pending_start VARCHAR NOT NULL,
            pending_cutoff VARCHAR NOT NULL,
            run_id VARCHAR NOT NULL
        )
    """)


def _duckdb_m5_observations(conn: duckdb.DuckDBPyConnection) -> None:
    from src.storage.availability import create_tables

    create_tables(conn)


DUCKDB_MIGRATIONS: tuple[MigrationStep, ...] = (
    MigrationStep(
        version=1,
        name="baseline_v1_11_0_duckdb_versioning",
        compat_class="A",
        notes="Establish schema_migrations baseline and ensure additive legacy columns on history.duckdb",
        apply_fn=_duckdb_m1_baseline,
    ),
    MigrationStep(
        version=2, name="derived_refresh_state", compat_class="A",
        notes="Validated input and output fingerprints for incremental rollups and wave scoring",
        apply_fn=_duckdb_m2_derived_state,
    ),
    MigrationStep(
        version=3, name="smart_gap_pending", compat_class="A",
        notes="Pending active daily bars for recovery after a partial batch",
        apply_fn=_duckdb_m3_smart_pending,
    ),
    MigrationStep(
        version=4, name="wave_refresh_progress", compat_class="A",
        notes="Last completed wave session and interrupted scoring window",
        apply_fn=_duckdb_m4_wave_progress,
    ),
    MigrationStep(
        version=5, name="research_observations", compat_class="A",
        notes="Local observation times for stock, roster, theme and daily bar revisions",
        apply_fn=_duckdb_m5_observations,
    ),
)


def run_duckdb_migrations(
    conn: duckdb.DuckDBPyConnection,
    *,
    migrations: tuple[MigrationStep, ...] = DUCKDB_MIGRATIONS,
) -> list[int]:
    """Run all pending DuckDB schema migrations idempotently; returns applied version numbers."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name VARCHAR NOT NULL,
            applied_at VARCHAR NOT NULL,
            notes VARCHAR NOT NULL DEFAULT ''
        )
        """
    )
    current_ver = get_duckdb_current_version(conn)
    pending = [m for m in sorted(migrations, key=lambda s: s.version) if m.version > current_ver]
    if not pending:
        return []

    applied: list[int] = []
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for step in pending:
        conn.execute("BEGIN TRANSACTION")
        try:
            step.apply_fn(conn)
            conn.execute(
                """INSERT INTO schema_migrations (version, name, applied_at, notes)
                   VALUES (?, ?, ?, ?)""",
                [int(step.version), step.name, now_str, f"[Class {step.compat_class}] {step.notes}"],
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        applied.append(int(step.version))

    return applied


def get_duckdb_schema_status(db_path: Path | str) -> SchemaStatus:
    """Inspect DuckDB schema version and applied migrations strictly in read-only mode."""
    path = Path(db_path)
    if not path.exists():
        return SchemaStatus(
            engine="duckdb",
            db_path=str(path),
            exists=False,
            current_version=0,
            target_version=DUCKDB_SCHEMA_VERSION,
            is_up_to_date=False,
        )
    # Use serialized history connection in read_only mode to avoid lock conflicts with active app
    from src.storage.duckdb_connection import get_history_connection

    with get_history_connection(path, read_only=True) as conn:
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
            ).fetchall()
        ]
        cur_ver = get_duckdb_current_version(conn)
        applied_rows: list[dict[str, Any]] = []
        if "schema_migrations" in tables:
            for r in conn.execute(
                "SELECT version, name, applied_at, notes FROM schema_migrations ORDER BY version ASC"
            ).fetchall():
                applied_rows.append(
                    {
                        "version": int(r[0]),
                        "name": str(r[1]),
                        "applied_at": str(r[2]),
                        "notes": str(r[3]),
                    }
                )
        return SchemaStatus(
            engine="duckdb",
            db_path=str(path),
            exists=True,
            current_version=cur_ver,
            target_version=DUCKDB_SCHEMA_VERSION,
            table_count=len(tables),
            migrations_applied=applied_rows,
            is_up_to_date=(cur_ver >= DUCKDB_SCHEMA_VERSION),
        )
