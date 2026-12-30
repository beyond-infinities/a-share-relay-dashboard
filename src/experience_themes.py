"""Preview and edit custom themes, then request wave rebuilding after commit."""
import re

from src.pipeline import PipelineOptions
from src.storage import duckdb_concepts as concepts
from src.storage.duckdb_core import get_history_connection, init_history_db
from src.storage.store_locks import reserve_stores
from src.workspace_contract import require, version


def _library(conn):
    rows = {}
    for code, name, updated, stock, label in conn.execute("""
        SELECT m.concept_code, m.concept_name, m.updated_at, s.code, t.name
        FROM concept_meta m LEFT JOIN stock_concepts s ON m.concept_code=s.concept_code
        LEFT JOIN stock_meta t ON s.code=t.code
        WHERE starts_with(m.concept_code, 'CUSTOM_')
        ORDER BY m.updated_at DESC, m.concept_code, s.code
    """).fetchall():
        row = rows.setdefault(code, dict(code=code, name=name, updated=updated, members=[]))
        if stock:
            row["members"].append(dict(code=stock, name=label or ""))
    for row in rows.values():
        row["revision"] = version(row)
    return rows


def _preview(conn, rows, args):
    name = args["name"].strip()
    require(name and args["text"].strip())
    same = [key for key, row in rows.items() if row["name"] == name]
    require(len(same) <= 1, "collision", 409)
    code = same[0] if same else concepts._custom_code(name)
    existing = rows.get(code)
    require(not existing or existing["name"] == name, "collision", 409)
    tokens = re.split(r"[\s,，、;；|]+", args["text"].strip())
    stocks = conn.execute("SELECT code, name FROM stock_meta ORDER BY code").fetchall()
    matched, unmatched = concepts._resolve(tokens, stocks)
    labels = dict(stocks)
    return dict(code=code, name=name, previous=existing,
                matched=[dict(code=s, name=labels.get(s, "")) for s in matched], unmatched=unmatched,
                revision=version(existing, name, args["text"], matched, unmatched))


def themes(api, action, args):
    fields = {"themes": set(), "theme-preview": {"name", "text"},
              "theme-save": {"name", "text", "revision"}, "theme-delete": {"code", "revision"}}
    require(set(args) == fields[action] and all(isinstance(v, str) and "\0" not in v for v in args.values()))
    if action in ("themes", "theme-preview"):
        if action == "themes" and not api.history.is_file():
            return dict(rows=[], stocks=False)
        require(api.history.is_file(), "no_stocks", 409)
        with get_history_connection(api.history, read_only=True) as conn:
            rows = _library(conn)
            if action == "themes":
                return dict(rows=list(rows.values()), stocks=bool(conn.execute("SELECT 1 FROM stock_meta LIMIT 1").fetchone()))
            return _preview(conn, rows, args)
    api.check_write()
    require(api.history.is_file(), "no_stocks", 409)
    with reserve_stores(api.history):
        init_history_db(api.history)
        with get_history_connection(api.history) as conn:
            conn.execute("BEGIN")
            rows = _library(conn)
            if action == "theme-delete":
                code = args["code"]
                require(code in rows and rows[code]["revision"] == args["revision"], "changed", 409)
                concepts._delete_members(conn, code)
            else:
                preview = _preview(conn, rows, args)
                require(preview["matched"] and args["revision"] == preview["revision"], "changed", 409)
                code = preview["code"]
                concepts._replace_members(conn, code, preview["name"], [m["code"] for m in preview["matched"]], 0)
            conn.execute("COMMIT")

    # Membership is already committed even when another task wins this slot.
    try:
        ok, job = api.jobs.submit_pipeline(
            "重算精选题材波段", PipelineOptions(sync_eod=False, sync_concepts=False, rebuild_waves=True,
                                          wave_incremental_days=60, refresh_trades=False),
            job_type="custom_theme", trigger_source="custom_themes",
        )
        job_id = job.job_id if ok else None
    except Exception:
        job_id = None
    return dict(code=code, job=job_id)
