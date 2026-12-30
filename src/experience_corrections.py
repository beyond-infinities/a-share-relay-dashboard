"""Versioned attribution correction on a single SQLite snapshot."""
from contextlib import closing, nullcontext
import re
import sqlite3

from src.review_report import _valid_date
from src.storage.sqlite_market import _append_correction
from src.storage.store_locks import reserve_stores
from src.workspace_contract import WorkspaceError, require, version


def correction(api, action, args):
    save = action == "correction-save"
    fields = {"date", "code"} | ({"topic", "correction", "revision"} if save else set())
    require(set(args) == fields and all(type(v) is str and "\0" not in v for v in args.values()))
    date, code = args["date"], args["code"]
    require(_valid_date(date) and re.fullmatch("[0-9]{6}", code) and code != "000000")
    require(api.market.is_file(), "no_sample", 409)
    if save:
        api.check_write()
    mode = "rw" if save else "ro"
    with reserve_stores(api.market) if save else nullcontext(), closing(
            sqlite3.connect(api.market.as_uri() + "?mode=" + mode, uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE" if save else "BEGIN")
        stock = conn.execute("SELECT name FROM zt_pool WHERE trade_date=? AND code=?", (date, code)).fetchone()
        require(stock, "no_sample", 409)
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM zt_daily_attributions WHERE trade_date=? AND code=? ORDER BY topic", (date, code))]
        revision = version(date, code, stock["name"], rows)
        if not save:
            return dict(name=stock["name"], revision=revision,
                        topics=[dict(topic=r["topic"], current=r["user_correction"] or "")
                                for r in rows if r["topic"]])
        topic, value = args["topic"].strip(), args["correction"].strip()
        require(0 < len(topic) <= 200 and len(value) <= 500)
        require(args["revision"] == revision, "changed", 409)
        previous = next((r for r in rows if r["topic"] == topic), None)
        require(value != (previous["user_correction"] or "" if previous else ""))
        try:
            record = _append_correction(conn, date, code, topic, value)
        except (ValueError, TypeError, RecursionError) as exc:
            raise WorkspaceError("changed", 409) from exc
        return dict(date=record["trade_date"], code=record["code"], topic=topic, correction=record["user_correction"])
