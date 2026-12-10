"""Strictly read-only local database health diagnostics & regression fingerprint comparator.

Usage:
    python -m src.diagnostics
    python -m src.diagnostics --save-baseline path/to/baseline.json
    python -m src.diagnostics --compare path/to/baseline.json

Guarantees:
- Opens SQLite via `?mode=ro` URI and DuckDB via `read_only=True`.
- Makes ZERO database writes and ZERO external network requests.
- Masks machine-local absolute paths when printing summaries.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

import numpy as np
import pandas as pd

from src.analytics import compute_emotion_score_and_phase
from src.anomaly_monitor import compute_stock_anomaly_metrics, get_benchmark_for_code
from src.config import get_default_history_db_path, get_default_market_db_path
from src.history_store import get_history_connection
from src.kline_engine import compute_qfq_bars_and_mas
from src.migrations import get_duckdb_schema_status, get_sqlite_schema_status


@dataclass
class DiagnosticReport:
    """Structured read-only health & deterministic quantitative regression fingerprint."""

    generated_at: str = ""
    sqlite_schema: dict[str, Any] = field(default_factory=dict)
    duckdb_schema: dict[str, Any] = field(default_factory=dict)
    sqlite_counts: dict[str, int] = field(default_factory=dict)
    duckdb_counts: dict[str, int] = field(default_factory=dict)
    latest_eod: dict[str, Any] = field(default_factory=dict)
    kline_fingerprints: list[dict[str, Any]] = field(default_factory=list)
    anomaly_fingerprints: list[dict[str, Any]] = field(default_factory=list)
    dragon_fingerprint: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _open_sqlite_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def _safe_round(val: Any, ndigits: int = 4) -> float | None:
    if val is None or (isinstance(val, float) and not np.isfinite(val)):
        return None
    try:
        f = float(val)
        return round(f, ndigits) if np.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def collect_readonly_diagnostics(
    *,
    db_path: Path | str | None = None,
    history_db_path: Path | str | None = None,
    sample_codes: list[str] | None = None,
) -> DiagnosticReport:
    """Inspect local SQLite + DuckDB strictly read-only and compute quantitative fingerprints."""
    sql_path = Path(db_path) if db_path is not None else get_default_market_db_path()
    duck_path = Path(history_db_path) if history_db_path is not None else get_default_history_db_path()

    report = DiagnosticReport(generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    sql_st = get_sqlite_schema_status(sql_path)
    duck_st = get_duckdb_schema_status(duck_path)
    report.sqlite_schema = {
        "exists": sql_st.exists,
        "current_version": sql_st.current_version,
        "target_version": sql_st.target_version,
        "table_count": sql_st.table_count,
        "is_up_to_date": sql_st.is_up_to_date,
    }
    report.duckdb_schema = {
        "exists": duck_st.exists,
        "current_version": duck_st.current_version,
        "target_version": duck_st.target_version,
        "table_count": duck_st.table_count,
        "is_up_to_date": duck_st.is_up_to_date,
    }

    zt_sample_codes: list[str] = []

    # 1. Read-only SQLite audit
    if sql_path.exists():
        conn = _open_sqlite_ro(sql_path)
        try:
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            for tbl in sorted(tables):
                cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                report.sqlite_counts[tbl] = int(cnt)

            if "daily_summary" in tables:
                row = conn.execute(
                    "SELECT * FROM daily_summary ORDER BY trade_date DESC LIMIT 1"
                ).fetchone()
                if row is not None:
                    rdict = dict(row)
                    recalc_score, recalc_phase = compute_emotion_score_and_phase(rdict)
                    report.latest_eod = {
                        "trade_date": str(rdict["trade_date"]),
                        "zt_count": int(rdict.get("zt_count") or 0),
                        "lianban_count": int(rdict.get("lianban_count") or 0),
                        "dt_count": int(rdict.get("dt_count") or 0),
                        "max_height": int(rdict.get("max_height") or 0),
                        "stored_emotion_score": _safe_round(rdict.get("emotion_score"), 2),
                        "recalc_emotion_score": _safe_round(recalc_score, 2),
                        "recalc_emotion_phase": str(recalc_phase),
                    }
                    if "zt_pool" in tables:
                        zrows = conn.execute(
                            """
                            SELECT code FROM zt_pool
                            WHERE trade_date = ?
                            ORDER BY lianban_count DESC, code ASC
                            LIMIT 3
                            """,
                            (str(rdict["trade_date"]),),
                        ).fetchall()
                        zt_sample_codes = [str(z[0]).zfill(6) for z in zrows if z[0]]
        finally:
            conn.close()
    else:
        report.warnings.append("SQLite market.db 不存在")

    # 2. Read-only DuckDB audit
    if duck_path.exists():
        with get_history_connection(duck_path, read_only=True) as conn:
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
                ).fetchall()
            }
            for tbl in sorted(tables):
                cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                report.duckdb_counts[tbl] = int(cnt)

            # Determine deterministic sample stocks for K-line & anomaly verification
            chosen_codes: list[str] = []
            if sample_codes:
                chosen_codes = [str(c).strip().zfill(6) for c in sample_codes if str(c).strip()]
            else:
                if "daily_bars" in tables:
                    for c in zt_sample_codes:
                        if c not in chosen_codes:
                            chosen_codes.append(c)
                    if len(chosen_codes) < 2:
                        top_rows = conn.execute(
                            """
                            SELECT code, COUNT(*) AS cnt
                            FROM daily_bars
                            GROUP BY code
                            ORDER BY cnt DESC, code ASC
                            LIMIT 3
                            """
                        ).fetchall()
                        for r in top_rows:
                            c_s = str(r[0]).zfill(6)
                            if c_s not in chosen_codes:
                                chosen_codes.append(c_s)
                chosen_codes = chosen_codes[:3]

            # K-line QFQ + MA fingerprints
            if "daily_bars" in tables and chosen_codes:
                idx_map: dict[str, dict[str, float]] = {}
                if "index_daily_bars" in tables:
                    idx_df = conn.execute(
                        "SELECT index_code, trade_date, close FROM index_daily_bars ORDER BY index_code, trade_date"
                    ).df()
                    for idx_code, grp in idx_df.groupby("index_code"):
                        idx_map[str(idx_code)] = dict(
                            zip(grp["trade_date"].astype(str), grp["close"].astype(float))
                        )

                for code_s in chosen_codes:
                    raw_bars = conn.execute(
                        """
                        SELECT trade_date, open, high, low, close, preclose, volume, amount,
                               turnover, pct_chg, is_st, tradestatus, is_zt, is_dt, touched_zt, lianban_count
                        FROM daily_bars
                        WHERE code = ?
                        ORDER BY trade_date ASC
                        """,
                        [code_s],
                    ).df()
                    if raw_bars.empty:
                        continue
                    qfq = compute_qfq_bars_and_mas(raw_bars)
                    if qfq.empty:
                        continue
                    last = qfq.iloc[-1]
                    report.kline_fingerprints.append(
                        {
                            "code": code_s,
                            "bar_count": int(len(qfq)),
                            "min_date": str(qfq["trade_date"].iloc[0]),
                            "max_date": str(last["trade_date"]),
                            "qfq_close": _safe_round(last["qfq_close"], 4),
                            "MA3": _safe_round(last.get("MA3"), 2),
                            "MA5": _safe_round(last.get("MA5"), 2),
                            "MA7": _safe_round(last.get("MA7"), 2),
                            "MA20": _safe_round(last.get("MA20"), 2),
                            "MA30": _safe_round(last.get("MA30"), 2),
                            "MA250": _safe_round(last.get("MA250"), 2),
                        }
                    )

                    # Pure read-only anomaly calculation fingerprint on the same sample stock
                    bm = get_benchmark_for_code(code_s)
                    if bm is not None and bm[0] in idx_map:
                        bm_code, bm_name, lim_pct = bm
                        tail = qfq.tail(45).reset_index(drop=True)
                        tds = tail["trade_date"].astype(str).tolist()
                        bm_series = idx_map[bm_code]
                        idx_vals = np.array([bm_series.get(td, np.nan) for td in tds], dtype=float)
                        if np.isfinite(idx_vals[-1]):
                            m = compute_stock_anomaly_metrics(
                                dates=tds,
                                closes=tail["close"].to_numpy(dtype=float),
                                precloses=tail["preclose"].to_numpy(dtype=float),
                                pct_chgs=tail["pct_chg"].fillna(0.0).to_numpy(dtype=float),
                                index_closes=idx_vals,
                                limit_pct=lim_pct,
                            )
                            if m is not None:
                                report.anomaly_fingerprints.append(
                                    {
                                        "code": code_s,
                                        "benchmark": bm_code,
                                        "benchmark_name": bm_name,
                                        "as_of": tds[-1],
                                        "dev_10d": _safe_round(m["dev_10d"], 2),
                                        "dev_30d": _safe_round(m["dev_30d"], 2),
                                        "t1_price": _safe_round(m["t1_price"], 2),
                                        "t1_pct": _safe_round(m["t1_pct"], 2),
                                    }
                                )

            # Dragon waves fingerprint
            if "theme_waves" in tables:
                w_total = int(conn.execute("SELECT COUNT(*) FROM theme_waves").fetchone()[0])
                w_sus = int(conn.execute("SELECT COUNT(*) FROM theme_waves WHERE sustained_3d = 1").fetchone()[0])
                top_w = conn.execute(
                    """
                    SELECT wave_id, concept_name, launch_date, end_date, duration_days, peak_zt_count
                    FROM theme_waves
                    ORDER BY end_date DESC, peak_zt_count DESC, wave_id ASC
                    LIMIT 5
                    """
                ).fetchall()
                report.dragon_fingerprint = {
                    "wave_count": w_total,
                    "sustained_waves": w_sus,
                    "candidate_count": int(report.duckdb_counts.get("dragon_candidates", 0)),
                    "top_waves": [
                        {
                            "wave_id": str(r[0]),
                            "concept_name": str(r[1]),
                            "launch_date": str(r[2]),
                            "end_date": str(r[3]),
                            "duration_days": int(r[4]),
                            "peak_zt_count": int(r[5]),
                        }
                        for r in top_w
                    ],
                }
    else:
        report.warnings.append("DuckDB history.duckdb 不存在")

    return report


def compare_diagnostic_fingerprints(
    baseline: dict[str, Any],
    current: dict[str, Any],
    *,
    tol: float = 1e-6,
) -> list[str]:
    """Compare deterministic calculation fingerprints between two runs; empty list = 100% match."""
    diffs: list[str] = []

    def _cmp(path: str, a: Any, b: Any) -> None:
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
            if abs(float(a) - float(b)) > tol:
                diffs.append(f"{path}: baseline={a} != current={b}")
            return
        if isinstance(a, dict) and isinstance(b, dict):
            all_keys = sorted(set(a.keys()) | set(b.keys()))
            for k in all_keys:
                if k not in a:
                    diffs.append(f"{path}.{k}: missing in baseline (current={b[k]})")
                elif k not in b:
                    diffs.append(f"{path}.{k}: missing in current (baseline={a[k]})")
                else:
                    _cmp(f"{path}.{k}", a[k], b[k])
            return
        if isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                diffs.append(f"{path}: length baseline={len(a)} != current={len(b)}")
                return
            for i, (ai, bi) in enumerate(zip(a, b)):
                _cmp(f"{path}[{i}]", ai, bi)
            return
        if a != b:
            diffs.append(f"{path}: baseline={a!r} != current={b!r}")

    for section in ("latest_eod", "kline_fingerprints", "anomaly_fingerprints", "dragon_fingerprint"):
        _cmp(section, baseline.get(section), current.get(section))

    return diffs


def format_diagnostics_summary(report: DiagnosticReport) -> str:
    """Format a concise human-readable Chinese read-only diagnostic summary."""
    lines = [
        f"=== 本地双库只读体检报告 ({report.generated_at}) ===",
        (
            f"SQLite  : exists={report.sqlite_schema.get('exists')} | "
            f"schema=v{report.sqlite_schema.get('current_version')}/v{report.sqlite_schema.get('target_version')} | "
            f"tables={report.sqlite_schema.get('table_count')}"
        ),
        (
            f"DuckDB  : exists={report.duckdb_schema.get('exists')} | "
            f"schema=v{report.duckdb_schema.get('current_version')}/v{report.duckdb_schema.get('target_version')} | "
            f"tables={report.duckdb_schema.get('table_count')}"
        ),
    ]
    if report.latest_eod:
        e = report.latest_eod
        lines.append(
            f"最新盘后 : {e['trade_date']} | 涨停 {e['zt_count']} / 连板 {e['lianban_count']} / 最高板 {e['max_height']} | "
            f"情绪分 {e['recalc_emotion_score']} ({e['recalc_emotion_phase']})"
        )
    if report.kline_fingerprints:
        lines.append(f"K线指纹  : 抽检 {len(report.kline_fingerprints)} 只样本股")
        for k in report.kline_fingerprints:
            lines.append(
                f"  - {k['code']}: {k['bar_count']} 根 ({k['min_date']}~{k['max_date']}) | "
                f"前复权收={k['qfq_close']} | MA5={k['MA5']} / MA20={k['MA20']} / MA250={k['MA250']}"
            )
    if report.anomaly_fingerprints:
        lines.append(f"异动指纹 : 抽检 {len(report.anomaly_fingerprints)} 只样本股")
        for a in report.anomaly_fingerprints:
            lines.append(
                f"  - {a['code']} (vs {a['benchmark']} @ {a['as_of']}): "
                f"10日偏离={a['dev_10d']}% | 30日偏离={a['dev_30d']}% | T+1空间={a['t1_pct']}%"
            )
    if report.dragon_fingerprint:
        d = report.dragon_fingerprint
        lines.append(
            f"龙头波段 : 波段 {d.get('wave_count', 0)} 个 (3日确认 {d.get('sustained_waves', 0)}) | "
            f"剪枝龙头记录 {d.get('candidate_count', 0):,} 条"
        )
    if report.warnings:
        lines.append("提示     : " + "; ".join(report.warnings))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读本地双库健康体检与重构前后回归指纹比对工具")
    parser.add_argument("--save-baseline", type=str, default="", help="将本次只读指纹保存为 JSON 基准文件")
    parser.add_argument("--compare", type=str, default="", help="与已保存的 JSON 基准文件逐项对比（零差异返回 0）")
    parser.add_argument("--codes", type=str, default="", help="可选：指定抽检股票代码（逗号分隔）")
    args = parser.parse_args(argv)

    codes = [c.strip() for c in args.codes.split(",") if c.strip()] if args.codes else None
    rep = collect_readonly_diagnostics(sample_codes=codes)
    print(format_diagnostics_summary(rep))

    if args.save_baseline:
        out_path = Path(args.save_baseline)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[OK] 已保存只读回归基准快照至: {out_path}")

    if args.compare:
        base_path = Path(args.compare)
        baseline = json.loads(base_path.read_text(encoding="utf-8"))
        diffs = compare_diagnostic_fingerprints(baseline, rep.to_dict())
        if diffs:
            print(f"\n[FAIL] 发现 {len(diffs)} 处回归差异:")
            for d in diffs:
                print(f"  - {d}")
            return 1
        print("\n[PASS] 与基准指纹 100.00% 完全一致（0 差异）！")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
