"""Deterministic concept aggregation and safe reuse across F10 runs."""
from unittest.mock import Mock

import pytest

from src.concept_sync import rebuild_concept_daily, sync_f10_incremental_concepts
from src.storage.derived_state import RefreshWindow
from src.storage.duckdb_core import get_history_connection, init_history_db


@pytest.fixture
def history(tmp_path):
    db = tmp_path / "concept.duckdb"
    init_history_db(db)
    with get_history_connection(db) as conn:
        conn.executemany("INSERT INTO daily_bars (trade_date, code, pct_chg, amount) VALUES (?, ?, ?, ?)", [
            (day, f"{i:06d}", value * sign, 3.14)
            for day, sign in [("20240102", 1), ("20240103", -1)]
            for i, value in enumerate([0.01, 0.01, 0.12, 0.08])
        ])
        conn.execute("""INSERT INTO concept_meta VALUES
                     ('Z','Last',4,0,'t'), ('A','First',4,0,'t')""")
        conn.execute("""INSERT INTO stock_concepts
                        SELECT DISTINCT concept_code,concept_name,code FROM concept_meta CROSS JOIN daily_bars""")
    return db


def results(history):
    with get_history_connection(history, read_only=True) as conn:
        return conn.execute("""SELECT concept_code, avg_pct, rank_by_zt FROM concept_daily
                               ORDER BY trade_date,rank_by_zt""").fetchall()


def test_concept_ties_rounding_and_reuse(history, monkeypatch):
    def refresh(reuse):
        return rebuild_concept_daily(history, min_members=2, reuse_verified=reuse)

    expected = [("A", 0.06, 1), ("Z", 0.06, 2), ("A", -0.06, 1), ("Z", -0.06, 2)]
    assert refresh(False) == 4 and results(history) == expected
    with get_history_connection(history) as conn:
        conn.execute("CREATE TABLE reordered AS SELECT * FROM daily_bars ORDER BY trade_date DESC, code DESC")
        conn.execute("DELETE FROM daily_bars")
        conn.execute("INSERT INTO daily_bars SELECT * FROM reordered")
    assert refresh(False) == 4 and results(history) == expected
    with monkeypatch.context() as scoped:
        scoped.setattr(RefreshWindow, "remember", Mock(side_effect=AssertionError("unexpected rebuild")))
        assert refresh(True) == 4
    with get_history_connection(history) as conn:
        conn.execute("UPDATE concept_daily SET rank_by_zt=4")
    assert refresh(True) == 4 and results(history) == expected
    with get_history_connection(history) as conn:
        conn.execute("UPDATE stock_concepts SET code='000005' WHERE code='000002' AND concept_code='A'")
    assert refresh(True) == 4 and results(history) != expected
    assert refresh(False) == 4
    assert rebuild_concept_daily(history, min_members=5) == 0
    assert results(history) == []


def test_failure_rolls_back_concept_rows_and_noise_flags(history, monkeypatch):
    assert rebuild_concept_daily(history, min_members=2) == 4
    before = results(history)
    monkeypatch.setattr(RefreshWindow, "remember", Mock(side_effect=RuntimeError("simulated interruption")))
    with pytest.raises(RuntimeError, match="simulated interruption"):
        rebuild_concept_daily(history, min_members=5)
    assert before == results(history)
    with get_history_connection(history, read_only=True) as conn:
        assert conn.execute("SELECT sum(is_noise) FROM concept_meta").fetchone()[0] == 0


def test_cached_f10_rolls_back_legacy_noise_with_aggregation(history, monkeypatch):
    with get_history_connection(history) as conn:
        conn.execute("INSERT INTO concept_meta VALUES ('gn_old','legacy',4,0,'t')")
        conn.execute("INSERT INTO stock_f10_checkpoint VALUES ('000001', 0, 't')")
    rebuild_concept_daily(history, min_members=4)
    before = results(history)
    monkeypatch.setattr(RefreshWindow, "remember", Mock(side_effect=RuntimeError("interrupted")))
    with pytest.raises(RuntimeError, match="interrupted"):
        sync_f10_incremental_concepts(codes=["000001"], db_path=history)
    with get_history_connection(history, read_only=True) as conn:
        assert conn.execute("SELECT is_noise FROM concept_meta WHERE concept_code='gn_old'").fetchone() == (0,)
    assert results(history) == before
