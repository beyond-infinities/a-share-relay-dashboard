"""Unified A-share stock code normalization, exchange board limits, ETF detection, and symbol formatting."""

from __future__ import annotations

BENCHMARK_INDICES: dict[str, str] = {
    "sh000002": "上证A指",
    "sz399107": "深证A指",
    "sz399102": "创业板综",
    "sh000688": "科创50",
}

_ETF_PREFIXES: tuple[str, ...] = ("51", "56", "58", "15", "16")


def normalize_code(code: object) -> str:
    """Normalize a stock/ETF code into a trimmed 6-digit zero-padded string."""
    return str(code or "").strip().zfill(6)


def is_etf_code(code: object) -> bool:
    """Return True if a 6-digit code represents an exchange-traded fund (ETF/LOF)."""
    c = normalize_code(code)
    return len(c) == 6 and c.isdigit() and c.startswith(_ETF_PREFIXES)


def is_a_share_equity_code(code: object) -> bool:
    """Return True if a 6-digit code represents an A-share equity (Main/ChiNext/STAR/BSE)."""
    c = normalize_code(code)
    return len(c) == 6 and c.isdigit() and c.startswith(("00", "30", "60", "68", "8", "4", "92"))


def is_a_share_bs_code(bs_code: str) -> bool:
    """Filter Baostock codes ('sh.xxxxxx'/'sz.xxxxxx') to A-share equities (exclude indices/ETFs/bonds)."""
    if "." not in bs_code:
        return False
    prefix, raw = bs_code.lower().split(".", 1)
    if prefix == "sh":
        return raw.startswith(("600", "601", "603", "605", "688", "689"))
    if prefix == "sz":
        return raw.startswith(("000", "001", "002", "003", "300", "301"))
    return False


def classify_board_and_limit(code: object) -> tuple[str, float]:
    """Return (board_type, standard_limit_pct) for a 6-digit A-share stock code."""
    c = normalize_code(code)
    if c.startswith(("300", "301")):
        return "CHINEXT", 20.0
    if c.startswith(("688", "689")):
        return "STAR", 20.0
    if c.startswith(("8", "4", "92")):
        return "BSE", 30.0
    return "MAIN", 10.0


def get_benchmark_for_code(code: object) -> tuple[str, str, float] | None:
    """Return (index_code, index_name, standard_limit_pct) for severe-anomaly benchmark rules, or None."""
    c = normalize_code(code)
    if c.startswith(("600", "601", "603", "605")):
        return "sh000002", "上证A指", 10.0
    if c.startswith(("000", "001", "002", "003")):
        return "sz399107", "深证A指", 10.0
    if c.startswith(("300", "301")):
        return "sz399102", "创业板综", 20.0
    if c.startswith(("688", "689")):
        return "sh000688", "科创50", 20.0
    return None


def to_bs_code(code: object) -> str:
    """Convert a 6-digit A-share code into Baostock 'sh.xxxxxx' / 'sz.xxxxxx' format."""
    c = normalize_code(code)
    if c.startswith(("6", "9")):
        return f"sh.{c}"
    return f"sz.{c}"


def to_tx_symbol(code: object) -> str:
    """Convert a 6-digit A-share/ETF code into Tencent 'shxxxxxx' / 'szxxxxxx' / 'bjxxxxxx' format."""
    c = normalize_code(code)
    if c.startswith(("8", "4", "92")):
        return f"bj{c}"
    return f"sh{c}" if c.startswith(("6", "9", "5")) else f"sz{c}"


def to_em_secucode(code: object) -> str:
    """Convert a 6-digit code into Eastmoney F10 'SHxxxxxx'/'SZxxxxxx'/'BJxxxxxx' format."""
    c = normalize_code(code)
    if c.startswith(("8", "4", "92")):
        return f"BJ{c}"
    if c.startswith(("6", "9")):
        return f"SH{c}"
    return f"SZ{c}"
