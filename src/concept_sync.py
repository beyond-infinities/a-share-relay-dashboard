"""Resumable Eastmoney concept constituent syncer with noise filtering and DuckDB daily aggregation."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from datetime import datetime, timedelta
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import akshare as ak
import pandas as pd

from src.common.http_client import DEFAULT_BROWSER_HEADERS, http_session, request_failure
from src.common.stock_codes import to_em_secucode as _to_em_secucode
from src.config import get_default_bypass_proxy
from src.storage import availability
from src.storage.derived_state import concept_window, derived_transaction
from src.fetcher import _proxy_context
from src.history_store import (
    DEFAULT_HISTORY_DB_PATH,
    get_history_connection,
    init_history_db,
    load_f10_tagged_codes,
    upsert_concept_members,
    upsert_f10_stock_concepts,
)

# Non-theme style/index/financing labels that pollute concept rankings
NOISE_CONCEPT_KEYWORDS: tuple[str, ...] = (
    "融资融券",
    "深股通",
    "沪股通",
    "转融券",
    "标普",
    "富时",
    "MSCI",
    "昨日",
    "百元股",
    "高股息",
    "破净",
    "预盈",
    "预亏",
    "机构重仓",
    "基金重仓",
    "QFII",
    "证金",
    "汇金",
    "股权激励",
    "微盘股",
    "低价股",
    "ST股",
    "AB股",
    "AH股",
    "B股",
    "可转债",
    "含可转债",
    "定增",
    "解禁",
    "注册制",
    "标准普尔",
    "富时罗素",
    "HS300",
    "上证",
    "深证",
    "中证",
    "创业板综",
    "沪深300",
    "深成500",
    "中盘",
    "大盘",
    "小盘",
    "百亿",
    "千亿",
    "参股",
    "次新股",
    "送转",
    "高送转",
    "分红",
    "回购",
    "举牌",
    "股权转让",
    "壳资源",
    "摘帽",
    "重组",
    "拟减持",
    "超跌",
    "连板",
    "首板",
    "涨停",
    "跌停",
    "龙虎榜",
    "活跃股",
    "人气",
    "茅指数",
    "宁组合",
    "板块",
    "最近多板",
    "热股",
    "高换手",
    "高振幅",
    "百日新高",
    "近期新高",
    "首亏",
    "续亏",
    "减仓",
    "增仓",
    "重仓",
    "信托",
    "社保",
    "养老金",
    "北向",
    "陆股通",
    "创业板指",
    "科创50",
    "中报",
    "年报",
    "季报",
    "业绩",
    "破发",
    "高市盈",
    "低市盈",
    "高市净",
    "股权分散",
    "整体上市",
    "分拆上市",
    "含H股",
    "含B股",
    "昨日涨停",
    "昨日连板",
    "昨日触板",
    "内贸流通",
    "专精特新",
)


@dataclass
class ConceptSyncReport:
    total_boards: int = 0
    synced_boards: int = 0
    skipped_noise: int = 0
    skipped_cached: int = 0
    total_links: int = 0
    rebuilt_rows: int = 0
    errors: list[str] = field(default_factory=list)


def is_noise_concept_name(name: str) -> bool:
    """Return True if concept name is a broad style/index/financing tag rather than a trading theme."""
    text = str(name or "").strip()
    if not text:
        return True
    return any(kw in text for kw in NOISE_CONCEPT_KEYWORDS)


def rebuild_concept_daily(
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    min_members: int = 5,
    max_members: int = 250,
    incremental_days: int | None = None,
    *,
    reuse_verified: bool = False,
    disable_legacy: bool = False,
) -> int:
    """Recompute daily concept strength, 20cm+10cm resonance, and ranks across DuckDB history.

    When `incremental_days` is provided and `concept_daily` already has rows, refreshes only the
    recent `incremental_days + 30` trading days for sub-second updates.
    """
    init_history_db(db_path)
    with derived_transaction(db_path) as conn:
        # Mark overly broad/tiny boards as noise automatically (preserve CUSTOM_ curated themes if >= 2 stocks)
        conn.execute(
            """
            CREATE TEMP TABLE changed_boards AS
            SELECT concept_code, CASE
                WHEN ? AND starts_with(concept_code, 'gn_') THEN 1
                WHEN concept_code LIKE 'CUSTOM_%' THEN CASE WHEN member_count >= 2 THEN 0 ELSE 1 END
                WHEN is_noise = 1 THEN 1
                WHEN member_count < ? OR member_count > ? THEN 1
                ELSE 0
            END AS next_noise FROM concept_meta WHERE next_noise != is_noise
            """,
            [bool(disable_legacy), int(min_members), int(max_members)],
        )
        if conn.execute("SELECT 1 FROM changed_boards LIMIT 1").fetchall():
            availability.start_tracking(conn)
            conn.execute("""UPDATE concept_meta m SET is_noise=b.next_noise FROM changed_boards b
                            WHERE m.concept_code=b.concept_code""")
            availability.record_themes(conn, "theme_rules")
        availability.install_views(conn)

        cutoff_date: str | None = None
        if incremental_days is not None and int(incremental_days) > 0:
            existing_cd = conn.execute("SELECT COUNT(*) FROM concept_daily").fetchone()[0]
            if existing_cd and int(existing_cd) > 0:
                d_rows = conn.execute(
                    "SELECT DISTINCT trade_date FROM daily_bars ORDER BY trade_date DESC LIMIT ?",
                    [int(incremental_days) + 30],
                ).fetchall()
                if d_rows:
                    cutoff_date = str(d_rows[-1][0])

        window = concept_window(cutoff_date or "", min_members, max_members)
        inputs = window.inputs(conn)
        if reuse_verified and window.matches(conn, inputs):
            return conn.execute("SELECT count(*) FROM concept_daily").fetchone()[0]

        if cutoff_date:
            conn.execute("DELETE FROM concept_daily WHERE trade_date >= ?", [cutoff_date])
            date_filter_sql = "AND b.trade_date >= ?"
            sql_params: list = [cutoff_date]
        else:
            conn.execute("DELETE FROM concept_daily")
            date_filter_sql = ""
            sql_params = []

        _insert_concept_days(conn, date_filter_sql, sql_params)
        window.remember(conn, inputs)
        cnt = conn.execute("SELECT COUNT(*) FROM concept_daily").fetchone()[0]
    return int(cnt or 0)


def backfill_concept_daily(db_path: Path | str, days: list[str]) -> list[str]:
    """Populate blank dates from their dated membership, without changing any theme rules."""
    if not days:
        return []
    with derived_transaction(db_path) as conn:
        availability.install_views(conn)
        existing = {d for d, in conn.execute(
            "SELECT DISTINCT trade_date FROM concept_daily WHERE trade_date IN (SELECT unnest(?))",
            [days]).fetchall()}
        missing = sorted(set(days) - existing)
        if not missing:
            return []
        _insert_concept_days(conn, "AND b.trade_date IN (SELECT unnest(?))", [missing])
        written = [d for d, in conn.execute(
            "SELECT DISTINCT trade_date FROM concept_daily WHERE trade_date IN (SELECT unnest(?)) ORDER BY 1",
            [missing]).fetchall()]
        if written:
            conn.execute("DELETE FROM derived_refresh_state WHERE stage='concepts'")
        return written


def _insert_concept_days(conn, date_filter_sql, sql_params):
    conn.execute(
            f"""
            INSERT INTO concept_daily (
                trade_date, concept_code, concept_name, member_count,
                zt_count, zt_20cm_count, zt_10cm_count, has_resonance,
                lianban_count, max_height, zb_count, zb_rate,
                avg_pct, up_ratio, total_amount, rank_by_zt
            )
            WITH agg AS (
                SELECT
                    b.trade_date,
                    cm.concept_code,
                    cm.concept_name,
                    cm.member_count,
                    SUM(b.is_zt) AS zt_count,
                    SUM(CASE WHEN b.is_zt = 1 AND sm.board IN ('CHINEXT', 'STAR') THEN 1 ELSE 0 END) AS zt_20cm_count,
                    SUM(CASE WHEN b.is_zt = 1 AND sm.board = 'MAIN' THEN 1 ELSE 0 END) AS zt_10cm_count,
                    SUM(CASE WHEN b.lianban_count >= 2 THEN 1 ELSE 0 END) AS lianban_count,
                    MAX(b.lianban_count) AS max_height,
                    SUM(b.touched_zt) AS zb_count,
                    ROUND(CAST(AVG(CAST(b.pct_chg AS DECIMAL(18,10))) AS DECIMAL(24,12)), 2) AS avg_pct,
                    ROUND(AVG(CASE WHEN b.pct_chg > 0 THEN 1.0 ELSE 0.0 END), 3) AS up_ratio,
                    ROUND(SUM(CAST(COALESCE(b.amount, 0.0) AS DECIMAL(24,6))), 2) AS total_amount
                FROM daily_bars b
                INNER JOIN dated_members cm ON b.code = cm.code
                    AND b.trade_date >= cm.valid_from AND b.trade_date < cm.valid_to
                LEFT JOIN dated_stocks sm ON b.code = sm.code
                    AND b.trade_date >= sm.valid_from AND b.trade_date < sm.valid_to
                WHERE b.tradestatus = 1 AND b.is_st = 0 {date_filter_sql}
                GROUP BY b.trade_date, cm.concept_code, cm.concept_name, cm.member_count
            ),
            scored AS (
                SELECT
                    *,
                    CASE WHEN zt_20cm_count >= 1 AND zt_10cm_count >= 1 THEN 1 ELSE 0 END AS has_resonance,
                    CASE WHEN (zt_count + zb_count) > 0
                         THEN ROUND(zb_count * 100.0 / (zt_count + zb_count), 1)
                         ELSE 0.0 END AS zb_rate,
                    ROW_NUMBER() OVER (
                        PARTITION BY trade_date
                        ORDER BY zt_count DESC, has_resonance DESC, lianban_count DESC, avg_pct DESC, concept_code ASC
                    ) AS rank_by_zt
                FROM agg
            )
            SELECT
                trade_date, concept_code, concept_name, member_count,
                zt_count, zt_20cm_count, zt_10cm_count, has_resonance,
                lianban_count, max_height, zb_count, zb_rate,
                avg_pct, up_ratio, total_amount, rank_by_zt
            FROM scored
            """,
            sql_params,
        )


def sync_eastmoney_concepts(
    *,
    force: bool = False,
    bypass_proxy: bool = True,
    sleep_sec: float = 0.25,
    max_members: int = 250,
    min_members: int = 5,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> ConceptSyncReport:
    """Fetch Eastmoney concept boards & constituents into DuckDB (resumable), then rebuild concept_daily."""
    init_history_db(db_path)
    report = ConceptSyncReport()

    with _proxy_context(bypass_proxy):
        boards_df = ak.stock_board_concept_name_em()

    if boards_df.empty:
        raise RuntimeError("未能获取东方财富概念板块列表")

    with get_history_connection(db_path, read_only=True) as conn:
        cached_codes = (
            set()
            if force
            else {str(r[0]) for r in conn.execute("SELECT concept_code FROM concept_meta").fetchall()}
        )

    report.total_boards = len(boards_df)
    for idx, row in enumerate(boards_df.itertuples(index=False), start=1):
        c_name = str(getattr(row, "板块名称", "")).strip()
        c_code = str(getattr(row, "板块代码", "")).strip()
        if not c_code or not c_name:
            continue

        if is_noise_concept_name(c_name):
            upsert_concept_members(c_code, c_name, [], is_noise=1, db_path=db_path)
            report.skipped_noise += 1
            continue

        if c_code in cached_codes:
            report.skipped_cached += 1
            if progress_cb and (idx % 20 == 0 or idx == report.total_boards):
                progress_cb(idx, report.total_boards, f"跳过已缓存 {c_name}")
            continue

        if progress_cb:
            progress_cb(idx, report.total_boards, f"同步概念 {c_name} ({c_code})")

        cons_df = pd.DataFrame()
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                with _proxy_context(bypass_proxy):
                    cons_df = ak.stock_board_concept_cons_em(symbol=c_code)
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                time.sleep(1.5 * (attempt + 1))

        if last_err is not None:
            report.errors.append(f"{c_name}({c_code}): {last_err}")
            # Pause slightly longer on rate-limit error
            if "RateLimit" in str(last_err) or "限流" in str(last_err):
                time.sleep(5.0)
            continue

        member_codes = (
            cons_df["代码"].astype(str).str.zfill(6).tolist()
            if (not cons_df.empty and "代码" in cons_df.columns)
            else []
        )
        too_broad_or_tiny = 1 if (len(member_codes) < min_members or len(member_codes) > max_members) else 0
        written = upsert_concept_members(
            c_code, c_name, member_codes, is_noise=too_broad_or_tiny, db_path=db_path
        )
        report.synced_boards += 1
        report.total_links += written
        if sleep_sec > 0:
            time.sleep(sleep_sec)

    report.rebuilt_rows = rebuild_concept_daily(
        db_path=db_path, min_members=min_members, max_members=max_members
    )
    return report


def sync_sina_concepts(
    *,
    force: bool = False,
    bypass_proxy: bool = True,
    sleep_sec: float = 0.15,
    max_members: int = 250,
    min_members: int = 5,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> ConceptSyncReport:
    """Fetch Sina Finance concept boards & constituents into DuckDB (resumable, no Eastmoney push2 ban)."""
    init_history_db(db_path)
    report = ConceptSyncReport()

    with _proxy_context(bypass_proxy):
        boards_df = ak.stock_sector_spot(indicator="概念")

    if boards_df.empty:
        raise RuntimeError("未能获取新浪概念板块列表")

    with get_history_connection(db_path, read_only=True) as conn:
        cached_codes = (
            set()
            if force
            else {str(r[0]) for r in conn.execute("SELECT concept_code FROM concept_meta").fetchall()}
        )

    report.total_boards = len(boards_df)
    for idx, row in enumerate(boards_df.itertuples(index=False), start=1):
        c_code = str(getattr(row, "label", "")).strip()
        c_name = str(getattr(row, "板块", "")).strip()
        est_cnt = int(getattr(row, "公司家数", 0) or 0)
        if not c_code or not c_name:
            continue

        if is_noise_concept_name(c_name) or est_cnt < min_members or est_cnt > max_members:
            upsert_concept_members(c_code, c_name, [], is_noise=1, db_path=db_path)
            report.skipped_noise += 1
            continue

        if c_code in cached_codes:
            report.skipped_cached += 1
            if progress_cb and (idx % 20 == 0 or idx == report.total_boards):
                progress_cb(idx, report.total_boards, f"跳过已缓存 {c_name}")
            continue

        if progress_cb:
            progress_cb(idx, report.total_boards, f"同步新浪概念 {c_name} ({c_code}, ~{est_cnt}只)")

        cons_df = pd.DataFrame()
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                with _proxy_context(bypass_proxy):
                    cons_df = ak.stock_sector_detail(sector=c_code)
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                time.sleep(1.0 * (attempt + 1))

        if last_err is not None:
            report.errors.append(f"{c_name}({c_code}): {last_err}")
            continue

        member_codes = (
            cons_df["code"].astype(str).str.zfill(6).tolist()
            if (not cons_df.empty and "code" in cons_df.columns)
            else []
        )
        too_broad_or_tiny = 1 if (len(member_codes) < min_members or len(member_codes) > max_members) else 0
        written = upsert_concept_members(
            c_code, c_name, member_codes, is_noise=too_broad_or_tiny, db_path=db_path
        )
        report.synced_boards += 1
        report.total_links += written
        if sleep_sec > 0:
            time.sleep(sleep_sec)

    report.rebuilt_rows = rebuild_concept_daily(
        db_path=db_path, min_members=min_members, max_members=max_members
    )
    return report


def _fetch_one_stock_f10_concepts(code: str, bypass_proxy: bool = True) -> tuple[str, list[tuple[str, str]], str | None]:
    """Fetch Eastmoney F10 CoreConception ssbk tags for one stock (uses emweb, NOT push2, thread-safe)."""
    url = "https://emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax"
    em_code = _to_em_secucode(code)
    last_err: Exception | None = None
    with http_session(bypass_proxy=bypass_proxy, headers=DEFAULT_BROWSER_HEADERS) as sess:
        for attempt in range(3):
            try:
                resp = sess.get(url, params={"code": em_code}, timeout=10)
                if resp.status_code != 200:
                    resp.raise_for_status()
                    raise RuntimeError("F10 回执异常")
                payload = resp.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("ssbk"), list):
                    raise ValueError("F10 板块列表缺失")
                boards: list[tuple[str, str]] = []
                for item in payload["ssbk"]:
                    if not isinstance(item, dict) or "IS_PRECISE" not in item:
                        raise ValueError("F10 板块类型缺失")
                    b_code = item.get("BOARD_CODE")
                    b_name = item.get("BOARD_NAME")
                    if not all(isinstance(v, str) and v.strip() for v in (b_code, b_name)):
                        raise ValueError("F10 板块信息缺失")
                    b_code, b_name = b_code.strip(), b_name.strip()
                    # Validate the row before filtering non-theme and style tags.
                    if item["IS_PRECISE"] is None:
                        continue
                    if str(item["IS_PRECISE"]) not in ("0", "1"):
                        raise ValueError("F10 板块类型异常")
                    if is_noise_concept_name(b_name):
                        continue
                    boards.append((b_code, b_name))
                return str(code).zfill(6), boards, None
            except Exception as exc:
                last_err = exc
                time.sleep(0.5 * (attempt + 1))
    return str(code).zfill(6), [], f"{em_code}: {request_failure(last_err)}"


def sync_f10_incremental_concepts(
    *,
    lookback_days: int = 90,
    codes: list[str] | None = None,
    force: bool = False,
    bypass_proxy: bool = True,
    max_workers: int = 6,
    min_members: int = 4,
    max_members: int = 250,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> ConceptSyncReport:
    """Incrementally tag active limit-up stocks via Eastmoney F10 CoreConception (zero push2 rate limit)."""
    init_history_db(db_path)
    report = ConceptSyncReport()

    if codes is not None:
        target_codes = sorted({str(c).zfill(6) for c in codes if c})
    else:
        with get_history_connection(db_path, read_only=True) as conn:
            max_td = conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()[0]
            if not max_td:
                return report
            cutoff = (datetime.strptime(str(max_td), "%Y%m%d") - timedelta(days=int(lookback_days))).strftime("%Y%m%d")
            zt_rows = conn.execute(
                "SELECT DISTINCT code FROM daily_bars WHERE is_zt = 1 AND is_st = 0 AND trade_date >= ?",
                [cutoff],
            ).fetchall()
            custom_rows = conn.execute(
                "SELECT DISTINCT code FROM stock_concepts WHERE concept_code LIKE 'CUSTOM_%'"
            ).fetchall()
        target_codes = sorted({str(r[0]).zfill(6) for r in zt_rows} | {str(r[0]).zfill(6) for r in custom_rows})

    tagged = set() if force else load_f10_tagged_codes(db_path=db_path)
    pending = [c for c in target_codes if c not in tagged]
    report.total_boards = len(target_codes)
    report.skipped_cached = len(target_codes) - len(pending)

    batch_map: dict[str, list[tuple[str, str]]] = {}
    done_cnt = 0
    if pending:
        with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
            futs = {pool.submit(copy_context().run, _fetch_one_stock_f10_concepts, c, bypass_proxy): c for c in pending}
            for fut in as_completed(futs):
                code, boards, err = fut.result()
                done_cnt += 1
                if err:
                    report.errors.append(err)
                else:
                    batch_map[code] = boards
                    report.synced_boards += 1
                if progress_cb and (done_cnt % 50 == 0 or done_cnt == len(pending)):
                    progress_cb(done_cnt, len(pending), f"已增量打标 {done_cnt}/{len(pending)} 只活跃股")
                if len(batch_map) >= 100:
                    report.total_links += upsert_f10_stock_concepts(
                        batch_map, db_path=db_path, member_limits=(min_members, max_members))
                    batch_map.clear()

        if batch_map:
            report.total_links += upsert_f10_stock_concepts(
                batch_map, db_path=db_path, member_limits=(min_members, max_members))

    if report.errors:
        # Valid batches can resume from their checkpoints. Do not publish a
        # mixed-generation concept table until all remaining reads succeed.
        return report
    report.rebuilt_rows = rebuild_concept_daily(
        db_path=db_path, min_members=min_members, max_members=max_members,
        reuse_verified=not force, disable_legacy=True,
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="增量同步股票现代概念标签并重建概念热度与龙头波段")
    parser.add_argument(
        "--source",
        choices=("f10", "sina", "em"),
        default="f10",
        help="概念数据源（默认 f10 东财核心题材增量打标，含华为昇腾/算力/低空经济且不触发 push2 限流）",
    )
    parser.add_argument("--days", type=int, default=90, help="f10 模式下扫描最近多少自然日内涨停过的活跃股（默认 90 天）")
    parser.add_argument("--workers", type=int, default=6, help="f10 模式并发线程数（默认 6）")
    parser.add_argument("--force", action="store_true", help="忽略缓存强制重新拉取")
    parser.add_argument("--rebuild-only", action="store_true", help="仅基于本地概念映射重算每日概念热度与龙头波段")
    proxy_group = parser.add_mutually_exclusive_group()
    proxy_group.add_argument("--use-proxy", action="store_true", help="走系统代理（覆盖 config.local.toml 默认值）")
    proxy_group.add_argument("--bypass-proxy", action="store_true", help="强制直连绕过系统代理（覆盖 config.local.toml 默认值）")
    parser.add_argument("--sleep", type=float, default=0.15, help="sina/em 模式请求间隔秒数")
    args = parser.parse_args()

    if args.use_proxy:
        effective_bypass_proxy = False
    elif args.bypass_proxy:
        effective_bypass_proxy = True
    else:
        effective_bypass_proxy = get_default_bypass_proxy()

    if args.rebuild_only:
        rows = rebuild_concept_daily()
        print(f"已重建 concept_daily: {rows:,} 条。")
    else:
        def _cb(idx: int, total: int, msg: str) -> None:
            print(f"[{idx}/{total}] {msg}", flush=True)

        if args.source == "f10":
            rep = sync_f10_incremental_concepts(
                lookback_days=args.days,
                force=args.force,
                bypass_proxy=effective_bypass_proxy,
                max_workers=args.workers,
                progress_cb=_cb,
            )
        elif args.source == "em":
            rep = sync_eastmoney_concepts(
                force=args.force,
                bypass_proxy=effective_bypass_proxy,
                sleep_sec=max(args.sleep, 0.35),
                progress_cb=_cb,
            )
        else:
            rep = sync_sina_concepts(
                force=args.force,
                bypass_proxy=effective_bypass_proxy,
                sleep_sec=args.sleep,
                progress_cb=_cb,
            )
        if args.source == "f10" and rep.errors:
            print(f"F10 同步未完成，{len(rep.errors)} 只查询失败，已保留成功批次，未重算波段。")
            raise SystemExit(1)
        print(
            f"概念同步完成({args.source}): 目标数 {rep.total_boards} | 新同步 {rep.synced_boards} | 缓存跳过 {rep.skipped_cached} | "
            f"噪点过滤 {rep.skipped_noise} | 成分关联 {rep.total_links:,} | concept_daily {rep.rebuilt_rows:,} | 错误 {len(rep.errors)}"
        )
        if rep.errors:
            print("前 5 条错误:", rep.errors[:5])

    from src.theme_engine import build_theme_waves_and_dragons

    w_cnt, d_cnt = build_theme_waves_and_dragons()
    print(f"已重建主线题材波段: {w_cnt} 个波段 | 剪枝核心龙头候选记录: {d_cnt:,} 条。")


if __name__ == "__main__":
    main()
