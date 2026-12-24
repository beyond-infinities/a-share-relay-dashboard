"""Unified Tencent `qt.gtimg.cn` spot quote parser, batched whole-market client, and single-stock cache.

Zero-WAF, thread-safe HTTP Keep-Alive client shared by:
- Single-stock K-line same-day live bar fusion (`src/kline_engine.py`)
- Severe-anomaly candidate batch close top-up (`src/anomaly_monitor.py`)
- Phase 3 whole-market same-day incremental daily K-line sync
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

import numpy as np

from src.common.http_client import http_session, request_failure
from src.common.stock_codes import normalize_code, to_tx_symbol

_TX_LIVE_LOCK = threading.Lock()
_TX_LIVE_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}
_TX_LIVE_TTL_SEC = 120.0


def clear_live_bar_cache(code: str | None = None) -> None:
    """Clear in-memory short-lived Tencent spot bar cache for one stock or all stocks."""
    with _TX_LIVE_LOCK:
        if code is None:
            _TX_LIVE_CACHE.clear()
        else:
            _TX_LIVE_CACHE.pop(normalize_code(code), None)


def _safe_float(val: object, default: float = 0.0) -> float:
    try:
        out = float(str(val).strip())
        return out if np.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def parse_tx_spot_quote_line(
    line: str,
    expected_code: str = "",
    *,
    include_suspended: bool = False,
) -> dict[str, Any] | None:
    """Parse one `qt.gtimg.cn` tilde-delimited quote line into a normalized daily OHLCV bar dict."""
    if not line or "~" not in line:
        return None
    parts = line.strip().split("~")
    if len(parts) <= 37:
        return None

    raw_code = str(parts[2]).strip()
    if not raw_code or not raw_code.isdigit():
        return None
    code_s = normalize_code(raw_code)
    if expected_code and code_s != normalize_code(expected_code):
        return None

    name_s = str(parts[1]).strip()
    close_v = _safe_float(parts[3])
    preclose_v = _safe_float(parts[4])
    open_v = _safe_float(parts[5])
    vol_hands = _safe_float(parts[6])
    raw_ts = str(parts[30]).strip()
    td = raw_ts[:8]
    quote_hms = raw_ts[8:14] if len(raw_ts) >= 14 else ""
    pct_chg = _safe_float(parts[32])
    high_v = _safe_float(parts[33])
    low_v = _safe_float(parts[34])

    # Field 37 is turnover amount in 万元 (1e4 RMB); fallback to slash-separated field 35
    amount_wan = _safe_float(parts[37], default=-1.0)
    amount_yuan = amount_wan * 1e4 if amount_wan >= 0 else 0.0
    if amount_yuan <= 0 and len(parts) > 35 and "/" in str(parts[35]):
        seg = str(parts[35]).split("/")
        if len(seg) >= 3:
            amount_yuan = _safe_float(seg[2], default=0.0)

    turnover_pct = _safe_float(parts[38]) if len(parts) > 38 else 0.0

    if len(td) != 8 or not td.isdigit():
        return None

    is_st = 1 if ("ST" in name_s.upper()) else 0
    is_suspended = (open_v <= 0) or (high_v <= 0) or (low_v <= 0) or (close_v <= 0) or (vol_hands <= 0)

    if is_suspended:
        if not include_suspended:
            return None
        ref_px = close_v if close_v > 0 else preclose_v
        if ref_px <= 0:
            return None
        return {
            "trade_date": td,
            "quote_hms": quote_hms,
            "code": code_s,
            "name": name_s,
            "open": ref_px,
            "high": ref_px,
            "low": ref_px,
            "close": ref_px,
            "preclose": preclose_v if preclose_v > 0 else ref_px,
            "volume": 0.0,
            "amount": 0.0,
            "turnover": 0.0,
            "pct_chg": 0.0,
            "is_st": is_st,
            "tradestatus": 0,
            "is_live": True,
        }

    high_v = max(high_v, open_v, close_v)
    low_v = min(low_v, open_v, close_v)
    if preclose_v <= 0 and (1.0 + pct_chg / 100.0) > 0:
        preclose_v = round(close_v / (1.0 + pct_chg / 100.0), 4)

    return {
        "trade_date": td,
        "quote_hms": quote_hms,
        "code": code_s,
        "name": name_s,
        "open": open_v,
        "high": high_v,
        "low": low_v,
        "close": close_v,
        "preclose": preclose_v,
        "volume": vol_hands * 100.0,
        "amount": amount_yuan,
        "turnover": turnover_pct,
        "pct_chg": pct_chg,
        "is_st": is_st,
        "tradestatus": 1,
        "is_live": True,
    }


def fetch_tx_spot_bars_batch(
    codes: list[str],
    *,
    bypass_proxy: bool = True,
    chunk_size: int = 60,
    timeout: float | tuple[float, float] = (3.0, 8.0),
    include_suspended: bool = False,
    max_retries: int = 2,
    errors_out: list[str] | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, Any]]:
    """Fetch same-day OHLCV spot bars in HTTP Keep-Alive batches via `qt.gtimg.cn` (zero WAF)."""
    clean_codes = list(dict.fromkeys(normalize_code(c) for c in codes if str(c or "").strip()))
    if not clean_codes:
        return []

    out: list[dict[str, Any]] = []
    step = max(1, int(chunk_size))
    attempts = max(1, int(max_retries))
    total = len(clean_codes)

    with http_session(bypass_proxy=bypass_proxy) as sess:
        for start in range(0, total, step):
            batch = clean_codes[start : start + step]
            q_str = ",".join(to_tx_symbol(c) for c in batch)
            last_err: str | None = None
            for attempt in range(attempts):
                try:
                    resp = sess.get(f"https://qt.gtimg.cn/q={q_str}", timeout=timeout)
                    if resp.status_code == 200 and resp.text:
                        for line in resp.text.strip().splitlines():
                            parsed = parse_tx_spot_quote_line(line, include_suspended=include_suspended)
                            if parsed is not None:
                                out.append(parsed)
                        last_err = None
                        break
                    last_err = f"HTTP {resp.status_code}"
                except Exception as exc:
                    last_err = request_failure(exc)
                if attempt < attempts - 1:
                    time.sleep(0.3 * (attempt + 1))
            if last_err is not None and errors_out is not None:
                errors_out.append(f"batch[{start}:{start + len(batch)}]: {last_err}")
            if progress_cb is not None:
                done = min(total, start + len(batch))
                progress_cb(done, total, f"腾讯批量行情 {done}/{total}")

    return out


def fetch_tx_live_bar(
    code: str,
    *,
    bypass_proxy: bool = True,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """Fetch same-day OHLCV spot snapshot for a single stock via `qt.gtimg.cn` (120s cache, zero WAF)."""
    c = normalize_code(code)
    now = time.monotonic()
    if use_cache:
        with _TX_LIVE_LOCK:
            cached = _TX_LIVE_CACHE.get(c)
            if cached is not None and (now - cached[0]) < _TX_LIVE_TTL_SEC:
                return dict(cached[1]) if cached[1] is not None else None

    sym = to_tx_symbol(c)
    bar: dict[str, Any] | None = None
    with http_session(bypass_proxy=bypass_proxy) as sess:
        try:
            resp = sess.get(f"https://qt.gtimg.cn/q={sym}", timeout=(1.5, 2.5))
            if resp.status_code == 200 and resp.text:
                for line in resp.text.strip().splitlines():
                    parsed = parse_tx_spot_quote_line(line, expected_code=c)
                    if parsed is not None:
                        bar = parsed
                        break
        except Exception:
            bar = None

    with _TX_LIVE_LOCK:
        _TX_LIVE_CACHE[c] = (now, dict(bar) if bar is not None else None)
    return bar
