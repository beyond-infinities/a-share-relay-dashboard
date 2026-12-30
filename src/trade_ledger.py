"""One transaction for executions, FIFO membership checks and personal annotations."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import pandas as pd

from src.storage import sqlite_core, sqlite_trades
from src.storage.duckdb_bars import load_hist_context_for_trades
from src.storage.duckdb_connection import get_history_connection
from src.storage.store_locks import reserve_stores
from src.trade_matching import match_round_trips


class LedgerConflict(Exception):
    def __init__(self, code="changed"):
        super().__init__(code)
        self.code = code


def _executions(conn):
    return pd.read_sql_query("SELECT * FROM trade_executions ORDER BY trade_date,trade_time,id", conn)


def snapshot(conn):
    """Caller owns the read or write transaction. Preserve the workspace wire format."""
    executions = _executions(conn)
    trips = pd.read_sql_query("SELECT * FROM trade_round_trips ORDER BY entry_date DESC,id DESC", conn)
    payload = json.dumps([executions.to_json(), trips.to_json()], ensure_ascii=False)
    return executions, trips, sha256(payload.encode()).hexdigest()


def read_ledger(db_path=sqlite_core.DEFAULT_DB_PATH):
    path = Path(db_path).resolve()
    if not path.is_file():
        return pd.DataFrame(), pd.DataFrame(), "empty"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        return snapshot(conn)


@contextmanager
def _transaction(path):
    uri = Path(path).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def _checked_members(records, trips, protected):
    """Reject even a first annotation if an older importer left stale aggregates."""
    members = {}
    if not protected:
        return members
    codes = {r["code"] for r in protected}
    columns = ("trip_key", "code", "entry_date", "status", "exit_date", "buy_qty", "sell_qty",
               "buy_amount", "sell_amount", "total_fees")

    def signature(rows):
        return sorted(tuple(r[k] for k in columns) for r in rows if r["code"] in codes)

    rebuilt = match_round_trips(records, memberships=members)
    if (signature(rebuilt) != signature(trips.to_dict("records"))
            or any(not members.get(r["trip_key"]) for r in protected)):
        raise LedgerConflict("tag_conflict")
    return members


def _enrich_trips(exec_df, summary_map, zt_map, history_db_path, memberships=None):
    dates = sorted(set(exec_df["trade_date"].dropna().astype(str)))
    codes = sorted(set(exec_df["code"].dropna().astype(str)))
    hist_mkt_map, hist_bar_map, hist_ind_map = load_hist_context_for_trades(
        codes, dates, db_path=history_db_path
    )

    # First pass to identify closed (code, exit_date, avg_sell_price) tuples for 3-day post-exit check
    prelim = match_round_trips(
        exec_df,
        summary_map=summary_map,
        zt_map=zt_map,
        hist_market_map=hist_mkt_map,
        hist_bar_map=hist_bar_map,
        hist_ind_map=hist_ind_map,
    )
    post_exit_max_map: dict[tuple[str, str, float], float] = {}
    closed = [(t["code"], t["exit_date"], float(t["avg_sell_price"])) for t in prelim
              if t["status"] == "CLOSED" and t["exit_date"] and t["avg_sell_price"]]
    if closed and Path(history_db_path).is_file():
        exits = pd.DataFrame(sorted({(c, d) for c, d, _ in closed}), columns=["code", "exit_date"])
        with get_history_connection(history_db_path, read_only=True) as conn:
            conn.register("trade_exits", exits)
            rows = conn.execute("""
                SELECT e.code, e.exit_date, MAX(b.high)
                FROM trade_exits e CROSS JOIN LATERAL (
                    SELECT high FROM daily_bars
                    WHERE code=e.code AND trade_date>e.exit_date ORDER BY trade_date LIMIT 3
                ) b GROUP BY e.code, e.exit_date
            """).fetchall()
        highs = {(c, d): float(h) for c, d, h in rows if pd.notna(h)}
        for code, day, price in closed:
            if (code, day) in highs:
                post_exit_max_map[code, day, price] = round((highs[code, day] - price) / price * 100, 2)

    trips = match_round_trips(
        exec_df,
        summary_map=summary_map,
        zt_map=zt_map,
        hist_market_map=hist_mkt_map,
        hist_bar_map=hist_bar_map,
        hist_ind_map=hist_ind_map,
        post_exit_max_map=post_exit_max_map, memberships=memberships,
    )
    return trips


def _rebuild(conn, before, trips, history):
    tagged = [r for r in trips.to_dict("records") if r["strategy_tag"] or r["mistake_tag"] or r["review_note"]]
    old = _checked_members(before, trips, tagged)
    after = _executions(conn)
    context = sqlite_trades._market_context(conn, after.trade_date.tolist())
    new = {}
    result = _enrich_trips(after, *context, history, memberships=new) if not after.empty else []
    for row in tagged:
        key = row["trip_key"]
        ids = old[key]
        # An open position can grow or close, but never acquire a different prefix.
        actual = new.get(key, [])
        if actual[:len(ids)] != ids or (row["status"] == "CLOSED" and actual != ids):
            raise LedgerConflict("tag_conflict")
    sqlite_trades._replace_trips(conn, result)
    return len(result)


def refresh_ledger(db_path, history_db_path):
    """Background jobs can already hold the store reservation. Serialize in SQLite."""
    # An explicit maintenance run also supports a fresh installation or legacy schema.
    sqlite_core.init_db(db_path)
    with _transaction(db_path) as conn:
        records, trips, _ = snapshot(conn)
        return _rebuild(conn, records, trips, history_db_path)


def write_ledger(action, revision, *, db_path, history_db_path, records=(), row_id=None,
                 tags=None, confirm=None):
    """Run a confirmed command against exactly the displayed ledger."""
    adding = action in ("trade-add", "trade-import")
    if not (adding or (action == "trade-tags" and tags is not None and len(tags) == 3)
            or (action == "trade-delete" and row_id is not None and confirm == str(row_id))
            or (action == "trade-clear" and confirm == "清空全部交割单")):
        raise ValueError("invalid ledger command")
    with reserve_stores(db_path, history_db_path):
        if not Path(db_path).is_file():
            if not (adding and revision == "empty"):
                raise LedgerConflict()
            sqlite_core.init_db(db_path)
        with _transaction(db_path) as conn:
            before, trips, current = snapshot(conn)
            if revision != current and not (revision == "empty" and before.empty and trips.empty):
                raise LedgerConflict()
            if action == "trade-tags":
                target = trips[trips.id == row_id].to_dict("records")
                if len(target) != 1:
                    raise LedgerConflict()
                _checked_members(before, trips, target)
                cur = conn.execute("UPDATE trade_round_trips SET strategy_tag=?,mistake_tag=?,review_note=? WHERE id=?",
                                   (*tags, row_id))
                if cur.rowcount != 1:
                    raise LedgerConflict()
                return dict(saved=True)
            if action == "trade-clear":
                conn.execute("DELETE FROM trade_executions")
                conn.execute("DELETE FROM trade_round_trips")
                return dict(cleared=True)
            if adding:
                inserted, duplicates = sqlite_trades._insert_records(conn, records)
            else:
                cur = conn.execute("DELETE FROM trade_executions WHERE id=?", (row_id,))
                if cur.rowcount != 1:
                    raise LedgerConflict()
                inserted = duplicates = 0
            count = _rebuild(conn, before, trips, history_db_path)
            return dict(inserted=inserted, duplicates=duplicates, trips=count)
