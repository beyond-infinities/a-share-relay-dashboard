"""Local knowledge of historical inputs. All writes use the caller's DuckDB transaction."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

_SHANGHAI = timezone(timedelta(hours=8))
_TABLES = {
    "observation_batches": (
        "revision BIGINT, observed_at TIMESTAMP, source VARCHAR, roster_date VARCHAR, roster VARCHAR[]",
        ("revision",),
    ),
    "stock_meta_versions": (
        "code VARCHAR, revision BIGINT, name VARCHAR, industry VARCHAR, board VARCHAR, limit_pct DOUBLE",
        ("code", "revision"),
    ),
    "concept_versions": (
        "concept_code VARCHAR, revision BIGINT, concept_name VARCHAR, member_count INTEGER, "
        "is_noise INTEGER, removed BOOLEAN, members VARCHAR[]",
        ("concept_code", "revision"),
    ),
    "daily_bar_availability": (
        "trade_date VARCHAR, code VARCHAR, first_revision BIGINT, price_revision BIGINT, revision BIGINT",
        ("trade_date", "code"),
    ),
}


def _columns(schema):
    for field in schema.split(", "):
        name, dtype = field.split()
        yield name, dtype, name not in ("roster_date", "roster")


def create_tables(conn):
    """Migration v5. Do not adopt an object from outside the migration chain."""
    for name, (schema, key) in _TABLES.items():
        definitions = [f"{col} {dtype}" + (" NOT NULL" if required else "")
                       for col, dtype, required in _columns(schema)]
        conn.execute(f"CREATE TABLE {name} ({', '.join(definitions)}, PRIMARY KEY ({', '.join(key)}))")


def check_tables(conn):
    _check_migration(conn)
    for name, (schema, key) in _TABLES.items():
        info = conn.execute(f"PRAGMA table_info('{name}')").fetchall()
        if ([(r[1], r[2], r[3]) for r in info] != list(_columns(schema))
                or tuple(r[1] for r in info if r[5]) != key):
            raise ValueError("历史可得性表结构不符，已停止写入。")


def _check_migration(conn):
    if conn.execute("SELECT name FROM schema_migrations WHERE version=5").fetchall() != [("research_observations",)]:
        raise ValueError("历史可得性迁移记录不符")


def _now() -> datetime:
    return datetime.now(_SHANGHAI).replace(tzinfo=None)


def _batch(conn, source, day=None, roster=None) -> int:
    previous = conn.execute("""
        SELECT revision, observed_at FROM observation_batches ORDER BY revision DESC LIMIT 1
    """).fetchone()
    observed = _now()
    if previous and observed < previous[1]:
        raise ValueError("本机时间早于最近观察时间，已停止本批写入。")
    revision = previous[0] + 1 if previous else 1
    conn.execute("INSERT INTO observation_batches VALUES (?, ?, ?, ?, ?)",
                 [revision, observed, source, day, roster])
    return revision


def start_tracking(conn):
    """Record legacy dimensions as seen now, never at a guessed historical date."""
    _check_migration(conn)
    if conn.execute("SELECT 1 FROM observation_batches LIMIT 1").fetchall():
        return
    revision = _batch(conn, "local_baseline")
    conn.execute("""
        INSERT INTO stock_meta_versions
        SELECT code, ?, name, industry, board, limit_pct FROM stock_meta
    """, [revision])
    conn.execute("""
        INSERT INTO concept_versions
        SELECT cm.concept_code, ?, cm.concept_name, cm.member_count, cm.is_noise, false,
               coalesce(sc.members, []::VARCHAR[])
        FROM concept_meta cm LEFT JOIN (
            SELECT concept_code, list(code ORDER BY code) AS members
            FROM stock_concepts GROUP BY concept_code
        ) sc USING (concept_code)
    """, [revision])


def record_stocks(conn, *, roster_date: str | None, source: str):
    """tmp_meta contains the actual response, before any current-directory fallback."""
    roster = None
    if roster_date:
        if datetime.strptime(roster_date, "%Y%m%d").strftime("%Y%m%d") != roster_date:
            raise ValueError("股票名单所属日无效")
        roster = conn.execute("SELECT list(code ORDER BY code) FROM tmp_meta").fetchone()[0]
        prior = conn.execute("""
            SELECT roster FROM observation_batches WHERE roster_date=? ORDER BY revision DESC LIMIT 1
        """, [roster_date]).fetchone()
        if prior and prior[0] == roster:
            roster_date = roster = None

    # An inherited industry or name from the current directory is not a new observation.
    conn.execute("""
        CREATE TEMP TABLE changed_meta AS
        WITH latest AS (
            SELECT v.*, b.source FROM stock_meta_versions v JOIN observation_batches b USING (revision)
            SEMI JOIN tmp_meta USING (code)
            QUALIFY row_number() OVER (PARTITION BY code ORDER BY revision DESC)=1
        )
        SELECT t.code, coalesce(t.name, '') AS name, coalesce(t.industry, '') AS industry, t.board, t.limit_pct
        FROM tmp_meta t LEFT JOIN latest v USING (code)
        WHERE (coalesce(t.name,''), coalesce(t.industry,''), t.board, t.limit_pct)
              IS DISTINCT FROM (v.name, v.industry, v.board, v.limit_pct)
           OR v.source='local_baseline'
    """)
    if roster_date or conn.execute("SELECT 1 FROM changed_meta LIMIT 1").fetchone():
        revision = _batch(conn, source, roster_date, roster)
        conn.execute("""
            INSERT INTO stock_meta_versions
            SELECT code, ?, name, industry, board, limit_pct FROM changed_meta
        """, [revision])


def record_themes(conn, source: str, code: str | None = None):
    """Capture names, noise and the whole member set, including deletion and re-creation."""
    if code is not None:
        conn.execute("CREATE TEMP TABLE changed_boards AS SELECT ? AS concept_code", [code])
    conn.execute("""
        CREATE TEMP TABLE theme_changes AS
        WITH latest AS (
            SELECT * FROM concept_versions SEMI JOIN changed_boards USING (concept_code)
            QUALIFY row_number() OVER (PARTITION BY concept_code ORDER BY revision DESC)=1
        ), links AS (
            SELECT concept_code, list(code ORDER BY code) AS codes
            FROM stock_concepts SEMI JOIN changed_boards USING (concept_code) GROUP BY concept_code
        ), states AS (
            SELECT b.concept_code, coalesce(m.concept_name, '') AS concept_name,
                   coalesce(m.member_count, 0) AS member_count, coalesce(m.is_noise, 1) AS is_noise,
                   m.concept_code IS NULL AS removed, coalesce(l.codes, []::VARCHAR[]) AS members
            FROM (SELECT DISTINCT concept_code FROM changed_boards) b
            LEFT JOIN concept_meta m USING (concept_code) LEFT JOIN links l USING (concept_code)
        )
        SELECT s.* FROM states s LEFT JOIN latest v USING (concept_code)
        WHERE (s.concept_name, s.member_count, s.is_noise, s.removed, s.members)
              IS DISTINCT FROM (v.concept_name, v.member_count, v.is_noise, v.removed, v.members)
    """)
    if conn.execute("SELECT 1 FROM theme_changes LIMIT 1").fetchone():
        revision = _batch(conn, source)
        conn.execute("""
            INSERT INTO concept_versions
            SELECT concept_code, ?, concept_name, member_count, is_noise, removed, members FROM theme_changes
        """, [revision])


def record_bars(conn, source: str, columns: list[str], *, labels_only=False):
    """Record availability of the current values without duplicating the price history."""
    incoming = "tmp_labels" if labels_only else "tmp_bars"
    new = ", ".join("t." + col for col in columns)
    old = ", ".join("b." + col for col in columns)
    # A repeated full feed after close can confirm a provisional value.
    # Recomputing labels alone cannot confirm an unobserved legacy price.
    observed = _now()
    changed = f"({new}) IS DISTINCT FROM ({old})"
    if labels_only:
        predicate = f"a.revision IS NOT NULL AND ({changed})"
    else:
        predicate = f"a.revision IS NULL OR ({changed}) OR (t.trade_date=? AND prev.observed_at<?)"
    close = observed.replace(hour=15, minute=0, second=0, microsecond=0)
    day = observed.strftime("%Y%m%d") if observed >= close else None
    conn.execute(f"""
        CREATE OR REPLACE TEMP TABLE changed_bars AS
        SELECT t.trade_date, t.code, a.first_revision, a.price_revision
        FROM {incoming} t LEFT JOIN daily_bars b USING (trade_date, code)
        LEFT JOIN daily_bar_availability a USING (trade_date, code)
        LEFT JOIN observation_batches prev ON a.price_revision=prev.revision
        WHERE {predicate}
    """, [] if labels_only else [day, close])
    if conn.execute("SELECT 1 FROM changed_bars LIMIT 1").fetchone():
        revision = _batch(conn, source)
        conn.execute("""
            INSERT OR REPLACE INTO daily_bar_availability
            SELECT trade_date, code, coalesce(first_revision, ?),
                   CASE WHEN ? THEN price_revision ELSE ? END, ? FROM changed_bars
        """, [revision, labels_only, revision, revision])


def _tracked_from(conn):
    tables = {r[0] for r in conn.execute("SHOW TABLES").fetchall()}
    if not tables.intersection(_TABLES):
        if "schema_migrations" in tables and conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version=5"
        ).fetchall():
            raise ValueError("缺少历史可得性表")
        return None
    if not set(_TABLES).issubset(tables):
        raise ValueError("缺少历史可得性表")
    if "schema_migrations" not in tables:
        raise ValueError("历史可得性迁移记录不符")
    _check_migration(conn)
    return conn.execute("SELECT min(observed_at) FROM observation_batches").fetchall()[0][0]


def install_views(conn) -> str | None:
    """Bind EOD dimensions in this connection. Only the model has a legacy fallback."""
    first = _tracked_from(conn)
    if first is None:
        conn.execute("""
            CREATE OR REPLACE TEMP VIEW dated_stocks AS
            SELECT *, NULL::VARCHAR AS day_seen, NULL::VARCHAR AS meta_source,
                   '' AS valid_from, '99999999' AS valid_to FROM stock_meta
        """)
        conn.execute("""
            CREATE OR REPLACE TEMP VIEW dated_members AS
            SELECT m.concept_code, m.concept_name, m.member_count, s.code,
                   '' AS valid_from, '99999999' AS valid_to
            FROM concept_meta m JOIN stock_concepts s USING (concept_code) WHERE m.is_noise=0
        """)
        return None

    # Keep the pre-tracking reconstruction fixed to the first day's local snapshot.
    # Later additions must not leak through a wave's warmup before tracking started.
    floor = first.strftime("%Y%m%d")
    for table, key, view, projection, where in (
        ("stock_meta_versions", "code", "dated_stocks",
         "code, name, industry, board, limit_pct, day_seen, meta_source", ""),
        ("concept_versions", "concept_code", "dated_members",
         "concept_code, concept_name, member_count, unnest(members) AS code",
         "AND NOT removed AND is_noise=0"),
    ):
        conn.execute(f"""
            CREATE OR REPLACE TEMP VIEW {view} AS
            WITH changes AS (
                SELECT v.*, b.source AS meta_source, strftime(b.observed_at, '%Y%m%d') AS day_seen
                FROM {table} v JOIN observation_batches b USING (revision)
            ), spans AS (
                SELECT *, lead(day_seen, 1, '99999999')
                    OVER (PARTITION BY {key} ORDER BY revision) AS valid_to
                FROM changes
            )
            SELECT {projection}, CASE WHEN day_seen='{floor}' THEN '' ELSE day_seen END AS valid_from,
                   valid_to
            FROM spans WHERE day_seen < valid_to {where}
        """)
    return floor


def _rows(conn, query, args):
    result = conn.execute(query, args)
    names = [col[0] for col in result.description]
    return [dict(zip(names, row)) for row in result.fetchall()]


def load_research_evidence(trade_date: str, as_of: datetime, db_path, *, through_revision: int | None = None):
    """Local observations by an explicit Shanghai-day cutoff, without legacy fallback or initialization."""
    from src.storage.duckdb_connection import get_history_connection

    if as_of.utcoffset() is None:
        raise ValueError("请指定带时区的观察时间")
    cutoff = as_of.astimezone(_SHANGHAI).replace(tzinfo=None)
    if cutoff.strftime("%Y%m%d") != trade_date:
        raise ValueError("观察时间必须属于目标日（上海时间）")
    if through_revision is not None and (type(through_revision) is not int or through_revision < 0):
        raise ValueError("版本上界无效")
    data = dict(trade_date=trade_date, as_of=cutoff.replace(tzinfo=_SHANGHAI).isoformat(),
                revision=0, roster=None, stocks=[], themes=[], bars=[], superseded=[])
    if not Path(db_path).is_file():
        return data
    with get_history_connection(db_path, read_only=True) as conn:
        first = _tracked_from(conn)
        if first is None or first > cutoff:
            return data
        revision = conn.execute("""
            SELECT coalesce(max(revision),0) FROM observation_batches
            WHERE observed_at <= ? AND (? IS NULL OR revision <= ?)
        """, [cutoff, through_revision, through_revision]).fetchone()[0]
        data["revision"] = revision
        roster = _rows(conn, """
            SELECT revision, observed_at, source, roster AS codes FROM observation_batches
            WHERE roster_date=? AND revision <= ? ORDER BY revision DESC LIMIT 1
        """, [trade_date, revision])
        data["roster"] = roster[0] if roster else None
        for target, table, key in (("stocks", "stock_meta_versions", "code"),
                                   ("themes", "concept_versions", "concept_code")):
            data[target] = _rows(conn, f"""
                SELECT v.*, b.observed_at, b.source FROM (
                    SELECT * FROM {table} WHERE revision <= ?
                    QUALIFY row_number() OVER (PARTITION BY {key} ORDER BY revision DESC)=1
                ) v JOIN observation_batches b USING (revision)
                {"WHERE NOT removed" if target == "themes" else ""}
                ORDER BY {key}
            """, [revision])
        close = cutoff.replace(hour=15, minute=0, second=0, microsecond=0)
        if cutoff >= close:
            data["bars"] = _rows(conn, """
                SELECT a.code, a.first_revision, a.price_revision, a.revision, b.observed_at, b.source,
                       p.observed_at AS price_observed_at, p.source AS price_source
                FROM daily_bar_availability a JOIN observation_batches b USING (revision)
                JOIN daily_bars d USING (trade_date, code)
                JOIN observation_batches p ON a.price_revision=p.revision
                WHERE a.trade_date=? AND a.revision<=? AND p.observed_at>=? ORDER BY a.code
            """, [trade_date, revision, close])
            data["superseded"] = [r[0] for r in conn.execute("""
                SELECT code FROM daily_bar_availability WHERE trade_date=? AND first_revision<=?
                    AND revision>? ORDER BY code
            """, [trade_date, revision, revision]).fetchall()]
        for row in [*roster, *data["stocks"], *data["themes"], *data["bars"]]:
            row["observed_at"] = row["observed_at"].replace(tzinfo=_SHANGHAI).isoformat()
            if "price_observed_at" in row:
                row["price_observed_at"] = row["price_observed_at"].replace(tzinfo=_SHANGHAI).isoformat()
        return data


def dated_tags(conn, pairs):
    """Append only the overlapping labels known on each signal day, in UI priority order."""
    if not pairs:
        return []
    install_views(conn)
    days, codes = zip(*pairs)
    rows = conn.execute("""
        WITH wanted AS (SELECT unnest(?) AS td, unnest(?) AS code)
        SELECT DISTINCT td, m.code, concept_name, NOT starts_with(concept_code,'CUSTOM_') AS ordinary,
                        member_count
        FROM wanted JOIN dated_members m USING (code)
        WHERE td >= valid_from AND td < valid_to
        ORDER BY td, code, ordinary, member_count, concept_name
    """, [list(days), list(codes)]).fetchall()
    tags = {}
    for day, code, name, _, _ in rows:
        tags.setdefault((day, code), {})[name] = None
    return [list(tags.get(pair, ())) for pair in pairs]


def market_coverage(conn, days, floor):
    """Compare day-end lists as sets. Missing evidence is distinct from zero missing codes."""
    days["inputs_tracked"] = days.trade_date.ge(floor) if floor else False
    fields = ("roster_size", "missing_bars", "outside_roster", "unverified_bars")
    if not days.inputs_tracked.any():
        for field in fields:
            days[field] = 0
        return days
    result = conn.execute("""
        WITH wanted AS (SELECT unnest(?) AS trade_date),
        rosters AS (
            SELECT roster_date AS trade_date, roster
            FROM observation_batches JOIN wanted ON roster_date=wanted.trade_date
            WHERE strftime(observed_at, '%Y%m%d')=roster_date
            QUALIFY row_number() OVER (PARTITION BY roster_date ORDER BY revision DESC)=1
        ), members AS (
            SELECT trade_date, unnest(roster) AS code FROM rosters
        ), bars AS (
            SELECT d.trade_date, d.code, b.observed_at, p.observed_at AS price_observed_at
            FROM daily_bars d JOIN wanted USING (trade_date)
            LEFT JOIN daily_bar_availability a USING (trade_date, code)
            LEFT JOIN observation_batches b USING (revision)
            LEFT JOIN observation_batches p ON a.price_revision=p.revision
        )
        SELECT trade_date, count(m.code) AS roster_size, countif(d.code IS NULL) AS missing_bars,
               CASE WHEN count(m.code)>0 THEN countif(m.code IS NULL) ELSE 0 END AS outside_roster,
               countif(d.code IS NOT NULL AND (d.observed_at IS NULL OR
                   strftime(d.observed_at, '%Y%m%d') != trade_date OR
                   d.price_observed_at IS NULL OR strftime(d.price_observed_at, '%Y%m%d') != trade_date OR
                   CAST(d.price_observed_at AS TIME) < TIME '15:00')) AS unverified_bars
        FROM members m FULL JOIN bars d USING (trade_date, code)
        GROUP BY trade_date
    """, [days.loc[days.inputs_tracked, "trade_date"].tolist()]).df()
    merged = days.merge(result, how="left", on="trade_date")
    for field in fields:
        merged[field] = merged[field].fillna(0).astype(int)
    return merged


def coverage_note(days):
    if days.empty or "inputs_tracked" not in days:
        return ""
    tracked = int(days.inputs_tracked.sum())
    missing = int(days.missing_bars.sum())
    outside = int(days.outside_roster.sum())
    unknown = int(days.unverified_bars.sum())
    return (f"本段 {len(days)} 日中，{tracked} 日按本机日终版本取目录，"
            f"{int((days.roster_size > 0).sum())} 日有同日观察的来源名单。"
            f"有名单时缺行 {missing}、名单外 {outside} 股日。"
            f"留存期内 {unknown} 股日无法核实当前日线版本在当日盘后已知。")
