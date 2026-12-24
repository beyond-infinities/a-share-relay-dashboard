"""Thread-safe HTTP session factory that bypasses system proxy without mutating os.environ."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import requests

from src.sync_meter import active_http_meter

DEFAULT_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}


def request_failure(exc: Exception | None) -> str:
    """Persist a bounded diagnosis. Transport exceptions can include a full redirect URL."""
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return "请求超时"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status = exc.response.status_code
        if type(status) is int and 100 <= status <= 599:
            return f"HTTP {status}"
    if isinstance(exc, (requests.ConnectionError, ConnectionError)):
        return "行情连接失败"
    return "请求或解析失败"


class _DownloadAdapter(requests.adapters.HTTPAdapter):
    """Observe one non-streaming response per attempt, including redirects."""

    def send(self, request, **kwargs):
        meter = active_http_meter()
        if meter is None:
            return super().send(request, **kwargs)
        response = None
        chunks = received = decoded = 0
        partial = failed = True
        try:
            response = super().send(request, **kwargs)
            failed = response.status_code >= 400
            if kwargs.get("stream"):
                # Do not consume a caller-owned stream or infer its size from headers.
                return response
            raw = response.raw
            # urllib3's chunked iterator can bypass tell(). Observe only this
            # response's chunks before decompression, never mutate the class.
            original = getattr(raw, "_handle_chunk", None) if getattr(raw, "chunked", False) else None

            def read_chunk(*args, **kw):
                nonlocal chunks
                block = original(*args, **kw)
                chunks += len(block)
                return block

            wrapped = False
            if callable(original):
                try:
                    raw._handle_chunk = read_chunk
                    wrapped = True
                except (AttributeError, TypeError):
                    pass
            try:
                body = response.content
            finally:
                if wrapped:
                    raw._handle_chunk = original
                try:
                    position = raw.tell()
                except (AttributeError, OSError, TypeError, ValueError):
                    position = None
                received = chunks or (position if type(position) is int and position > 0 else 0)
            partial = False
            if not received:
                if response.headers.get("Content-Encoding", "identity").lower() in ("", "identity"):
                    received = len(body)
                else:
                    decoded, partial = len(body), True
            return response
        except Exception:
            failed = partial = True
            if response is not None:
                response.close()
            raise
        finally:
            meter.record(received, decoded, failed, partial)


def create_http_session(
    bypass_proxy: bool = True,
    *,
    headers: dict[str, str] | None = None,
) -> requests.Session:
    """Create a requests.Session with thread-safe proxy bypass (`trust_env = not bypass_proxy`)."""
    sess = requests.Session()
    sess.trust_env = not bypass_proxy
    if active_http_meter() is not None:
        for prefix in ("https://", "http://"):
            sess.mount(prefix, _DownloadAdapter())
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
