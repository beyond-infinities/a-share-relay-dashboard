"""Thread-safe HTTP session factory that bypasses system proxy without mutating os.environ."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import requests

DEFAULT_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}


def create_http_session(
    bypass_proxy: bool = True,
    *,
    headers: dict[str, str] | None = None,
) -> requests.Session:
    """Create a requests.Session with thread-safe proxy bypass (`trust_env = not bypass_proxy`)."""
    sess = requests.Session()
    sess.trust_env = not bypass_proxy
    if headers:
        sess.headers.update(headers)
    return sess


@contextmanager
def http_session(
    bypass_proxy: bool = True,
    *,
    headers: dict[str, str] | None = None,
) -> Iterator[requests.Session]:
    """Context manager yielding a thread-safe requests.Session and closing it cleanly on exit."""
    sess = create_http_session(bypass_proxy=bypass_proxy, headers=headers)
    try:
        yield sess
    finally:
        sess.close()
