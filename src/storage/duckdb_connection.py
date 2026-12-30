"""Shared DuckDB handles, request reuse and process reservations. No schema initialization."""

from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
import threading
import time
from typing import Iterator

import duckdb

from src.config import get_default_history_db_path
from src.storage.store_locks import reserved_elsewhere, reserved_here

DEFAULT_HISTORY_DB_PATH = get_default_history_db_path()

_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: dict[str, threading.RLock] = {}
_WRITE_WAIT_SECONDS = 5.0
BUSY_MESSAGE = "历史库正被其他进程占用，请在占用结束后续跑。"


class HistoryBusyError(duckdb.IOException):
    """A reservation or conflicting DuckDB file handle prevented opening the database."""


def is_history_busy(message: str) -> bool:
    """Recognize current and legacy Windows / POSIX lock diagnostics only."""
    detail = message.lower()
    return (
        BUSY_MESSAGE in message
        or "conflicting lock is held" in detail
        or "could not set lock on file" in detail and "resource temporarily unavailable" in detail
        or "cannot open file" in detail and any(marker in detail for marker in (
            "file is already open in", "being used by another process", "另一个程序正在使用此文件",
        ))
    )


def _connect(path: Path, read_only: bool) -> duckdb.DuckDBPyConnection:
    # New readers yield to a sync in another process. A reader already inside a query
    # (or an external DuckDB client) may still need time to close its handle.
    # A worker may need a read-only connection to seed the next write batch.
    wait = not read_only or reserved_here(path)
    deadline = time.monotonic() + (_WRITE_WAIT_SECONDS if wait else 0)
    delay = 0.05
    while True:
        if reserved_elsewhere(path):
            raise HistoryBusyError(BUSY_MESSAGE)
        try:
            conn = duckdb.connect(str(path), read_only=read_only)
        except duckdb.IOException as exc:
            if not is_history_busy(str(exc)):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HistoryBusyError(BUSY_MESSAGE) from exc
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.5)
            continue
        # A reservation could have started while DuckDB was opening the file.
        try:
            if reserved_elsewhere(path):
                raise HistoryBusyError(BUSY_MESSAGE)
            return conn
        except BaseException:
            conn.close()
            raise


def _get_db_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        lock = _DB_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_LOCKS[key] = lock
        return lock


_READ_REQUEST = threading.local()


@contextmanager
def history_read_request(db_path: Path | str):
    """Reuse one file handle in this synchronous request. Each reader owns its transaction."""
    path = Path(db_path).resolve()
    previous = getattr(_READ_REQUEST, "active", None)
    with ExitStack() as resources:
        root = None

        def cursor():
            nonlocal root
            if root is None:
                root = resources.enter_context(_open_history(path, True))
            elif reserved_elsewhere(path):
                raise HistoryBusyError(BUSY_MESSAGE)
            return root.cursor()

        _READ_REQUEST.active = (path, cursor)
        try:
            yield
        finally:
            _READ_REQUEST.active = previous


@contextmanager
def get_history_connection(
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    read_only: bool = False,
) -> Iterator[duckdb.DuckDBPyConnection]:
    """Yield a thread-safe DuckDB connection serialized per DB file to prevent mixed read/write lock conflicts."""
    path = Path(db_path)
    scope = getattr(_READ_REQUEST, "active", None)
    if read_only and scope is not None and path.resolve() == scope[0]:
        with closing(scope[1]()) as conn:
            yield conn
        return
    with _open_history(path, read_only) as conn:
        yield conn


@contextmanager
def _open_history(path: Path, read_only: bool):
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
    lock = _get_db_lock(path)
    with lock:
        conn = _connect(path, read_only)
        try:
            yield conn
        finally:
            conn.close()
