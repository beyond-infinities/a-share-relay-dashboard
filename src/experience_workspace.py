"""Instance-scoped workspace routing, configuration checks and usage receipts."""
from __future__ import annotations

import os
from pathlib import Path

from src.config import DEFAULT_CONFIG_PATH, LocalConfig, load_local_config
from src.workspace_contract import WorkspaceError, require, version

__all__ = ["Workspace", "WorkspaceError", "require", "version"]


class Workspace:
    reads = {"themes", "trades", "trade-sample", "strategies", "sync-info", "sync-current", "handbook", "calendar"}
    posts = {"stock-search", "sync-stock-plan", "sync-backfill-plan", "correction-read", "correction-save", "theme-preview", "theme-save", "theme-delete", "trade-add", "trade-import", "trade-delete",
             "trade-tags", "trade-clear", "trade-filter", "trade-chart", "trade-review", "trade-position", "trade-position-evidence",
             "trade-defense", "trade-defense-save",
             "calendar-save", "calendar-fed",
             "strategy-backtest", "strategy-probe", "strategy-save", "strategy-send", "strategy-compare", "strategy-events",
             "sync-launch", "sync-history", "usage", "usage-view", "usage-clear"}
    writes = posts - {"stock-search", "sync-stock-plan", "sync-backfill-plan", "correction-read", "trade-chart", "trade-review", "trade-filter", "trade-position", "trade-position-evidence",
                      "theme-preview", "sync-history", "usage", "trade-defense", "calendar-fed", "strategy-compare", "strategy-events"}

    def __init__(self, market: Path, history: Path, config: LocalConfig, *, jobs=None):
        from src.sync_jobs import SyncJobManager

        # Local launchers may register actions on their instance only.
        self.reads, self.posts, self.writes = set(self.reads), set(self.posts), set(self.writes)
        self.market, self.history = market.resolve(), history.resolve()
        self.config = config
        # A shared queue may already be bound to its startup configuration.
        self._startup = config if jobs is not None else load_local_config()
        self.last_test = self.last_probe = None
        self.backfill_preview = None
        self.jobs = jobs if jobs is not None else SyncJobManager(
            db_path=self.market, history_db_path=self.history, log_dir=config.log_dir,
            persist=True, restore_history=False,
        )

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
        if action == "stock-search":
            from src.experience_kline import search_stocks
            result = search_stocks(self.history, args)
        elif action == "handbook":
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
        from src.experience_corrections import correction
        return correction(self, action, args)

    def themes(self, action, args):
        from src.experience_themes import themes
        return themes(self, action, args)
