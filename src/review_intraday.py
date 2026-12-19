"""Post-close one-minute review. Public CLI and local format in DATA_CONTRACTS §3.4."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

import duckdb
import requests

from src.common.stock_codes import get_benchmark_for_code, to_tx_symbol
from src.config import LocalConfig, load_local_config
from src.history_store import get_history_connection
from src.job_logger import record_standalone_job_log


_URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
_SOURCE = "sina_1m"
_FIELDS = ("open", "high", "low", "close", "volume", "amount")
# Sina folds the opening auction into 09:31 and reports the closing auction at 15:00.
_ENDS = [f"{m // 60:02}:{m % 60:02}" for m in (
    *range(9 * 60 + 31, 11 * 60 + 31), *range(13 * 60 + 1, 14 * 60 + 58), 15 * 60,
)]


class _Unavailable(Exception):
    """Only public, fixed error categories may reach output or job logs."""


def _daily(path: Path, date: str, codes: list[str]) -> dict:
    if not path.is_file():
        return {}
    with get_history_connection(path, read_only=True) as conn:
        rows = conn.execute(
            "SELECT code, open, high, low, close FROM daily_bars "
            "WHERE trade_date = ? AND tradestatus = 1 AND isfinite(volume) AND volume > 0 "
            "AND code IN (SELECT unnest(?))",
            [date, codes],
        ).fetchall()
    return {code: ohlc for code, *ohlc in rows if all(x and x > 0 and math.isfinite(x) for x in ohlc)}


def _validate(bars: list, daily: list) -> None:
    if not isinstance(bars, list) or len(bars) != len(_ENDS):
        raise _Unavailable("incomplete")
    for end, row in zip(_ENDS, bars):
        if not isinstance(row, list) or len(row) != 7 or row[0] != end:
            raise _Unavailable("bad_timeline")
        if any(type(x) not in (int, float) or not math.isfinite(x) for x in row[1:]):
            raise _Unavailable("bad_values")
        _, o, h, low, c, vol, amount = row
        if not (0 < low <= o <= h and low <= c <= h and vol >= 0 and amount >= 0):
            raise _Unavailable("bad_values")
        if bool(vol) != bool(amount) or (vol and not low <= round(amount / vol, 2) <= h):
            raise _Unavailable("bad_turnover")
    if [bars[0][1], max(b[2] for b in bars), min(b[3] for b in bars), bars[-1][4]] != daily:
        raise _Unavailable("daily_mismatch")
    if not all(0 < sum(b[i] for b in bars) < math.inf for i in (5, 6)):
        raise _Unavailable("bad_turnover")


def _fetch(session: requests.Session, code: str, date: str, daily: list) -> list:
    response = session.get(
        _URL, params=dict(symbol=to_tx_symbol(code), scale=1, ma="no", datalen=1200),
        timeout=(5, 10),
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, list):
        raise _Unavailable("bad_response")
    prefix = f"{date[:4]}-{date[4:6]}-{date[6:]} "
    bars = []
    for row in data:
        if not isinstance(row, dict) or not isinstance(row.get("day"), str):
            raise _Unavailable("bad_response")
        if not row["day"].startswith(prefix):
            continue
        stamp = row["day"][len(prefix):]
        if not re.fullmatch(r"[0-9]{2}:[0-9]{2}:00", stamp):
            raise _Unavailable("bad_timeline")
        if any(type(row.get(k)) not in (str, int, float) for k in _FIELDS):
            raise _Unavailable("bad_values")
        bars.append([stamp[:5], *(float(row[k]) for k in _FIELDS)])
    if not bars:
        raise _Unavailable("date_unavailable")
    _validate(bars, daily)
    return bars


def _cache_path(cfg: LocalConfig, date: str, code: str) -> Path:
    root = cfg.data_dir
    path = root / "review_intraday" / date / f"{code}.json"
    if root.as_posix().startswith("//"):
        raise _Unavailable("unsafe_path")
    for entry in (root, path.parent.parent, path.parent, path):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            break
        expected = stat.S_ISREG if entry == path else stat.S_ISDIR
        if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise _Unavailable("unsafe_path")
    return path


DAILY_LIMIT = 10


def _reserve_code(cfg: LocalConfig, date: str, code: str, approved: bool) -> None:
    """Claim one durable slot before a network attempt. Never refund failed calls."""
    folder = cfg.data_dir / "review_intraday"
    folder.mkdir(parents=True, exist_ok=True)
    for slot in range(DAILY_LIMIT):
        marker = folder / f"{date}.slot-{slot:02d}"
        try:
            with marker.open("x", encoding="ascii") as stream:
                stream.write(code)
            return
        except FileExistsError:
            info = marker.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_size != 6
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise _Unavailable("quota_unavailable")
            existing = marker.read_bytes()
            if not re.fullmatch(rb"[0-9]{6}", existing):
                raise _Unavailable("quota_unavailable")
            if existing == code.encode("ascii"):
                return
    if not approved:
        raise _Unavailable("approval_required")


def _get_bars(session, cfg, code, date, daily, sync, attempts, approved=False):
    path = _cache_path(cfg, date, code)
    header = dict(schema_version=1, source=_SOURCE, trade_date=date, code=code)
    if path.exists():
        with path.open("rb") as stream:
            raw = stream.read(128 * 1024 + 1)
        if len(raw) > 128 * 1024:
            raise _Unavailable("invalid_cache")
        try:
            cache = json.loads(raw)
        except (ValueError, RecursionError):
            raise _Unavailable("invalid_cache") from None
        if (not isinstance(cache, dict) or type(cache.get("schema_version")) is not int
                or any(cache.get(k) != v for k, v in header.items())):
            raise _Unavailable("cache_mismatch")
        try:
            _validate(cache.get("bars"), daily)
            return "cached", cache["bars"]
        except _Unavailable:
            if not sync:
                raise
    elif not sync:
        raise _Unavailable("missing")

    _reserve_code(cfg, date, code, approved)
    attempts["attempted"] += 1
    bars = _fetch(session, code, date, daily)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(tmp.name)
    try:
        with tmp:
            tmp.write(json.dumps(dict(header, bars=bars), allow_nan=False).encode("utf-8"))
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    attempts["written"] += 1
    return "synced", bars


def _window(bars: list, at: str, last: int) -> list[dict]:
    volume = amount = 0.0
    visible = []
    for end, *values in bars:
        if end > at[:5]:
            break
        volume += values[4]
        amount += values[5]
        visible.append(dict(zip(_FIELDS, values), time=end, vwap=round(amount / volume, 4) if volume else None))
    return visible[-last:]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="盘后沪深 A 股 1 分钟复盘，默认只读，需同日未复权日线。",
        epilog=(
            "整批检查失败时仅报标准错误。通过后每个不同代码输出一行 JSON，缺库返回 no_daily。"
            "退出码 0 表示成功，1 表示整批、个股或日志失败，2 表示参数错误。已输出的成功行仍可用。"
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--date", required=True, metavar="YYYYMMDD")
    parser.add_argument("--codes", required=True, nargs="+", help="空格分隔的六位代码")
    parser.add_argument("--sync", action="store_true", help="联网补齐指定股日，完整缓存不重复下载")
    parser.add_argument("--approve-extra", nargs="+", default=[], help="仅本次已报备并获准的超额六位代码")
    parser.add_argument("--at", default="15:00", help="只显示截至 HH:MM 或 HH:MM:SS 已结束的分钟")
    parser.add_argument("--last", type=int, default=1, help="显示末 N 条，均价从当日首条起算")
    args = parser.parse_args(argv)
    now = datetime.now(timezone(timedelta(hours=8)))
    try:
        day = datetime.strptime(args.date, "%Y%m%d").date()
    except ValueError:
        parser.error("日期无效")
    if not re.fullmatch("[0-9]{8}", args.date) or day > now.date() or (day == now.date() and now.hour < 15):
        parser.error("仅支持已收盘日期 YYYYMMDD")
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?", args.at) or args.last < 1:
        parser.error("需有效的截止时间和正整数条数")
    codes = list(dict.fromkeys(args.codes))
    if not all(re.fullmatch("[0-9]{6}", c) and get_benchmark_for_code(c) for c in codes):
        parser.error("需要沪深 A 股六位代码")

    if args.approve_extra and (not args.sync or not set(args.approve_extra).issubset(codes)):
        parser.error("超额批准须绑定本次补取代码")
    return _run(args.date, codes, args.sync, set(args.approve_extra), args.at, args.last, now,
                lambda row: print(json.dumps(row, allow_nan=False)))


def sync_review_code(date: str, code: str, *, approved: bool = False, config: LocalConfig | None = None) -> str:
    """Manual single-code entry for the draft. Same validation, budget and logging as CLI."""
    now = datetime.now(timezone(timedelta(hours=8)))
    if not re.fullmatch(r"[0-9]{6}", code) or not get_benchmark_for_code(code) or not re.fullmatch(r"[0-9]{8}", date):
        return "invalid"
    try:
        day = datetime.strptime(date, "%Y%m%d").date()
    except ValueError:
        return "invalid"
    if day > now.date() or (day == now.date() and now.hour < 15):
        return "not_closed"
    rows = []
    failed = _run(date, [code], True, {code} if approved else set(), "15:00", 1, now, rows.append, config=config)
    if not rows or (failed and "bars" in rows[0]):
        return "batch_or_log_error"
    return rows[0]["status"]


def cached_evidence(cfg: LocalConfig, date: str, codes: list[str]) -> dict[str, dict]:
    """Check time grid, OHLC and turnover against this date's actual daily bars."""
    if not codes or not re.fullmatch(r"[0-9]{8}", date):
        return {}
    try:
        daily = _daily(cfg.history_db_path, date, codes)
    except (OSError, duckdb.Error):
        return {}
    evidence = {}
    for code in codes:
        if code not in daily or not re.fullmatch(r"[0-9]{6}", code):
            continue
        try:
            _, bars = _get_bars(None, cfg, code, date, daily[code], False, Counter())
        except (_Unavailable, OSError, ValueError, OverflowError, RecursionError):
            continue
        high = max(bars, key=lambda row: row[2])
        evidence[code] = {"high_time": high[0], "high": high[2], "close": bars[-1][4],
                          "vwap": _window(bars, "15:00", 1)[0]["vwap"]}
    return evidence


def _run(date, codes, sync, approved, at, last, now, emit, *, config=None) -> int:
    cfg = config or load_local_config()
    if sync:
        for blocked in cfg.forbidden_legacy_paths:
            forbidden = (cfg.repo_root / blocked).resolve()
            if any(p.resolve().is_relative_to(forbidden) for p in (
                cfg.data_dir / "review_intraday" / date, cfg.market_db_path, cfg.log_dir,
                *(cfg.data_dir / "review_intraday" / f"{date}.slot-{i:02d}" for i in range(DAILY_LIMIT)),
            )):
                print("写入位置与本机禁止回写目录冲突。", file=sys.stderr)
                return 1
    started = time.monotonic()
    try:
        daily = _daily(cfg.history_db_path, date, codes)
    except (OSError, duckdb.Error):
        print("日线库不可读，请在同步结束后重试。", file=sys.stderr)
        return 1
    attempts = Counter()
    errors = Counter()
    with requests.Session() as session:
        session.trust_env = not cfg.bypass_proxy
        for code in codes:
            result = dict(code=code, trade_date=date)
            try:
                if code not in daily:
                    raise _Unavailable("no_daily")
                status, bars = _get_bars(session, cfg, code, date, daily[code], sync, attempts, code in approved)
                result.update(status=status, bars=_window(bars, at, last))
            except _Unavailable as exc:
                result["status"] = str(exc)
            except requests.RequestException:
                result["status"] = "network_error"
            except (ValueError, OverflowError, RecursionError):
                result["status"] = "bad_values"
            except OSError:
                result["status"] = "file_error"
            if "bars" not in result:
                errors[result["status"]] += 1
            emit(result)

    if attempts:
        try:
            record_standalone_job_log(
                title="盘后复盘 1 分钟线", job_type="maintenance", trigger_source="review_intraday",
                status="failed" if errors else "completed", started_at=now.strftime("%Y-%m-%d %H:%M:%S"),
                elapsed_sec=time.monotonic() - started, params={"trade_date": date},
                step_metrics={"requested": len(codes), "attempted": attempts["attempted"],
                              "written": attempts["written"], "bars_written": attempts["written"] * len(_ENDS)},
                extra={"source": _SOURCE, "failures": dict(errors)}, errors=list(errors),
                db_path=cfg.market_db_path, log_dir=cfg.log_dir,
            )
        except Exception:
            print("任务日志写入失败，已保存的分时仍可读取。", file=sys.stderr)
            return 1
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
