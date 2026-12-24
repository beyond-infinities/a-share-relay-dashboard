"""Unified Baostock session lifecycle manager with socket timeout protection & DataFrame converter."""

from __future__ import annotations

from contextlib import contextmanager
from threading import RLock
from functools import wraps
from typing import Any, Iterator

import pandas as pd

from src.sync_meter import monitor_baostock


class SourceUnavailable(RuntimeError):
    """A transient server or session error. A fresh cursor is required."""


class LoginFailed(SourceUnavailable):
    """The replacement connection could not be established."""


def _check_status(rs: Any) -> None:
    status = str(rs.error_code)
    if status == "0":
        return
    if (status.isdigit() and len(status) == 8 and status.startswith("100020")) or status == "10001001":
        raise SourceUnavailable(f"BaoStock 连接中断 ({status})")
    raise ValueError("BaoStock 请求失败，返回码 " + (status if status.isdigit() else "未知"))


def checked_table(rs: Any, reader=None) -> pd.DataFrame:
    """Never accept rows accumulated before a failed or unconfirmed last page."""
    _check_status(rs)
    frame = (reader or fetch_bs_table)(rs)
    _check_status(rs)
    # On a lost continuation the SDK can return False without changing the
    # error code or replacing the previous full page. A successful exact
    # multiple ends on an explicit empty page. Single-response K bars can
    # exceed the page size and do not use continuations.
    data = getattr(rs, "data", None)
    size = str(getattr(rs, "per_page_count", ""))
    if isinstance(data, list) and size.isdigit() and int(size) > 0:
        if len(data) == int(size):
            raise SourceUnavailable("BaoStock 分页未确认结束")
        page = str(getattr(rs, "cur_page_num", ""))
        if page.isdigit() and int(page) > 1 and len(frame) != (int(page) - 1) * int(size) + len(data):
            raise SourceUnavailable("BaoStock 分页行数不符")
    return frame


def read_with_retry(bs: Any, query, *, reader=None) -> pd.DataFrame:
    """Restart one failed read from page one. Never replay writes."""
    for attempt in range(2):
        try:
            return checked_table(query(), reader)
        except (OSError, SourceUnavailable) as exc:
            if attempt:
                raise SourceUnavailable(str(exc) if isinstance(exc, SourceUnavailable)
                                        else "BaoStock 网络请求失败") from exc
            try:
                login = reconnect_baostock(bs)
                if str(getattr(login, "error_code", "")) != "0":
                    raise LoginFailed("BaoStock 重登失败")
            except Exception as login_error:
                raise LoginFailed("BaoStock 重登失败") from login_error


# The SDK stores both the socket and the current login at module scope.
_session_lock = RLock()


def _serialized_session(fn):
    @wraps(fn)
    def inner(*args, **kwargs):
        with _session_lock, monitor_baostock(kwargs.get("timeout", 20.0)):
            yield from fn(*args, **kwargs)
    return inner


def fetch_bs_table(rs: Any) -> pd.DataFrame:
    """Drain a Baostock ResultData cursor into a pandas DataFrame."""
    rows: list[list[str]] = []
    while rs.error_code == "0" and rs.next():
        rows.append(rs.get_row_data())
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=rs.fields)


def reconnect_baostock(bs: Any) -> Any:
    """Safely logout and re-login an active Baostock module handle after a transient socket error."""
    try:
        bs.logout()
    except Exception:
        pass
    return bs.login()


@contextmanager
@_serialized_session
def baostock_session(
    *,
    timeout: float = 20.0,
    raise_on_login_error: bool = True,
) -> Iterator[Any]:
    """Protect BaoStock sockets without changing the process-wide default timeout.

    Imports `baostock` lazily inside the context so test suites using
    `patch.dict("sys.modules", {"baostock": fake_bs})` remain 100% compatible.
    """
    import baostock as bs

    logged_in = False
    try:
        lg = bs.login()
        if getattr(lg, "error_code", "0") != "0":
            if raise_on_login_error:
                raise LoginFailed("BaoStock 登录失败")
            yield None
            return
        logged_in = True
        yield bs
    finally:
        if logged_in:
            try:
                bs.logout()
            except Exception:
                pass
