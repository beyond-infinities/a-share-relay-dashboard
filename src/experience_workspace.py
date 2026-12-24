"""Private local tools, separate from the date-filtered public market snapshot."""

from __future__ import annotations

from contextlib import closing, nullcontext
import hashlib
import sqlite3
import json
import os
from pathlib import Path
import re

from src.config import DEFAULT_CONFIG_PATH, LocalConfig, load_local_config
from src.pipeline import PipelineOptions
from src.review_report import _valid_date
from src.storage.sqlite_market import _append_correction
from src.storage import duckdb_concepts as concepts
from src.storage.duckdb_core import get_history_connection
from src.sync_jobs import SyncJobManager, _lock_stores


class WorkspaceError(Exception):
    def __init__(self, code: str, status: int = 400):
        self.code, self.status = code, status


def require(ok, code="invalid", status=400):
    if not ok:
        raise WorkspaceError(code, status)


def version(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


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


class Workspace:
    reads = {"themes", "trades", "trade-sample", "strategies", "sync-info", "sync-current", "handbook", "calendar"}
    posts = {"correction-read", "correction-save", "theme-preview", "theme-save", "theme-delete", "trade-add", "trade-import", "trade-delete",
             "trade-tags", "trade-clear", "trade-filter", "trade-chart", "trade-review", "trade-position", "trade-position-evidence",
             "trade-defense", "trade-defense-save",
             "calendar-save", "calendar-fed",
             "strategy-backtest", "strategy-probe", "strategy-save", "strategy-send",
             "sync-launch", "sync-history", "usage", "usage-view", "usage-clear"}
    writes = posts - {"correction-read", "trade-chart", "trade-review", "trade-filter", "trade-position", "trade-position-evidence",
                      "theme-preview", "sync-history", "usage", "trade-defense", "calendar-fed"}

    def __init__(self, market: Path, history: Path, config: LocalConfig):
        # Local launchers may register actions on their instance only.
        self.reads, self.posts, self.writes = set(self.reads), set(self.posts), set(self.writes)
        self.market, self.history = market.resolve(), history.resolve()
        self.config = config
        self._startup = load_local_config()
        self.last_test = self.last_probe = None
        self.jobs = SyncJobManager(db_path=self.market, history_db_path=self.history,
                                   log_dir=config.log_dir, persist=True, restore_history=False)

    def check_write(self):
        cfg = self.config
        current = load_local_config()
        require(current == self._startup, "unpaired", 403)
        if not current.config_loaded or not cfg.config_loaded:
            require(not os.environ.get("ASHARE_CONFIG_PATH", "").strip(), "unpaired", 403)
            try:
                DEFAULT_CONFIG_PATH.lstat()
            except FileNotFoundError:
                pass
            else:
                raise WorkspaceError("unpaired", 403)
        require(self.market == cfg.market_db_path.resolve() and self.history == cfg.history_db_path.resolve(),
                "unpaired", 403)
        for blocked in cfg.forbidden_legacy_paths:
            for path in (self.market, self.history, cfg.data_dir, cfg.log_dir):
                require(not path.resolve().is_relative_to((cfg.repo_root / blocked).resolve()), "unpaired", 403)

    def request(self, action, args):
        require(isinstance(args, dict))
        require(action in self.reads | self.posts)
        if action in ("calendar", "calendar-save", "calendar-fed"):
            from src.event_calendar import calendar
            return dict(schema_version=1, kind=action, data=calendar(self, action, args))
        if action == "handbook":
            from src.experience_handbook import read_handbook
            require(not args)
            require(self.market == self.config.market_db_path.resolve()
                    and self.history == self.config.history_db_path.resolve(), "unpaired", 403)
            result = read_handbook(self.config.repo_root)
        elif action.startswith("correction-"):
            result = self.correction(action, args)
        elif action.startswith(("sync-", "usage")):
            from src.experience_sync import sync
            result = sync(self, action, args)
        elif action.startswith("strateg"):
            from src.experience_strategy import strategy
            result = strategy(self, action, args)
        elif action in ("trade-defense", "trade-defense-save"):
            from src.trade_defense import defense
            return dict(schema_version=1, kind=action, data=defense(self, args, save=action.endswith("-save")))
        elif action == "trade-position-evidence":
            from src.position_evidence import read_evidence
            result = read_evidence(args)
        elif action == "trade-position":
            from src.position_review import read_position
            result = read_position(self, args)
        elif action.startswith("trade"):
            from src.experience_trades import trades
            result = trades(self, action, args)
        else:
            result = self.themes(action, args)
        if action in self.writes and not action.startswith("usage"):
            from src.experience_sync import _record
            page = {"correction": "ladder", "strategy": "strategy", "trade": "trades", "theme": "library", "sync": "sync"}
            _record(self, page[action.split("-")[0]], action)
        return dict(schema_version=1, kind=action, data=result)

    def correction(self, action, args):
        save = action == "correction-save"
        fields = {"date", "code"} | ({"topic", "correction", "revision"} if save else set())
        require(set(args) == fields and all(type(v) is str and "\0" not in v for v in args.values()))
        date, code = args["date"], args["code"]
        require(_valid_date(date) and re.fullmatch("[0-9]{6}", code) and code != "000000")
        require(self.market.is_file(), "no_sample", 409)
        if save:
            self.check_write()
        mode = "rw" if save else "ro"
        with _lock_stores(self.market) if save else nullcontext(), closing(
                sqlite3.connect(self.market.as_uri() + "?mode=" + mode, uri=True)) as conn, conn:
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

    def themes(self, action, args):
        fields = {"themes": set(), "theme-preview": {"name", "text"},
                  "theme-save": {"name", "text", "revision"}, "theme-delete": {"code", "revision"}}
        require(set(args) == fields[action] and all(isinstance(v, str) and "\0" not in v for v in args.values()))
        if action in ("themes", "theme-preview"):
            if action == "themes" and not self.history.is_file():
                return dict(rows=[], stocks=False)
            require(self.history.is_file(), "no_stocks", 409)
            with get_history_connection(self.history, read_only=True) as conn:
                rows = _library(conn)
                if action == "themes":
                    return dict(rows=list(rows.values()), stocks=bool(conn.execute("SELECT 1 FROM stock_meta LIMIT 1").fetchone()))
                return _preview(conn, rows, args)
        self.check_write()
        require(self.history.is_file(), "no_stocks", 409)
        with _lock_stores(self.history), get_history_connection(self.history) as conn:
            conn.execute("BEGIN")
            rows = _library(conn)
            if action == "theme-delete":
                code = args["code"]
                require(code in rows and rows[code]["revision"] == args["revision"], "changed", 409)
                conn.execute("DELETE FROM stock_concepts WHERE concept_code=?", [code])
                conn.execute("DELETE FROM concept_meta WHERE concept_code=?", [code])
            else:
                preview = _preview(conn, rows, args)
                require(preview["matched"] and args["revision"] == preview["revision"], "changed", 409)
                code = preview["code"]
                concepts._replace_members(conn, code, preview["name"], [m["code"] for m in preview["matched"]], 0)
            conn.execute("COMMIT")

        # Membership is already committed even when another task wins this slot.
        try:
            ok, job = self.jobs.submit_pipeline(
                "重算精选题材波段", PipelineOptions(sync_eod=False, sync_concepts=False, rebuild_waves=True,
                                              wave_incremental_days=60, refresh_trades=False),
                job_type="custom_theme", trigger_source="custom_themes",
            )
            job_id = job.job_id if ok else None
        except Exception:
            job_id = None
        return dict(code=code, job=job_id)
