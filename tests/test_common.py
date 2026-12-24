"""Unit tests for shared `src/common/*` utilities and Phase 2 facade backward compatibility."""

from __future__ import annotations

import socket
import sys
from unittest.mock import MagicMock, patch

from src.common.baostock_client import baostock_session, fetch_bs_table
from src.common.http_client import create_http_session, http_session
from src.common.stock_codes import (
    classify_board_and_limit,
    get_benchmark_for_code,
    is_a_share_bs_code,
    is_a_share_equity_code,
    is_etf_code,
    normalize_code,
    to_bs_code,
    to_em_secucode,
    to_tx_symbol,
)
from src.common.tx_quotes import fetch_tx_spot_bars_batch, parse_tx_spot_quote_line


def test_stock_code_classification_and_symbol_converters():
    assert normalize_code("158") == "000158"
    assert is_etf_code("510300") is True
    assert is_etf_code("159915") is True
    assert is_etf_code("600410") is False

    assert is_a_share_equity_code("000158") is True
    assert is_a_share_equity_code("300339") is True
    assert is_a_share_equity_code("688001") is True
    assert is_a_share_equity_code("510300") is False

    assert is_a_share_bs_code("sh.600410") is True
    assert is_a_share_bs_code("sz.300339") is True
    assert is_a_share_bs_code("sh.000001") is False

    assert classify_board_and_limit("600410") == ("MAIN", 10.0)
    assert classify_board_and_limit("300339") == ("CHINEXT", 20.0)
    assert classify_board_and_limit("688001") == ("STAR", 20.0)
    assert classify_board_and_limit("920001") == ("BSE", 30.0)

    assert get_benchmark_for_code("600410")[0] == "sh000002"
    assert get_benchmark_for_code("000158")[0] == "sz399107"
    assert get_benchmark_for_code("300339")[0] == "sz399102"
    assert get_benchmark_for_code("688001")[0] == "sh000688"
    assert get_benchmark_for_code("510300") is None

    assert to_bs_code("600410") == "sh.600410"
    assert to_bs_code("000158") == "sz.000158"
    assert to_tx_symbol("600410") == "sh600410"
    assert to_tx_symbol("510300") == "sh510300"
    assert to_tx_symbol("000158") == "sz000158"
    assert to_em_secucode("600410") == "SH600410"
    assert to_em_secucode("000158") == "SZ000158"
    assert to_em_secucode("920001") == "BJ920001"


def test_http_session_trust_env_toggle():
    s_direct = create_http_session(bypass_proxy=True)
    try:
        assert s_direct.trust_env is False
    finally:
        s_direct.close()

    with http_session(bypass_proxy=False, headers={"X-Test": "1"}) as s_proxy:
        assert s_proxy.trust_env is True
        assert s_proxy.headers["X-Test"] == "1"


def test_tx_quotes_batch_and_suspended_handling():
    def _build_line(code: str, name: str, close: str, pre: str, op: str, vol: str, ts: str, pct: str, hi: str, lo: str, amt_wan: str, turn: str) -> str:
        parts = ["0"] * 45
        parts[1] = name
        parts[2] = code
        parts[3] = close
        parts[4] = pre
        parts[5] = op
        parts[6] = vol
        parts[30] = ts
        parts[32] = pct
        parts[33] = hi
        parts[34] = lo
        parts[37] = amt_wan
        parts[38] = turn
        return 'v_sz="1~' + "~".join(parts[1:]) + '";'

    active_line = _build_line("000158", "常山北明", "25.40", "25.25", "24.49", "4215606", "20261210150003", "0.59", "26.96", "23.72", "1076346.86", "26.50")
    susp_line = _build_line("000999", "停牌测试", "12.00", "12.00", "0.00", "0", "20261210150000", "0.00", "0.00", "0.00", "0", "0.00")

    # Default include_suspended=False skips suspended line
    assert parse_tx_spot_quote_line(susp_line, include_suspended=False) is None
    susp_parsed = parse_tx_spot_quote_line(susp_line, include_suspended=True)
    assert susp_parsed is not None
    assert susp_parsed["tradestatus"] == 0
    assert susp_parsed["close"] == 12.0
    assert susp_parsed["quote_hms"] == "150000"

    active_parsed = parse_tx_spot_quote_line(active_line)
    assert active_parsed is not None
    assert active_parsed["trade_date"] == "20261210"
    assert active_parsed["quote_hms"] == "150003"
    assert active_parsed["tradestatus"] == 1
    assert active_parsed["volume"] == 421560600.0

    fake_resp = MagicMock(status_code=200, text=active_line + "\n" + susp_line)
    fake_sess = MagicMock()
    fake_sess.get.return_value = fake_resp
    with patch("src.common.http_client.requests.Session", return_value=fake_sess):
        rows = fetch_tx_spot_bars_batch(["000158", "000158", "000999"], chunk_size=50, include_suspended=True)
    assert len(rows) == 2
    assert {r["code"]: r["tradestatus"] for r in rows} == {"000158": 1, "000999": 0}
    called_url = fake_sess.get.call_args.args[0]
    assert called_url.endswith("q=sz000158,sz000999")

    # Malformed blank or non-digit code field must be rejected (never coerced to "000000")
    blank_code_line = _build_line("", "无效", "10.00", "10.00", "10.00", "100", "20261210150000", "0.00", "10.00", "10.00", "10", "1.0")
    non_digit_line = _build_line("abc", "无效", "10.00", "10.00", "10.00", "100", "20261210150000", "0.00", "10.00", "10.00", "10", "1.0")
    assert parse_tx_spot_quote_line(blank_code_line) is None
    assert parse_tx_spot_quote_line(non_digit_line) is None

    # Verify max_retries recovers transient error and errors_out records permanent batch failures
    flaky_sess = MagicMock()
    flaky_sess.get.side_effect = [RuntimeError("conn reset"), fake_resp]
    errs_ok: list[str] = []
    with patch("src.common.http_client.requests.Session", return_value=flaky_sess), patch(
        "src.common.tx_quotes.time.sleep"
    ):
        recovered = fetch_tx_spot_bars_batch(["000158"], max_retries=2, errors_out=errs_ok)
    assert len(recovered) == 1
    assert errs_ok == []

    fail_sess = MagicMock()
    fail_sess.get.return_value = MagicMock(status_code=503, text="")
    errs_fail: list[str] = []
    with patch("src.common.http_client.requests.Session", return_value=fail_sess), patch(
        "src.common.tx_quotes.time.sleep"
    ):
        failed = fetch_tx_spot_bars_batch(["000158"], max_retries=2, errors_out=errs_fail)
    assert failed == []
    assert len(errs_fail) == 1 and "HTTP 503" in errs_fail[0]


def test_baostock_session_restores_socket_timeout_and_logs_out(monkeypatch):
    fake_bs = MagicMock()
    fake_bs.login.return_value = MagicMock(error_code="0", error_msg="ok")
    monkeypatch.setitem(sys.modules, "baostock", fake_bs)

    orig_timeout = socket.getdefaulttimeout()
    with baostock_session(timeout=12.5) as bs:
        assert bs is fake_bs
        assert socket.getdefaulttimeout() == orig_timeout
    assert socket.getdefaulttimeout() == orig_timeout
    assert fake_bs.logout.called

    # Verify fetch_bs_table drains rows properly
    fake_rs = MagicMock(error_code="0", fields=["a", "b"])
    fake_rs.next.side_effect = [True, True, False]
    fake_rs.get_row_data.side_effect = [["1", "x"], ["2", "y"]]
    df = fetch_bs_table(fake_rs)
    assert list(df.columns) == ["a", "b"]
    assert len(df) == 2


def test_phase2_facades_export_all_expected_symbols(tmp_path):
    import src.db as db_facade
    import src.history_store as hist_facade
    import src.storage.duckdb_core as duckdb_core
    import src.storage.sqlite_core as sqlite_core
    import ui.tab_market as market_facade

    assert len(db_facade.__all__) == 25
    for sym in db_facade.__all__:
        assert hasattr(db_facade, sym), f"src.db missing exported symbol {sym}"
    assert db_facade.DEFAULT_DB_PATH == sqlite_core.DEFAULT_DB_PATH
    assert db_facade.get_connection is sqlite_core.get_connection

    assert len(hist_facade.__all__) == 43
    for sym in hist_facade.__all__:
        assert hasattr(hist_facade, sym), f"src.history_store missing exported symbol {sym}"
    assert hist_facade.DEFAULT_HISTORY_DB_PATH == duckdb_core.DEFAULT_HISTORY_DB_PATH
    assert hist_facade.get_history_connection is duckdb_core.get_history_connection

    assert len(market_facade.__all__) == 6
    for sym in market_facade.__all__:
        assert hasattr(market_facade, sym), f"ui.tab_market missing exported symbol {sym}"

    # Edge-case guard: empty-string codes list in load_bars_5m must not emit invalid SQL `IN ()`
    duck_db = tmp_path / "empty_5m.duckdb"
    hist_facade.init_history_db(duck_db)
    empty_5m = hist_facade.load_bars_5m(["", ""], "20261210", db_path=duck_db)
    assert empty_5m.empty
