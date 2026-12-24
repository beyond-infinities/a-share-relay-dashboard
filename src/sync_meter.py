"""Local estimates and observed transfer counters. Never retain request contents."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
import math
import socket
import sys
from types import SimpleNamespace


class HttpTraffic:
    """Request counts and response body bytes only. Shared by this stage's F10 workers."""

    def __init__(self):
        self._lock = Lock()
        self.received = self.decoded = self.requests = self.failures = 0
        self.partial = False

    def record(self, received, decoded, failed, partial):
        with self._lock:
            self.requests += 1
            self.received += received
            self.decoded += decoded
            self.failures += int(failed)
            self.partial |= partial

    def metrics(self):
        if not self.requests:
            return {}
        return dict(received_bytes=self.received, decoded_fallback_bytes=self.decoded,
                    request_count=self.requests, failures=self.failures, partial_measurement=self.partial)


@dataclass
class HistoryTraffic:
    received: int = 0
    sent: int = 0
    requests: int = 0
    connections: int = 0
    timeouts: int = 0
    measured: bool = False
    incomplete: bool = False
    http: HttpTraffic = field(default_factory=HttpTraffic, repr=False, compare=False)

    def metrics(self) -> dict:
        if not self.measured and not self.incomplete:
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


def active_http_meter() -> HttpTraffic | None:
    current = _current.get()
    return current.http if current else None


@contextmanager
def measure_stages():
    """Include setup requests in the next stage. Reset only after its workers have joined."""
    def take():
        stats = _current.get()
        _current.set(HistoryTraffic())
        result = {}
        if sdk := stats.metrics():
            result["traffic"] = sdk
        if http := stats.http.metrics():
            result["http_traffic"] = http
        return result

    with measure_history():
        yield take


def _counter(value):
    return type(value) is int and 0 <= value < 2**63


_FIELDS = {
    "traffic": ("received_bytes", "sent_bytes", "request_count", "connections", "timeouts"),
    "http_traffic": ("received_bytes", "decoded_fallback_bytes", "request_count", "failures"),
}


def aggregate_traffic(steps) -> dict:
    """Only sum validated fields from step metrics. Never trust free text in old logs."""
    totals = {}
    incomplete = False
    for metrics in steps:
        if not isinstance(metrics, dict):
            incomplete = True
            continue
        for key, fields in _FIELDS.items():
            if key not in metrics:
                continue
            counters = metrics[key]
            total = totals.get(key, dict.fromkeys(fields, 0))
            if (not isinstance(counters, dict) or not all(_counter(counters.get(f)) for f in fields)
                    or not all(_counter(total[f] + counters[f]) for f in fields)
                    or type(counters.get("partial_measurement", False)) is not bool):
                incomplete = True
                continue
            totals[key] = total
            for f in fields:
                total[f] += counters[f]
            total["partial_measurement"] = (total.get("partial_measurement", False)
                                            or counters.get("partial_measurement", False)
                                            or (key == "http_traffic" and counters["decoded_fallback_bytes"] > 0))
    if incomplete:
        for total in totals.values():
            total["partial_measurement"] = True
    return totals


def _volume(size):
    return f"{size:,} B" if size < 1000 else f"{size / 1e6:.3f} MB"


def download_label(steps) -> str:
    totals = aggregate_traffic(steps)
    if not totals:
        return ""
    received = sum(row["received_bytes"] for row in totals.values())
    fallback = totals.get("http_traffic", {}).get("decoded_fallback_bytes", 0)
    partial = any(row["partial_measurement"] for row in totals.values())
    label = f"已计下载 {_volume(received)}" if received or not partial else "下载量待核"
    if partial:
        label += "（部分计量）"
    if fallback:
        label += f"，另有解码后 {_volume(fallback)} 未计入"
    return label


class _DailySocket(socket.socket):
    def _abort(self, exc: OSError):
        # The SDK otherwise tries to send logout on a socket with a pending
        # or truncated reply, potentially waiting a second timeout.
        self.close()
        if stats := _current.get():
            if isinstance(exc, TimeoutError):
                stats.timeouts += 1
            stats.incomplete = True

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
            if stats:
                stats.incomplete = True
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
    parts = []
    totals = aggregate_traffic([metrics])
    if http := totals.get("http_traffic"):
        label = f"HTTP 接收 {_volume(http['received_bytes'])}" if http["received_bytes"] else "HTTP 接收待核"
        if not http["received_bytes"] and not http["partial_measurement"]:
            label = "HTTP 接收 0 B"
        if http["partial_measurement"]:
            label += "（部分计量）"
        if http["decoded_fallback_bytes"]:
            label += f"，另有解码后 {_volume(http['decoded_fallback_bytes'])} 未计入"
        parts.append(f"{label}，{http['request_count']} 次请求，{http['failures']} 次失败")
    if traffic := totals.get("traffic"):
        if traffic["partial_measurement"] and not any(traffic[k] for k in _FIELDS["traffic"]):
            parts.append("BaoStock 部分计量，接收待核")
        else:
            scope = "部分计量" if traffic["partial_measurement"] else "应用层"
            parts.append(f"BaoStock {scope}接收 {_volume(traffic['received_bytes'])}，"
                         f"发送 {_volume(traffic['sent_bytes'])}，{traffic['request_count']} 次请求，"
                         f"{traffic['timeouts']} 次超时")
    rows, overlap = metrics.get("fetched_rows"), metrics.get("overlap_rows")
    if type(rows) is int and type(overlap) is int and 0 <= overlap <= rows < 2**63:
        parts.append(f"取回 {rows:,} 行，已有 {overlap:,} 行" + (f"（{overlap / rows:.1%}）" if rows else ""))
    return " · ".join(parts)
