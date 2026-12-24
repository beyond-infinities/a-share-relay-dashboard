"""Resilient AKShare data fetcher and schema normalizer for post-close analysis."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from functools import partial
from typing import Callable, Iterator

import akshare as ak
import pandas as pd
import requests

from src.common.ak_http import read_ak
from src.common.http_client import http_session, request_failure
from src.historical_pools import EvidenceGap, HistoricalPools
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
    observe: Callable | None = None,
    **params,
) -> tuple[pd.DataFrame, str | None, bool]:
    """Execute an AKShare fetch with retries.

    Returns (dataframe, warning_or_error_msg, is_transient_failure).
    """
    last_exc: Exception | None = None
    expected_count = None

    def capture(payload):
        nonlocal expected_count
        observe(payload)
        data = payload["data"]
        expected_count = 0 if data is None else data["tc"]

    for attempt in range(max_retries):
        expected_count = None
        try:
            df = read_ak(fn, bypass_proxy=bypass_proxy, observe=capture if observe else None, **params)
            if expected_count is not None and (not isinstance(df, pd.DataFrame) or len(df) != expected_count):
                raise EvidenceGap("股池解析行数与回执不一致")
            return (df if isinstance(df, pd.DataFrame) else pd.DataFrame()), None, False
        except EvidenceGap as exc:
            return pd.DataFrame(), f"{label}: {exc}", False
        except ValueError:
            # AKShare raises ValueError when zbgc/dtgc is queried beyond 30 days.
            return pd.DataFrame(), f"{label}: 超出查询窗口或数据无法解析", False
        except TypeError as exc:
            # AKShare's stock_zt_pool_dtgc_em raises TypeError if Eastmoney returns data=None (0 limit-downs).
            if allow_empty_dt and expected_count == 0 and "NoneType" in str(exc):
                return pd.DataFrame(), None, False
            last_exc = exc
        except Exception as exc:
            last_exc = exc
        if attempt < max_retries - 1:
            time.sleep(1.0 * (attempt + 1))
    return pd.DataFrame(), f"{label} 获取失败: {request_failure(last_exc)}", True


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


def _verify_eastmoney_qdate(trade_date: str, bypass_proxy: bool = False) -> str | date | None:
    """Return None on agreement, a mismatched date, or a blocking diagnostic."""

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
        with http_session(bypass_proxy) as session:
            resp = session.get(url, params=params, timeout=10)
            resp.raise_for_status()
            data_json = resp.json()
        if data_json.get("rc", 0) != 0:
            return f"{trade_date}: 东财日期核验请求未成功，已跳过"
        data = data_json.get("data")
        if not data:
            return f"{trade_date}: 东财涨停池暂无该日数据"
        qdate = str(data.get("qdate") or "")
        if not qdate:
            return f"{trade_date}: 东财涨停池未返回行情日期，已跳过"
        if qdate != trade_date:
            if len(qdate) != 8 or not qdate.isascii() or not qdate.isdigit():
                return f"{trade_date}: 东财行情日期无效，已跳过"
            return datetime.strptime(qdate, "%Y%m%d").date()
    except Exception:
        return f"{trade_date}: 无法核对东财涨停池行情日期，已跳过"
    return None


def fetch_index_series(
    start_date: str,
    end_date: str,
    bypass_proxy: bool = False,
) -> dict[str, dict[str, float | str | None]]:
    """Fetch Shanghai + Shenzhen daily index close/pct/total_amount keyed by YYYYMMDD.

    Uses Tencent (`index_zh_daily_tx`) as primary source to avoid Eastmoney push2 rate limits,
    falling back to Sina (`index_zh_daily_sina`) if needed.
    """
    padded_start = (datetime.strptime(start_date, "%Y%m%d") - timedelta(days=15)).strftime("%Y%m%d")

    sh_raw, _, sh_failed = _retry_call(
        ak.index_zh_daily_tx,
        "腾讯上证指数",
        bypass_proxy=bypass_proxy, symbol="sh000001", start_date=padded_start, end_date=end_date,
    )
    sz_raw, _, _ = _retry_call(
        ak.index_zh_daily_tx,
        "腾讯深证成指",
        bypass_proxy=bypass_proxy, symbol="sz399001", start_date=padded_start, end_date=end_date,
    )

    if sh_raw.empty or sh_failed:
        sh_raw, _, _ = _retry_call(
            ak.index_zh_daily_sina,
            "新浪上证指数",
            bypass_proxy=bypass_proxy, symbol="sh000001",
        )
        if sz_raw.empty:
            sz_raw, _, _ = _retry_call(
                ak.index_zh_daily_sina,
                "新浪深证成指",
                bypass_proxy=bypass_proxy, symbol="sz399001",
            )

    if sh_raw.empty:
        return {}

    sh = sh_raw.copy()
    sh["trade_date"] = pd.to_datetime(sh["date"]).dt.strftime("%Y%m%d")
    sh = sh.sort_values("trade_date").drop_duplicates("trade_date")
    sh["previous_trade_date"] = sh["trade_date"].shift()
    sh["close"] = pd.to_numeric(sh["close"], errors="coerce")
    sh["pct_chg"] = sh["close"].pct_change() * 100.0

    sz_amount_map: dict[str, float] = {}
    if not sz_raw.empty and "amount" in sz_raw.columns:
        sz = sz_raw.copy()
        sz["trade_date"] = pd.to_datetime(sz["date"]).dt.strftime("%Y%m%d")
        sz_amount_map = dict(zip(sz["trade_date"], pd.to_numeric(sz["amount"], errors="coerce").fillna(0.0)))

    result: dict[str, dict[str, float | str | None]] = {}
    for _, row in sh.iterrows():
        td = row["trade_date"]
        if td < start_date or td > end_date:
            continue
        sh_amt = float(row["amount"]) if ("amount" in sh.columns and pd.notna(row["amount"])) else 0.0
        sz_amt = float(sz_amount_map.get(td, 0.0))
        total_amt = (sh_amt + sz_amt) if (sh_amt > 0 or sz_amt > 0) else None
        result[td] = {
            "previous_trade_date": row["previous_trade_date"] if pd.notna(row["previous_trade_date"]) else None,
            "sh_index_close": float(row["close"]) if pd.notna(row["close"]) else None,
            "sh_index_pct": round(float(row["pct_chg"]), 2) if pd.notna(row["pct_chg"]) else None,
            "total_amount": total_amt,
        }
    return result


def _check_receipt(day, name, payload):
    """A successful one-row probe does not authorize mismatched or truncated data."""
    data = payload.get("data")
    if payload.get("rc", 0) != 0:
        raise EvidenceGap("行情源请求未成功")
    if "data" in payload and data is None and name == "dt_pool" and payload.get("rc") == 0:
        return  # AKShare's documented empty-DT case
    if not isinstance(data, dict) or str(data.get("qdate")) != day:
        raise EvidenceGap("明细回执日期与请求不符")
    rows = data.get("pool")
    if (not isinstance(rows, list) or type(data.get("tc")) is not int or data["tc"] != len(rows)
            or len({row.get("c") for row in rows}) != len(rows)):
        raise EvidenceGap("池内代码或分页数量不完整")


def fetch_day_pools(
    trade_date: str,
    bypass_proxy: bool = False,
    *,
    backfill: HistoricalPools | None = None,
) -> tuple[dict[str, pd.DataFrame], list[str], bool]:
    """Fetch four pools. Only a missing historical day can use independent proof."""
    readers = (
        ("zt_pool", "涨停股池", ak.stock_zt_pool_em, normalize_zt_pool),
        ("prev_zt_pool", "昨日涨停", ak.stock_zt_pool_previous_em, normalize_prev_zt_pool),
        ("zb_pool", "炸板股池", ak.stock_zt_pool_zbgc_em, normalize_zb_pool),
        ("dt_pool", "跌停股池", ak.stock_zt_pool_dtgc_em, normalize_dt_pool),
    )
    frames = {name: pd.DataFrame() for name, *_ in readers}
    warnings = []
    stamp = _verify_eastmoney_qdate(trade_date, bypass_proxy=bypass_proxy)
    rescue = isinstance(stamp, date)
    if rescue:
        reported = stamp.strftime("%Y%m%d")
        if not backfill or backfill.day != trade_date or not backfill.eligible(reported):
            return frames, [f"{trade_date}: 东财接口返回的是 {reported} 的数据，无法独立核实，已跳过"], True
    elif stamp:
        return frames, [stamp], True

    for i, (name, label, reader, normalize) in enumerate(readers):
        if i:
            time.sleep(0.2)
        observer = partial(backfill.observe, name) if rescue else partial(_check_receipt, trade_date, name)
        raw, err, failed = _retry_call(
            reader, f"{trade_date} {label}", bypass_proxy=bypass_proxy,
            allow_empty_dt=name == "dt_pool" and not rescue, date=trade_date, observe=observer,
        )
        if err or failed:
            return frames, [err or f"{trade_date}: {label}获取失败"], True
        try:
            frames[name] = normalize(raw)
        except (TypeError, KeyError, ValueError):
            return frames, [f"{trade_date}: {label}字段不完整，已跳过"], True

    pool = frames["zt_pool"]
    if rescue:
        try:
            suspended = backfill.verify(frames, bypass_proxy)
            reasons = fetch_review(trade_date, pool, bypass_proxy=bypass_proxy, suspended=suspended)
        except EvidenceGap as exc:
            return frames, [f"{trade_date}: 历史池待核，{exc}"], True
        except Exception:
            return frames, [f"{trade_date}: 历史池日线或独立盘后页核验失败，已跳过"], True
        pool.loc[pool["code"].isin(suspended), "daily_attribution"] = ""
        backfill.verified = True
        warnings.append(f"{trade_date}: 回执日期为 {reported}，历史四池已按日线和盘后页独立核对")
    elif not pool.empty and pool["daily_attribution"].eq("").any():
        try:
            reasons = fetch_review(trade_date, pool, bypass_proxy=bypass_proxy)
        except (requests.RequestException, ValueError, OSError):
            reasons = {}
    else:
        return frames, warnings, False

    pool["post_close_reason"] = pool["code"].map(reasons).fillna("")
    missing = int((pool["daily_attribution"].eq("") & pool["post_close_reason"].eq("")).sum())
    if missing:
        warnings.append(f"{trade_date}: {missing} 只涨停股缺可核当日归因，保留行情")
    return frames, warnings, False
