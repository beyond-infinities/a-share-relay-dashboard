"""Read stored wave summaries and date-bound leader evidence without initializing DuckDB."""

from collections import defaultdict
import json
from math import isfinite
from pathlib import Path

import duckdb

from src.anomaly_projection import _ENDS
from src.experience_emotion import _valid_date
from src.experience_readonly import _json_value, concept_tags_for_codes
from src.history_store import get_history_connection


# A stored wave knows its final peak and confirmation. Never cut it back to an earlier day.
_WAVES = """
    SELECT wave_id, concept_code, concept_name, launch_date, end_date, status, duration_days,
           sustained_3d, launch_score, has_launch_resonance, peak_zt_count, peak_max_height,
           divergence_dates_json
    FROM theme_waves
    WHERE launch_date <= end_date AND end_date <= ?
      AND regexp_full_match(launch_date, '[0-9]{8}') AND regexp_full_match(end_date, '[0-9]{8}')
      AND try_strptime(launch_date, '%Y%m%d') IS NOT NULL AND try_strptime(end_date, '%Y%m%d') IS NOT NULL
      AND length(wave_id) BETWEEN 1 AND 128 AND length(trim(wave_id)) > 0
    WINDOW recent AS (ORDER BY end_date DESC, launch_score DESC, wave_id)
    QUALIFY row_number() OVER recent <= 120 OR (sustained_3d=1 AND sum(sustained_3d) OVER recent <= 120)
    ORDER BY end_date DESC, launch_score DESC, wave_id
"""
_CANDIDATES = """
    FROM dragon_candidates d JOIN theme_waves w USING (wave_id, concept_code)
    WHERE d.wave_id IN (SELECT unnest(?)) AND d.trade_date BETWEEN w.launch_date AND w.end_date
      AND regexp_full_match(d.code, '[0-9]{6}')
"""


def _records(cursor):
    fields = [c[0] for c in cursor.description]
    return [dict(zip(fields, row)) for row in cursor.fetchall()]


def _divergences(wave):
    try:
        dates = json.loads(wave.pop("divergence_dates_json"))
    except (ValueError, TypeError):
        return None
    if not isinstance(dates, list) or not all(
        _valid_date(d) and wave["launch_date"] <= d <= wave["end_date"] for d in dates
    ):
        return None
    return len(set(dates))


def load_radar_readonly(trade_date: str, history_db_path: Path | str) -> dict:
    if not _valid_date(trade_date):
        raise ValueError("invalid_radar_query")
    base = dict(kind="radar_readonly", read_only=True, schema_version=1, trade_date=trade_date,
                status="missing", waves=[], dates_available=False)
    path = Path(history_db_path)
    try:
        if not path.is_file():
            return base
        with get_history_connection(path, read_only=True) as conn:
            waves = _records(conn.execute(_WAVES, [trade_date]))
            if not waves:
                return base
            days = defaultdict(list)
            available = True
            try:
                dates = conn.execute("SELECT d.wave_id, d.trade_date, bool_or(d.is_divergence_day=1) "
                                     + _CANDIDATES + " GROUP BY 1, 2 ORDER BY 2 DESC",
                                     [[w["wave_id"] for w in waves]]).fetchall()
                for key, date, divergence in dates:
                    if _valid_date(date):
                        days[key].append([date, bool(divergence)])
            except duckdb.Error:
                available = False
            for wave in waves:
                wave["divergence_count"] = _divergences(wave)
                wave["days"] = days[wave["wave_id"]]
            return base | dict(status="ready", waves=_json_value(waves), dates_available=available)
    except (OSError, duckdb.Error):
        return base | {"status": "unavailable"}


def _positive(value):
    return value is not None and isfinite(value) and value > 0


def _series(code, bars, preclose):
    # Only the actual opening interval can substitute for a missing previous close.
    basis = "preclose"
    if not _positive(preclose):
        preclose = bars.get(_ENDS[0], (None,))[0]
        basis = "open" if _positive(preclose) else "missing"
    amount_sum = volume_sum = 0.0
    cumulative = True
    prices, changes, vwap = [], [], []
    for time in _ENDS:
        _, close, volume, amount = bars.get(time, (None,) * 4)
        prices.append(close if _positive(close) else None)
        changes.append(round((close / preclose - 1) * 100, 2)
                       if _positive(close) and basis != "missing" else None)
        # An unknown increment invalidates the cumulative average for the rest of the day.
        if not (volume is not None and amount is not None and isfinite(volume) and isfinite(amount)
                and ((_positive(volume) and _positive(amount)) or (volume == 0 and amount == 0))):
            cumulative = False
        if cumulative:
            amount_sum += amount
            volume_sum += volume
        vwap.append(round(amount_sum / volume_sum, 4) if cumulative and volume_sum else None)
    return dict(code=code, basis=basis, prices=prices, changes=changes, vwap=vwap)


def _minutes(conn, codes, day):
    bars = defaultdict(dict)
    try:
        rows = conn.execute("""
            SELECT code, bar_time, open, close, volume, amount FROM bars_5m
            WHERE trade_date = ? AND code IN (SELECT unnest(?))
        """, [day, codes]).fetchall()
    except duckdb.Error:
        return [], False
    for code, time, *values in rows:
        if time in _ENDS:
            bars[code][time] = values
    if not bars:
        return [], True
    try:
        pre = dict(conn.execute("""
            SELECT code, preclose FROM daily_bars WHERE trade_date = ? AND code IN (SELECT unnest(?))
        """, [day, codes]).fetchall())
    except duckdb.Error:
        pre = {}
    peers = [_series(code, bars[code], pre.get(code)) for code in codes if code in bars]
    return [p for p in peers if any(p["prices"])], True


def load_radar_day_readonly(trade_date: str, day: str, wave_ids: list[str], history_db_path: Path | str) -> dict:
    if not (_valid_date(trade_date) and _valid_date(day) and day <= trade_date
            and 1 <= len(wave_ids) <= 120 and all(w.strip() and len(w) <= 128 for w in wave_ids)
            and len(set(wave_ids)) == len(wave_ids)):
        raise ValueError("invalid_radar_query")
    base = dict(kind="radar_day_readonly", read_only=True, schema_version=1, trade_date=trade_date,
                status="missing", day=day, wave_ids=wave_ids, rows=[], times=_ENDS, peers=[], minutes_available=False)
    path = Path(history_db_path)
    try:
        if not path.is_file():
            return base
        with get_history_connection(path, read_only=True) as conn:
            allowed = {row[0] for row in conn.execute(_WAVES, [trade_date]).fetchall()}
            if not allowed.issuperset(wave_ids):
                return base
            rows = _records(conn.execute("""
                SELECT d.wave_id, d.trade_date, d.concept_name, d.code, d.name, d.gain_rank_in_theme,
                       d.cum_ret_since_launch, d.lianban_count, d.is_divergence_day, d.daily_initiative_score,
                       d.intraday_5m_score, d.total_dragon_score, d.evidence_tags, d.close_above_vwap,
                       d.above_vwap_ratio, d.first_mover_rank
            """ + _CANDIDATES + """
                AND d.trade_date = ?
                ORDER BY d.total_dragon_score DESC, d.concept_name, d.gain_rank_in_theme, d.code, d.wave_id
            """, [wave_ids, day]))
            if not rows:
                return base
            codes = list(dict.fromkeys(row["code"] for row in rows))
            try:
                tags = concept_tags_for_codes(conn, codes)
            except duckdb.Error:
                tags = {}
            for row in rows:
                row["concept_tags"] = tags.get(row["code"], [])
            peers, available = _minutes(conn, codes, day)
            return base | dict(status="ready", rows=_json_value(rows), peers=_json_value(peers),
                               minutes_available=available)
    except (OSError, duckdb.Error):
        return base | {"status": "unavailable"}
