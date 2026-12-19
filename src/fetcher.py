"""Resilient AKShare data fetcher and schema normalizer for post-close analysis."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from datetime import date, datetime
from typing import Callable, Iterator

import akshare as ak
import pandas as pd
import requests

from src.limit_reasons import fetch_review


@contextmanager
def _proxy_context(bypass_proxy: bool) -> Iterator[None]:
    """Temporarily bypass HTTP(S) proxy environment variables if requested."""
    if not bypass_proxy:
        yield
        return
    proxy_keys = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy")
    saved = {k: os.environ.get(k) for k in proxy_keys}
    saved_no_proxy = os.environ.get("NO_PROXY")
    try:
        for k in proxy_keys:
            os.environ.pop(k, None)
        os.environ["NO_PROXY"] = "*"
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if saved_no_proxy is None:
            os.environ.pop("NO_PROXY", None)
        else:
            os.environ["NO_PROXY"] = saved_no_proxy


def _retry_call(
    fn: Callable[[], pd.DataFrame],
    label: str,
    max_retries: int = 3,
    bypass_proxy: bool = False,
    *,
    allow_empty_dt: bool = False,
) -> tuple[pd.DataFrame, str | None, bool]:
    """Execute an AKShare fetch with retries.

    Returns (dataframe, warning_or_error_msg, is_transient_failure).
    """
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            with _proxy_context(bypass_proxy):
                df = fn()
            return (df if isinstance(df, pd.DataFrame) else pd.DataFrame()), None, False
        except ValueError as exc:
            # AKShare raises ValueError when zbgc/dtgc is queried beyond 30 days.
            return pd.DataFrame(), f"{label}: {exc}", False
        except TypeError as exc:
            # AKShare's stock_zt_pool_dtgc_em raises TypeError if Eastmoney returns data=None (0 limit-downs).
            if allow_empty_dt and "NoneType" in str(exc):
                return pd.DataFrame(), None, False
            last_exc = exc
        except Exception as exc:
            last_exc = exc
        if attempt < max_retries - 1:
            time.sleep(1.0 * (attempt + 1))
    return pd.DataFrame(), f"{label} 获取失败: {last_exc}", True


def get_trade_calendar(bypass_proxy: bool = False) -> list[str]:
    """Return the source calendar including its upper coverage boundary."""
    df, err, _ = _retry_call(ak.calendar_trade_date_hist_sina, "交易日历", bypass_proxy=bypass_proxy)
    if df.empty:
        raise RuntimeError(err or "无法获取A股交易日历")
    return sorted({d.strftime("%Y%m%d") for d in pd.to_datetime(df["trade_date"]).dt.date})


def get_recent_trade_dates(
    count: int = 30,
    end_date: str | None = None,
    bypass_proxy: bool = False,
) -> list[str]:
    """Return up to `count` recent A-share trading dates (YYYYMMDD) up to `end_date`.

    If `end_date` is omitted and local time is before 09:30 CST, today is excluded
    because the market has not opened yet.
    """
    now = datetime.now()
    if end_date:
        target_end = pd.to_datetime(end_date).date()
    else:
        target_end = now.date()
        if now.hour < 9 or (now.hour == 9 and now.minute < 30):
            target_end = (pd.Timestamp(target_end) - pd.Timedelta(days=1)).date()

    end = target_end.strftime("%Y%m%d")
    return [d for d in get_trade_calendar(bypass_proxy) if d <= end][-count:]


def format_hhmmss(val: object) -> str:
    """Normalize Eastmoney HHMMSS integer/string into HH:MM:SS display string."""
    s = str(val or "").strip()
    if s in ("", "nan", "None", "000000"):
        return ""
    digits = "".join(ch for ch in s if ch.isdigit()).zfill(6)[:6]
    return f"{digits[0:2]}:{digits[2:4]}:{digits[4:6]}"


def normalize_zt_pool(raw: pd.DataFrame) -> pd.DataFrame:
    """Normalize ak.stock_zt_pool_em output to internal schema."""
    if raw.empty:
        return pd.DataFrame()
    daily_attribution = pd.Series("", index=raw.index, dtype="object")
    for name in ("涨停原因", "涨停原因/概念", "涨停原因及概念", "原因"):
        if name in raw.columns:
            daily_attribution = daily_attribution.mask(
                daily_attribution.eq(""), raw[name].fillna("").astype(str).str.strip()
            )
    df = pd.DataFrame(
        {
            "code": raw["代码"].astype(str).str.zfill(6),
            "name": raw["名称"].astype(str),
            "pct_chg": pd.to_numeric(raw["涨跌幅"], errors="coerce"),
            "close_price": pd.to_numeric(raw["最新价"], errors="coerce"),
            "amount": pd.to_numeric(raw["成交额"], errors="coerce"),
            "float_mv": pd.to_numeric(raw["流通市值"], errors="coerce"),
            "total_mv": pd.to_numeric(raw["总市值"], errors="coerce"),
            "turnover_rate": pd.to_numeric(raw["换手率"], errors="coerce"),
            "seal_amount": pd.to_numeric(raw["封板资金"], errors="coerce"),
            "first_seal_time": raw["首次封板时间"].apply(format_hhmmss),
            "last_seal_time": raw["最后封板时间"].apply(format_hhmmss),
            "bomb_count": pd.to_numeric(raw["炸板次数"], errors="coerce").fillna(0).astype(int),
            "limit_stat": raw["涨停统计"].astype(str),
            "lianban_count": pd.to_numeric(raw["连板数"], errors="coerce").fillna(1).astype(int),
            "industry": raw["所属行业"].fillna("").astype(str),
            # The upstream pool may omit this field. Preserve the raw same-day
            # evidence when present and keep an explicit blank otherwise.
            "daily_attribution": daily_attribution,
        }
    )
    return df


def normalize_prev_zt_pool(raw: pd.DataFrame) -> pd.DataFrame:
    """Normalize ak.stock_zt_pool_previous_em output to internal schema."""
    if raw.empty:
        return pd.DataFrame()
    df = pd.DataFrame(
        {
            "code": raw["代码"].astype(str).str.zfill(6),
            "name": raw["名称"].astype(str),
            "pct_chg": pd.to_numeric(raw["涨跌幅"], errors="coerce"),
            "close_price": pd.to_numeric(raw["最新价"], errors="coerce"),
            "limit_up_price": pd.to_numeric(raw["涨停价"], errors="coerce"),
            "amount": pd.to_numeric(raw["成交额"], errors="coerce"),
            "float_mv": pd.to_numeric(raw["流通市值"], errors="coerce"),
            "total_mv": pd.to_numeric(raw["总市值"], errors="coerce"),
            "turnover_rate": pd.to_numeric(raw["换手率"], errors="coerce"),
            "speed": pd.to_numeric(raw["涨速"], errors="coerce"),
            "amplitude": pd.to_numeric(raw["振幅"], errors="coerce"),
            "yesterday_seal_time": raw["昨日封板时间"].apply(format_hhmmss),
            "yesterday_lianban": pd.to_numeric(raw["昨日连板数"], errors="coerce").fillna(1).astype(int),
            "limit_stat": raw["涨停统计"].astype(str),
            "industry": raw["所属行业"].fillna("").astype(str),
        }
    )
    return df


def normalize_zb_pool(raw: pd.DataFrame) -> pd.DataFrame:
    """Normalize ak.stock_zt_pool_zbgc_em output to internal schema."""
    if raw.empty:
        return pd.DataFrame()
    df = pd.DataFrame(
        {
            "code": raw["代码"].astype(str).str.zfill(6),
            "name": raw["名称"].astype(str),
            "pct_chg": pd.to_numeric(raw["涨跌幅"], errors="coerce"),
            "close_price": pd.to_numeric(raw["最新价"], errors="coerce"),
            "limit_up_price": pd.to_numeric(raw["涨停价"], errors="coerce"),
            "amount": pd.to_numeric(raw["成交额"], errors="coerce"),
            "float_mv": pd.to_numeric(raw["流通市值"], errors="coerce"),
            "total_mv": pd.to_numeric(raw["总市值"], errors="coerce"),
            "turnover_rate": pd.to_numeric(raw["换手率"], errors="coerce"),
            "speed": pd.to_numeric(raw["涨速"], errors="coerce"),
            "first_seal_time": raw["首次封板时间"].apply(format_hhmmss),
            "bomb_count": pd.to_numeric(raw["炸板次数"], errors="coerce").fillna(1).astype(int),
            "limit_stat": raw["涨停统计"].astype(str),
            "amplitude": pd.to_numeric(raw["振幅"], errors="coerce"),
            "industry": raw["所属行业"].fillna("").astype(str),
        }
    )
    return df


def normalize_dt_pool(raw: pd.DataFrame) -> pd.DataFrame:
    """Normalize ak.stock_zt_pool_dtgc_em output to internal schema."""
    if raw.empty:
        return pd.DataFrame()
    df = pd.DataFrame(
        {
            "code": raw["代码"].astype(str).str.zfill(6),
            "name": raw["名称"].astype(str),
            "pct_chg": pd.to_numeric(raw["涨跌幅"], errors="coerce"),
            "close_price": pd.to_numeric(raw["最新价"], errors="coerce"),
            "amount": pd.to_numeric(raw["成交额"], errors="coerce"),
            "float_mv": pd.to_numeric(raw["流通市值"], errors="coerce"),
            "total_mv": pd.to_numeric(raw["总市值"], errors="coerce"),
            "pe_dynamic": pd.to_numeric(raw["动态市盈率"], errors="coerce"),
            "turnover_rate": pd.to_numeric(raw["换手率"], errors="coerce"),
            "seal_amount": pd.to_numeric(raw["封单资金"], errors="coerce"),
            "last_seal_time": raw["最后封板时间"].apply(format_hhmmss),
            "board_amount": pd.to_numeric(raw["板上成交额"], errors="coerce"),
            "continuous_dt": pd.to_numeric(raw["连续跌停"], errors="coerce").fillna(1).astype(int),
            "open_count": pd.to_numeric(raw["开板次数"], errors="coerce").fillna(0).astype(int),
            "industry": raw["所属行业"].fillna("").astype(str),
        }
    )
    return df


def _verify_eastmoney_qdate(trade_date: str, bypass_proxy: bool = False) -> str | None:
    """Verify Eastmoney push2ex actually serves data for `trade_date` (not stale prior day)."""
    import requests

    url = "https://push2ex.eastmoney.com/getTopicZTPool"
    params = {
        "ut": "7eea3edcaed734bea9cbfc24409ed989",
        "dpt": "wz.ztzt",
        "Pageindex": "0",
        "pagesize": "1",
        "sort": "fbt:asc",
        "date": trade_date,
    }
    try:
        with _proxy_context(bypass_proxy):
            resp = requests.get(url, params=params, timeout=10)
            data_json = resp.json()
        data = data_json.get("data")
        if not data:
            return f"{trade_date}: 东财涨停池暂无该日数据"
        qdate = str(data.get("qdate") or "")
        if not qdate:
            return f"{trade_date}: 东财涨停池未返回行情日期，已跳过"
        if qdate != trade_date:
            return f"{trade_date}: 东财接口返回的是 {qdate} 的数据（可能尚未开盘/收盘），已跳过"
    except Exception:
        return f"{trade_date}: 无法核对东财涨停池行情日期，已跳过"
    return None


def fetch_index_series(
    start_date: str,
    end_date: str,
    bypass_proxy: bool = False,
) -> dict[str, dict[str, float]]:
    """Fetch Shanghai + Shenzhen daily index close/pct/total_amount keyed by YYYYMMDD.

    Uses Tencent (`index_zh_daily_tx`) as primary source to avoid Eastmoney push2 rate limits,
    falling back to Sina (`index_zh_daily_sina`) if needed.
    """
    padded_start = (pd.to_datetime(start_date) - pd.Timedelta(days=15)).strftime("%Y%m%d")

    sh_raw, _, sh_failed = _retry_call(
        lambda: ak.index_zh_daily_tx(symbol="sh000001", start_date=padded_start, end_date=end_date),
        "腾讯上证指数",
        bypass_proxy=bypass_proxy,
    )
    sz_raw, _, _ = _retry_call(
        lambda: ak.index_zh_daily_tx(symbol="sz399001", start_date=padded_start, end_date=end_date),
        "腾讯深证成指",
        bypass_proxy=bypass_proxy,
    )

    if sh_raw.empty or sh_failed:
        sh_raw, _, _ = _retry_call(
            lambda: ak.index_zh_daily_sina(symbol="sh000001"),
            "新浪上证指数",
            bypass_proxy=bypass_proxy,
        )
        if sz_raw.empty:
            sz_raw, _, _ = _retry_call(
                lambda: ak.index_zh_daily_sina(symbol="sz399001"),
                "新浪深证成指",
                bypass_proxy=bypass_proxy,
            )

    if sh_raw.empty:
        return {}

    sh = sh_raw.copy()
    sh["trade_date"] = pd.to_datetime(sh["date"]).dt.strftime("%Y%m%d")
    sh = sh.sort_values("trade_date").drop_duplicates("trade_date")
    sh["close"] = pd.to_numeric(sh["close"], errors="coerce")
    sh["pct_chg"] = sh["close"].pct_change() * 100.0

    sz_amount_map: dict[str, float] = {}
    if not sz_raw.empty and "amount" in sz_raw.columns:
        sz = sz_raw.copy()
        sz["trade_date"] = pd.to_datetime(sz["date"]).dt.strftime("%Y%m%d")
        sz_amount_map = dict(zip(sz["trade_date"], pd.to_numeric(sz["amount"], errors="coerce").fillna(0.0)))

    result: dict[str, dict[str, float]] = {}
    for _, row in sh.iterrows():
        td = row["trade_date"]
        if td < start_date or td > end_date:
            continue
        sh_amt = float(row["amount"]) if ("amount" in sh.columns and pd.notna(row["amount"])) else 0.0
        sz_amt = float(sz_amount_map.get(td, 0.0))
        total_amt = (sh_amt + sz_amt) if (sh_amt > 0 or sz_amt > 0) else None
        result[td] = {
            "sh_index_close": float(row["close"]) if pd.notna(row["close"]) else None,
            "sh_index_pct": round(float(row["pct_chg"]), 2) if pd.notna(row["pct_chg"]) else None,
            "total_amount": total_amt,
        }
    return result


def fetch_day_pools(
    trade_date: str,
    bypass_proxy: bool = False,
) -> tuple[dict[str, pd.DataFrame], list[str], bool]:
    """Fetch all four limit-board pools for a single trade_date (YYYYMMDD).

    Returns (pools_dict, warnings, unsafe_to_replace_snapshot).
    """
    warnings: list[str] = []
    qdate_err = _verify_eastmoney_qdate(trade_date, bypass_proxy=bypass_proxy)
    if qdate_err:
        return (
            {
                "zt_pool": pd.DataFrame(),
                "prev_zt_pool": pd.DataFrame(),
                "zb_pool": pd.DataFrame(),
                "dt_pool": pd.DataFrame(),
            },
            [qdate_err],
            True,
        )

    has_failure = False

    zt_raw, err, failed = _retry_call(
        lambda: ak.stock_zt_pool_em(date=trade_date), f"{trade_date} 涨停股池", bypass_proxy=bypass_proxy
    )
    if err:
        warnings.append(err)
    has_failure = has_failure or failed
    time.sleep(0.2)

    prev_raw, err, failed = _retry_call(
        lambda: ak.stock_zt_pool_previous_em(date=trade_date), f"{trade_date} 昨日涨停", bypass_proxy=bypass_proxy
    )
    if err:
        warnings.append(err)
    has_failure = has_failure or failed
    time.sleep(0.2)

    zb_raw, err, failed = _retry_call(
        lambda: ak.stock_zt_pool_zbgc_em(date=trade_date), f"{trade_date} 炸板股池", bypass_proxy=bypass_proxy
    )
    if err:
        warnings.append(err)
    has_failure = has_failure or failed
    time.sleep(0.2)

    dt_raw, err, failed = _retry_call(
        lambda: ak.stock_zt_pool_dtgc_em(date=trade_date), f"{trade_date} 跌停股池",
        bypass_proxy=bypass_proxy, allow_empty_dt=True,
    )
    if err:
        warnings.append(err)
    has_failure = has_failure or failed

    unsafe = has_failure or bool(warnings)
    pool = normalize_zt_pool(zt_raw)
    if not unsafe and not pool.empty and pool["daily_attribution"].eq("").any():
        try:
            reasons = fetch_review(trade_date, pool, bypass_proxy=bypass_proxy)
        except (requests.RequestException, ValueError, OSError):
            reasons = {}
        pool["post_close_reason"] = pool["code"].map(reasons).fillna("")
        missing = int((pool["daily_attribution"].eq("") & pool["post_close_reason"].eq("")).sum())
        if missing:
            warnings.append(f"{trade_date}: {missing} 只涨停股缺可核当日归因，保留行情")
    return (
        {
            "zt_pool": pool,
            "prev_zt_pool": normalize_prev_zt_pool(prev_raw),
            "zb_pool": normalize_zb_pool(zb_raw),
            "dt_pool": normalize_dt_pool(dt_raw),
        },
        warnings,
        # Out-of-window ValueError is not transient, but its empty frame must
        # never replace a retained pool. A legitimate empty DT has no warning.
        unsafe,
    )
