"""Narrow, read-only local lookup for a review parent. No external model calls."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
import re
import sqlite3
import sys

import pandas as pd

from src.config import DEFAULT_CONFIG_FILENAME, load_local_config
from src.experience_handbook import read_handbook
from src.experience_workspace import WorkspaceError, version
from src.review_files import _safe_entry
from src.review_report import _valid_date
from src.trade_defense import _archive, _instance, _read
from src.trade_execution_evidence import matched_execution_rows


def _suggestions(entries, day, latest, tag):
    """Current study entries and later edits are context, never historical verdicts."""
    citations = latest.get("citations", {})
    terms = " ".join([tag] + [r["text"] for r in latest.get("answers", [])[:3]]).lower()
    tokens = set(re.findall(r"(?=([\u4e00-\u9fff]{2}|[a-z]+\d+))", terms))
    suggestions, selected = [], []
    stale = set(citations)
    for entry in entries:
        label = entry["id"]
        date = entry["revision"].replace("-", "")
        context = dict(item=entry, timing="较早修订，仍需核实适用范围" if date and date < day else "仅作今天对照")
        if label in citations:
            if version(entry) == citations[label]:
                stale.remove(label)
                selected.append(context)
            continue
        haystack = " ".join(entry[k] for k in ("id", "title", "scope", "reason")).lower()
        hits = sorted(word for word in tokens if word in haystack)
        if hits:
            suggestions.append((len(hits), dict(**context, words=hits[:4])))
    suggestions.sort(key=lambda pair: -pair[0])
    return dict(cited=selected, pending=sorted(stale), candidates=[r for _, r in suggestions[:4]])


def _context(cfg, instance, entry, tag, items, day):
    try:
        path, key = _archive(cfg, instance, entry)
        history = _read(path, key)
    except (OSError, TypeError, ValueError, RecursionError, AttributeError, WorkspaceError):
        return dict(state="pending")
    latest = history[-1] if history else {}
    return dict(state="answered" if latest else "unanswered", versions=len(history),
                recorded=latest.get("at"), answers=latest.get("answers", []),
                **_suggestions(items, day, latest, tag))


def _configuration_ready(cfg):
    """Use zero-config defaults only when no file was selected or present."""
    if cfg.config_loaded:
        return True
    if os.environ.get("ASHARE_CONFIG_PATH", "").strip() or cfg.config_file is not None:
        return False
    try:
        (cfg.repo_root / DEFAULT_CONFIG_FILENAME).lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def lookup(cfg, day, code):
    """Never send account, raw notes, broker IDs, file paths or unrelated interviews."""
    if not _valid_date(day) or not isinstance(code, str) or not re.fullmatch("[0-9]{6}", code):
        raise ValueError
    path = cfg.market_db_path
    pending = dict(status="pending", rows=[])
    try:
        if (not _configuration_ready(cfg) or not path.is_absolute()
                or path.as_posix().startswith("//") or not path.is_file()):
            return pending
        _safe_entry(path)
        instance = _instance(path.resolve())
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            fills = pd.read_sql_query("""
                SELECT id,exec_hash,trade_date,trade_time,code,side,price,quantity,amount,
                       commission,stamp_duty,transfer_fee,imported_at
                FROM trade_executions WHERE code=? ORDER BY trade_date,trade_time,id
            """, db, params=(code,))
            trips = pd.read_sql_query("""
                SELECT id,code,trip_key,entry_date,exit_date,status,buy_qty,sell_qty,buy_amount,
                       sell_amount,total_fees,strategy_tag FROM trade_round_trips WHERE code=?
            """, db, params=(code,))
        wanted = fills.loc[fills.trade_date == day]
        if wanted.empty:
            return dict(status="no_records", rows=[])
        handbook = read_handbook(cfg.repo_root)
        contexts = {}
        by_id = {int(row.id):row for row in wanted.itertuples()}
        for trip in trips.itertuples():
            if trip.entry_date > day or (trip.exit_date and trip.exit_date < day):
                continue
            member_ids = []
            evidence = matched_execution_rows(fills, trips, trip.id, member_ids)
            if evidence["state"] != "matched":
                continue
            for ordinal, (member, row) in enumerate(zip(member_ids, evidence["rows"]), 1):
                if member in by_id:
                    if member in contexts:
                        return pending
                    info = _context(cfg, instance, by_id[member], trip.strategy_tag or "", handbook["entries"], day)
                    contexts[member] = dict(time=row["time"], side=row["side"], ordinal=ordinal, **info)
        if _instance(path.resolve()) != instance:
            return pending
        rows = [contexts.get(key, {"state": "pending"}) for key in by_id]
        status = "partial" if any(r["state"] == "pending" for r in rows) else "ready"
        return dict(status=status, rows=rows, handbook=handbook["status"])
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error, pd.errors.DatabaseError, WorkspaceError):
        return pending


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--date", required=True)
    args.add_argument("--code", required=True)
    params = args.parse_args()
    try:
        cfg = load_local_config()
    except (OSError, ValueError, RuntimeError, TypeError):
        data = dict(status="pending", rows=[])
    else:
        try:
            data = lookup(cfg, params.date, params.code)
        except ValueError:
            data = dict(status="invalid", rows=[])
    sys.stdout.buffer.write((json.dumps(data, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
    return 0 if data["status"] in ("ready", "no_records") else 1


if __name__ == "__main__":
    raise SystemExit(main())
