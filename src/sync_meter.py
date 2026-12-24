"""Local estimates and observed transfer counters. Never retain request contents."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import math
import socket
import sys
from types import SimpleNamespace


@dataclass
class HistoryTraffic:
    received: int = 0
    sent: int = 0
    requests: int = 0
    connections: int = 0
    timeouts: int = 0
    measured: bool = False
    incomplete: bool = False

    def metrics(self) -> dict:
        if not self.measured:
            return {}
        return dict(received_bytes=self.received, sent_bytes=self.sent, request_count=self.requests,
                    connections=self.connections, timeouts=self.timeouts, partial_measurement=self.incomplete)


_current: ContextVar[HistoryTraffic | None] = ContextVar("daily_transfer", default=None)


@contextmanager
def measure_history():
    stats = HistoryTraffic()
    token = _current.set(stats)
    try:
        yield stats
    finally:
        _current.reset(token)


class _DailySocket(socket.socket):
    def _abort(self, exc: OSError):
        # The SDK otherwise tries to send logout on a socket with a pending
        # or truncated reply, potentially waiting a second timeout.
        self.close()
        if isinstance(exc, TimeoutError) and (stats := _current.get()):
            stats.timeouts += 1

    def connect(self, address):
        if stats := _current.get():
            stats.measured = True
        try:
            super().connect(address)
        except OSError as exc:
            self._abort(exc)
            raise
        if stats:
            stats.connections += 1

    def send(self, data, *args, **kwargs):
        # The SDK expects the complete short request to be sent in this call.
        if self.fileno() == -1:
            raise ConnectionResetError("BaoStock 连接已关闭")
        try:
            super().sendall(data, *args, **kwargs)
        except OSError as exc:
            self._abort(exc)
            if stats := _current.get():
                stats.incomplete = True
            raise
        if stats := _current.get():
            stats.sent += len(data)
            stats.requests += 1
        return len(data)

    def recv(self, *args, **kwargs):
        stats = _current.get()
        try:
            data = super().recv(*args, **kwargs)
        except OSError as exc:
            self._abort(exc)
            raise
        if not data:
            # Older SDKs otherwise keep looping on recv() after peer EOF.
            self.close()
            raise ConnectionResetError("BaoStock 连接已关闭")
        if stats:
            stats.received += len(data)
        return data


@contextmanager
def monitor_baostock(timeout: float):
    """Scope the adapter to the serialized SDK session, never to Python's socket module."""
    import baostock as bs

    util = sys.modules.get("baostock.util.socketutil")
    if util is None or getattr(bs, "__name__", None) != "baostock" or getattr(util, "socket", None) is not socket:
        if stats := _current.get():
            stats.incomplete = True
        yield
        return
    clients = []

    def open_socket(*args, **kwargs):
        client = _DailySocket(*args, **kwargs)
        clients.append(client)
        client.settimeout(float(timeout))
        return client

    util.socket = SimpleNamespace(socket=open_socket, AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM)
    try:
        yield
    finally:
        util.socket = socket
        for client in clients:
            client.close()


def estimate_daily_mb(stocks: int, days: int) -> tuple[int, int]:
    """Decimal MB for an uncached daily window, including directory overhead."""
    count = max(1, int(stocks or 5500))
    rows = max(1, int(days))
    return (math.ceil(1 + count * (250 + 40 * rows) / 1_000_000),
            math.ceil(3 + count * (500 + 160 * rows) / 1_000_000))


def estimate_label(stocks: int, days: int) -> str:
    low, high = estimate_daily_mb(stocks, days)
    return (f"仅 BaoStock 日线及目录，按全市场 {days} 个交易日、无缓存估算 {low}–{high} MB。"
            "实际随缺口数量和压缩率变化，未计其他来源。")


def history_estimate(stocks: int, mode: str, days: int, years: int) -> str:
    if mode in ("recent_n_days", "full_market"):
        return estimate_label(stocks, days if mode == "recent_n_days" else years * 250)
    if mode in ("active_core", "trades_only", "smart_gap"):
        return "按缺口或选股范围请求，标的数未确定，流量待核。"
    return ""


def transfer_label(metrics: dict) -> str:
    """Use only validated counters, including when projecting untrusted old logs."""
    traffic = metrics.get("traffic")
    parts = []
    if isinstance(traffic, dict):
        values = [traffic.get(k) for k in ("received_bytes", "sent_bytes", "request_count", "timeouts")]
        if all(type(n) is int and 0 <= n < 2**63 for n in values):
            down, up, calls, timeouts = values
            scope = "部分计量" if traffic.get("partial_measurement") else "应用层"
            parts.append(f"BaoStock {scope}接收 {down / 1e6:.3f} MB，发送 {up / 1e6:.3f} MB，"
                         f"{calls} 次请求，{timeouts} 次超时")
    rows, overlap = metrics.get("fetched_rows"), metrics.get("overlap_rows")
    if type(rows) is int and type(overlap) is int and 0 <= overlap <= rows < 2**63:
        parts.append(f"取回 {rows:,} 行，已有 {overlap:,} 行" + (f"（{overlap / rows:.1%}）" if rows else ""))
    return " · ".join(parts)
