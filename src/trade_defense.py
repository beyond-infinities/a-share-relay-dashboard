"""Private per-fill interviews, separate from both the ledger and the handbook."""
from __future__ import annotations

from contextlib import closing, nullcontext
from datetime import datetime, timezone
import re
import sqlite3

from src.experience_handbook import read_handbook
from src.experience_trades import _snapshot
from src.experience_workspace import WorkspaceError, require, version
from src.review_files import read_json, review_path, write_json
from src.sync_jobs import _lock_stores
from src.trade_execution_evidence import build_execution_evidence, matched_execution_rows
from src.trade_result_evidence import build_result_evidence

SOURCES = ("未答", "同期记录", "事后回忆", "记不清")
DIGEST = re.compile(r"[0-9a-f]{64}")


def _answers(rows):
    require(type(rows) is list and len(rows) == 5)
    for row in rows:
        require(type(row) is dict and set(row) == {"source", "text"})
        text, source = row["text"], row["source"]
        require(source in SOURCES and type(text) is str and len(text) <= 1200 and "\0" not in text)
        text.encode()
        require(bool(text.strip()) if source in SOURCES[1:3] else text == "")


def _read(path, key):
    book = read_json(path)
    if book is None:
        return []
    require(set(book) == {"key", "edits"} and book["key"] == key and type(book["edits"]) is list and book["edits"])
    for edit in book["edits"]:
        require(type(edit) is dict and set(edit) == {"at", "answers", "citations"})
        require(edit["at"].endswith("+00:00") and datetime.fromisoformat(edit["at"]).isoformat() == edit["at"])
        _answers(edit["answers"])
        require(any(row["source"] != "未答" for row in edit["answers"]))
        refs = edit["citations"]
        require(isinstance(refs, dict) and len(refs) <= 5)
        for label, digest in refs.items():
            require(re.fullmatch(r"[A-Z][A-Za-z0-9-]{1,23}", label) and DIGEST.fullmatch(digest))
    return book["edits"]


def _examples(trip, trades, trips):
    """Earlier closed rounds with the same current, user-assigned strategy tag."""
    tag = trip["strategy_tag"]
    if not tag or tag == "未标注":
        return []
    older = trips.loc[(trips.strategy_tag == tag) & (trips.status == "CLOSED")
                      & (trips.exit_date < trip["entry_date"])].sort_values("exit_date", ascending=False)
    samples = {}
    for row in older.head(20).to_dict("records"):
        evidence = build_execution_evidence(trades, trips, row["id"])
        result = build_result_evidence(row, evidence)
        if result["state"] != "closed":
            continue
        pnl = result["netPnl"]
        samples.setdefault("win" if pnl > 0 else "loss" if pnl < 0 else "flat",
                           dict(code=row["code"], day=row["exit_date"], pnl=pnl))
        if len(samples) == 3:
            break
    return list(samples.values())


def _instance(path):
    info = path.stat()
    require(info.st_ino, "unpaired", 403)
    return version(str(path), info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", None))


def _archive(cfg, instance, record):
    """The dashboard and read-only review parent must use the same storage identity."""
    require(isinstance(record.exec_hash, str) and record.exec_hash.strip(), "no_sample", 409)
    key = version(instance, int(record.id), record.exec_hash, record.imported_at)
    return review_path(cfg, "defense-" + key + ".json"), key


def _review(api, args, save):
    instance = _instance(api.market)
    with closing(sqlite3.connect(api.market.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        trades, trips, revision = _snapshot(conn)
    require(args["revision"] == revision, "changed", 409)
    members = []
    matched = matched_execution_rows(trades, trips, args["id"], members)
    require(matched["state"] == "matched", "no_sample", 409)
    trip = trips.loc[trips.id == args["id"]].to_dict("records")[0]
    index = args["index"]
    require(index < len(members))
    member = trades.loc[trades.id == members[index]]
    require(len(member) == 1, "no_sample", 409)
    path, key = _archive(api.config, instance, member.iloc[0])
    handbook = read_handbook(api.config.repo_root)
    refs = {row["id"]: version(row) for row in handbook["entries"]}
    try:
        edits = _read(path, key)
    except (ValueError, TypeError, AttributeError, RecursionError, WorkspaceError):
        raise WorkspaceError("defense_invalid", 409) from None

    def stamp():
        return version(key, edits, refs)

    if save:
        require(args["stamp"] == stamp(), "changed", 409)
        _answers(args["answers"])
        ids = args["citations"]
        require(type(ids) is list and len(ids) <= 5 and all(type(k) is str and k in refs for k in ids)
                and len(ids) == len(set(ids)))
        require(any(row["source"] != "未答" for row in args["answers"]))
        content = dict(answers=args["answers"], citations={k: refs[k] for k in ids})
        if not edits or any(edits[-1][k] != value for k, value in content.items()):
            require(_instance(api.market) == instance, "changed", 409)
            edits.append(dict(at=datetime.now(timezone.utc).isoformat(), **content))
            path.parent.mkdir(exist_ok=True)
            write_json(review_path(api.config, path.name), dict(key=key, edits=edits))
    history = [dict(at=e["at"], answers=e["answers"],
                    citations=[dict(id=k, current=refs.get(k) == v) for k, v in e["citations"].items()])
               for e in edits]
    return dict(id=args["id"], revision=revision, index=index, stamp=stamp(), rows=matched["rows"],
                history=history, handbook=handbook, tag=trip["strategy_tag"] or "",
                examples=_examples(trip, trades, trips))


def defense(api, args, *, save):
    require(set(args) == {"id", "revision", "index"} | ({"stamp", "answers", "citations"} if save else set()))
    require(type(args["id"]) is int and args["id"] > 0 and type(args["index"]) is int and args["index"] >= 0)
    api.check_write()  # check paired stores and allowed roots even on a read
    require(api.market.is_file(), "no_sample", 409)
    try:
        # All interviews share the ledger lock with imports, tag updates and deletes.
        with _lock_stores(api.market) if save else nullcontext():
            return _review(api, args, save)
    except (OSError, ValueError, sqlite3.Error):
        raise WorkspaceError("defense_unverified", 409) from None
