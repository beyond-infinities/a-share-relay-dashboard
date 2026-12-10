"""Unified Baostock session lifecycle manager with socket timeout protection & DataFrame converter."""

from __future__ import annotations

from contextlib import contextmanager
import socket
from typing import Any, Iterator

import pandas as pd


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
def baostock_session(
    *,
    timeout: float = 20.0,
    raise_on_login_error: bool = True,
) -> Iterator[Any]:
    """Context manager protecting Baostock TCP calls with a default socket timeout and guaranteed logout.

    Imports `baostock` lazily inside the context so test suites using
    `patch.dict("sys.modules", {"baostock": fake_bs})` remain 100% compatible.
    """
    import baostock as bs

    old_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(float(timeout))
    logged_in = False
    try:
        lg = bs.login()
        if getattr(lg, "error_code", "0") != "0":
            if raise_on_login_error:
                raise RuntimeError(f"Baostock 登录失败: {lg.error_code} {lg.error_msg}")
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
        socket.setdefaulttimeout(old_timeout)
