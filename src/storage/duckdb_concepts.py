"""DuckDB persistence helpers for F10 modern concept multi-label tags and CUSTOM_* curated themes."""

from __future__ import annotations

from datetime import datetime
import hashlib
from pathlib import Path

import pandas as pd

from src.storage import availability, duckdb_core
from src.storage.derived_state import derived_transaction
from src.storage.duckdb_core import DEFAULT_HISTORY_DB_PATH


def upsert_concept_members(
    concept_code: str,
    concept_name: str,
    member_codes: list[str],
    is_noise: int = 0,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> int:
    """Save one concept's metadata and member stock codes into DuckDB."""
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path) as conn:
        conn.execute("BEGIN")
        count = _replace_members(conn, concept_code, concept_name, member_codes, is_noise)
        conn.execute("COMMIT")
        return count


def _replace_members(conn, concept_code, concept_name, member_codes, is_noise):
    availability.start_tracking(conn)
    clean_codes = sorted({str(c).zfill(6) for c in member_codes if c})
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        INSERT OR REPLACE INTO concept_meta (concept_code, concept_name, member_count, is_noise, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        [concept_code, concept_name, len(clean_codes), int(is_noise), now_str],
    )
    conn.execute("DELETE FROM stock_concepts WHERE concept_code = ?", [concept_code])
    if clean_codes:
        df = pd.DataFrame(
            [(concept_code, concept_name, c) for c in clean_codes],
            columns=["concept_code", "concept_name", "code"],
        )
        conn.register("tmp_sc", df)
        conn.execute(
            "INSERT OR REPLACE INTO stock_concepts (concept_code, concept_name, code) SELECT concept_code, concept_name, code FROM tmp_sc"
        )
        conn.unregister("tmp_sc")
    availability.record_themes(conn, "custom" if concept_code.startswith("CUSTOM_") else "board", concept_code)
    return len(clean_codes)


def load_f10_tagged_codes(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> set[str]:
    """Return stock codes already incrementally tagged via Eastmoney F10."""
    if not Path(db_path).exists():
        return set()
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        rows = conn.execute("""
            SELECT cp.code FROM stock_f10_checkpoint cp
            LEFT JOIN (SELECT code, count(*) AS n FROM stock_concepts
                       WHERE starts_with(concept_code, 'EM_') GROUP BY code) sc USING (code)
            WHERE cp.tag_count = coalesce(sc.n, 0)
        """).fetchall()
    return {str(r[0]).zfill(6) for r in rows}


def upsert_f10_stock_concepts(
    stock_boards_map: dict[str, list[tuple[str, str]]],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    *,
    member_limits: tuple[int, int] | None = None,
) -> int:
    """Batch upsert per-stock F10 concept tags (prefix EM_) and checkpoints without touching CUSTOM_ themes."""
    duckdb_core.init_history_db(db_path)
    if not stock_boards_map:
        return 0

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    codes = sorted({str(code).zfill(6) for code in stock_boards_map})
    if len(codes) != len(stock_boards_map):
        raise ValueError("F10 股票代码重复")
    link_rows: list[tuple[str, str, str]] = []
    cp_rows: list[tuple[str, int, str]] = []
    for code, boards in stock_boards_map.items():
        c_norm = str(code).zfill(6)
        seen_bc: set[str] = set()
        for b_code, b_name in boards:
            cc = f"EM_{b_code}"
            if cc in seen_bc:
                continue
            seen_bc.add(cc)
            link_rows.append((cc, b_name, c_norm))
        cp_rows.append((c_norm, len(seen_bc), now_str))

    with derived_transaction(db_path) as conn:
        availability.start_tracking(conn)
        c_ph = ", ".join(["?"] * len(codes))
        conn.execute(
            f"""CREATE TEMP TABLE changed_boards AS
                SELECT DISTINCT concept_code FROM stock_concepts
                WHERE starts_with(concept_code, 'EM_') AND code IN ({c_ph})""", codes,
        )
        conn.execute(
            f"DELETE FROM stock_concepts WHERE starts_with(concept_code, 'EM_') AND code IN ({c_ph})",
            codes,
        )
        if link_rows:
            link_df = pd.DataFrame(link_rows, columns=["concept_code", "concept_name", "code"])
            conn.register("tmp_f10_sc", link_df)
            conn.execute("INSERT INTO changed_boards SELECT DISTINCT concept_code FROM tmp_f10_sc")
            conn.execute(
                "INSERT OR REPLACE INTO stock_concepts (concept_code, concept_name, code) SELECT concept_code, concept_name, code FROM tmp_f10_sc"
            )
            conn.unregister("tmp_f10_sc")

        cp_df = pd.DataFrame(cp_rows, columns=["code", "tag_count", "updated_at"])
        conn.register("tmp_f10_cp", cp_df)
        conn.execute(
            "INSERT OR REPLACE INTO stock_f10_checkpoint (code, tag_count, updated_at) SELECT code, tag_count, updated_at FROM tmp_f10_cp"
        )
        conn.unregister("tmp_f10_cp")

        # Do not reset noise flags for boards unrelated to this successful batch.
        conn.execute("""DELETE FROM concept_meta WHERE concept_code IN (SELECT concept_code FROM changed_boards)
                        AND NOT EXISTS (SELECT 1 FROM stock_concepts sc WHERE sc.concept_code=concept_meta.concept_code)""")
        conn.execute(
            """
            INSERT OR REPLACE INTO concept_meta (concept_code, concept_name, member_count, is_noise, updated_at)
            WITH members AS (
                SELECT concept_code, MIN(concept_name) AS label, count(DISTINCT code) AS n
                FROM stock_concepts WHERE concept_code IN (SELECT concept_code FROM changed_boards)
                GROUP BY concept_code
            )
            SELECT a.concept_code, a.label, a.n,
                   CASE WHEN a.n < ? OR a.n > ? THEN 1
                        WHEN a.n = m.member_count THEN m.is_noise ELSE 0 END, ?
            FROM members a LEFT JOIN concept_meta m USING (concept_code)
            """,
            [*(member_limits or (None, None)), now_str],
        )
        availability.record_themes(conn, "f10")
    return len(link_rows)


def disable_legacy_sina_concepts(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> None:
    """Mark coarse Sina gn_* concepts as noise once finer EM_ F10 concepts are populated."""
    if not Path(db_path).exists():
        return
    duckdb_core.init_history_db(db_path)
    with derived_transaction(db_path) as conn:
        availability.start_tracking(conn)
        conn.execute("""CREATE TEMP TABLE changed_boards AS SELECT concept_code FROM concept_meta
                        WHERE concept_code LIKE 'gn_%' AND is_noise != 1""")
        conn.execute("UPDATE concept_meta SET is_noise = 1 WHERE concept_code LIKE 'gn_%'")
        availability.record_themes(conn, "disable_legacy")


def resolve_stock_tokens(
    tokens: list[str],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[list[str], list[str]]:
    """Resolve mixed Chinese stock names or 6-digit codes into (matched_codes, unmatched_tokens)."""
    if not Path(db_path).exists():
        return [], tokens
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        meta_rows = conn.execute("SELECT code, name FROM stock_meta").fetchall()

    return _resolve(tokens, meta_rows)


def _resolve(tokens, meta_rows):
    valid_codes = {str(r[0]).zfill(6) for r in meta_rows}
    name_to_code: dict[str, str] = {}
    for code, name in meta_rows:
        c = str(code).zfill(6)
        n = str(name or "").strip()
        if n:
            name_to_code[n] = c
            clean_n = n.replace("*ST", "").replace("ST", "").replace(" ", "")
            name_to_code.setdefault(clean_n, c)

    matched: list[str] = []
    unmatched: list[str] = []
    seen: set[str] = set()
    for raw in tokens:
        t = str(raw or "").strip()
        if not t:
            continue
        digits = "".join(ch for ch in t if ch.isdigit())
        code = ""
        if len(digits) == 6 and digits in valid_codes:
            code = digits
        elif t in name_to_code:
            code = name_to_code[t]
        else:
            clean_t = t.replace("*ST", "").replace("ST", "").replace(" ", "")
            if clean_t in name_to_code:
                code = name_to_code[clean_t]
        if code:
            if code not in seen:
                seen.add(code)
                matched.append(code)
        else:
            unmatched.append(t)
    return matched, unmatched


def _custom_code(clean_name):
    return "CUSTOM_" + hashlib.md5(clean_name.encode("utf-8")).hexdigest()[:8]


def save_custom_theme(
    theme_name: str,
    tokens: list[str],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[str, list[str], list[str]]:
    """Save a user/Kaipanla curated theme (prefix CUSTOM_) into DuckDB, resolving stock names to codes."""
    clean_name = str(theme_name or "").strip()
    if not clean_name:
        raise ValueError("题材名称不能为空")
    matched_codes, unmatched = resolve_stock_tokens(tokens, db_path=db_path)
    if not matched_codes:
        raise ValueError("未能匹配到任何有效 A 股代码或名称")
    c_code = _custom_code(clean_name)
    upsert_concept_members(c_code, clean_name, matched_codes, is_noise=0, db_path=db_path)
    return c_code, matched_codes, unmatched


def load_custom_themes(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> pd.DataFrame:
    """List all user/Kaipanla curated custom themes."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            """
            SELECT cm.concept_code, cm.concept_name, cm.member_count, cm.updated_at,
                   STRING_AGG(COALESCE(sm.name, sc.code), '、') AS sample_members
            FROM concept_meta cm
            LEFT JOIN stock_concepts sc ON cm.concept_code = sc.concept_code
            LEFT JOIN stock_meta sm ON sc.code = sm.code
            WHERE cm.concept_code LIKE 'CUSTOM_%'
            GROUP BY cm.concept_code, cm.concept_name, cm.member_count, cm.updated_at
            ORDER BY cm.updated_at DESC
            """
        ).df()


def delete_custom_theme(concept_code: str, db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> None:
    """Delete a custom theme by its CUSTOM_* concept_code."""
    if not concept_code.startswith("CUSTOM_") or not Path(db_path).exists():
        return
    duckdb_core.init_history_db(db_path)
    with derived_transaction(db_path) as conn:
        _delete_members(conn, concept_code)


def _delete_members(conn, concept_code):
    availability.start_tracking(conn)
    conn.execute("DELETE FROM stock_concepts WHERE concept_code = ?", [concept_code])
    conn.execute("DELETE FROM concept_meta WHERE concept_code = ?", [concept_code])
    availability.record_themes(conn, "custom_delete", concept_code)


def load_stock_concept_tags_map(
    codes: list[str] | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, list[str]]:
    """Return {code: [concept_name1, concept_name2, ...]} preserving all overlapping active tags.

    Custom Kaipanla themes (`CUSTOM_*`) are sorted first, followed by active `EM_*` concepts.
    """
    if not Path(db_path).exists():
        return {}
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        if codes:
            clean = sorted({str(c).zfill(6) for c in codes if c})
            if not clean:
                return {}
            ph = ", ".join(["?"] * len(clean))
            rows = conn.execute(
                f"""
                SELECT sc.code, cm.concept_name,
                       CASE WHEN cm.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END AS prio,
                       cm.member_count
                FROM stock_concepts sc
                INNER JOIN concept_meta cm ON sc.concept_code = cm.concept_code AND cm.is_noise = 0
                WHERE sc.code IN ({ph})
                ORDER BY sc.code ASC, prio ASC, cm.member_count ASC, cm.concept_name ASC
                """,
                clean,
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT sc.code, cm.concept_name,
                       CASE WHEN cm.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END AS prio,
                       cm.member_count
                FROM stock_concepts sc
                INNER JOIN concept_meta cm ON sc.concept_code = cm.concept_code AND cm.is_noise = 0
                ORDER BY sc.code ASC, prio ASC, cm.member_count ASC, cm.concept_name ASC
                """
            ).fetchall()

    tag_map: dict[str, list[str]] = {}
    for code, cname, _, _ in rows:
        c = str(code).zfill(6)
        name = str(cname)
        lst = tag_map.setdefault(c, [])
        if name not in lst:
            lst.append(name)
    return tag_map


def load_recent_concept_heat(
    end_date: str,
    days: int = 10,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load multi-label concept_daily limit-up counts across the last N dates ending at end_date."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        d_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM concept_daily WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
            [str(end_date), int(days)],
        ).fetchall()
        dates = [str(r[0]) for r in d_rows]
        if not dates:
            return pd.DataFrame()
        ph = ", ".join(["?"] * len(dates))
        return conn.execute(
            f"""
            SELECT trade_date, concept_code, concept_name, zt_count, lianban_count,
                   max_height, has_resonance, avg_pct, rank_by_zt
            FROM concept_daily
            WHERE trade_date IN ({ph}) AND zt_count > 0
            ORDER BY trade_date ASC, rank_by_zt ASC, concept_code ASC
            """,
            dates,
        ).df()


def load_f10_stats(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> dict[str, int]:
    """Return count of F10-tagged stocks and custom themes for the Sync Center status board."""
    if not Path(db_path).exists():
        return {"f10_stocks": 0, "custom_themes": 0}
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        f10_cnt = conn.execute("SELECT COUNT(*) FROM stock_f10_checkpoint").fetchone()[0]
        cust_cnt = conn.execute("SELECT COUNT(*) FROM concept_meta WHERE concept_code LIKE 'CUSTOM_%'").fetchone()[0]
    return {"f10_stocks": int(f10_cnt or 0), "custom_themes": int(cust_cnt or 0)}
