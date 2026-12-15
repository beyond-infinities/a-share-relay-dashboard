"""Exercise the ledger skill's checks against the real schema in temporary SQLite."""

import pytest

from src import db
from src.config import REPO_ROOT
from src.trade_importer import CSVExcelTradeAdapter, build_execution_record, compute_execution_hash
from src.tzzb_reconciliation import check_execution_changes, money_history_start


def _fill(day="20240108", *, time="", order="", fee=1, source="同花顺账本MCP（总费）", notes=""):
    return build_execution_record(
        trade_date=day, trade_time=time, order_id=order, code="000001", name="合成样本",
        side="BUY", price=10, quantity=100, commission=fee, source=source, notes=notes,
    )


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "market.db"
    db.init_db(path)
    return path


def test_skill_uses_guarded_entrypoints():
    skill = (REPO_ROOT / ".agents/skills/sync-tzzb-trades/SKILL.md").read_text(encoding="utf-8")
    for function in (money_history_start, check_execution_changes):
        assert f"{function.__module__}.{function.__name__}" in skill
    assert "max(trade_date)" not in skill.lower()


@pytest.mark.parametrize("later_source", ["broker_export", "同花顺账本MCP（总费）"])
def test_later_isolated_fill_does_not_skip_unchecked_days(ledger, later_source):
    db.insert_trade_executions([_fill(), _fill("20240110", source=later_source)], db_path=ledger)
    with db.get_connection(ledger) as conn:
        # The 10th arrived first. The ledger has only been reconciled through the 8th.
        assert money_history_start(
            conn, same_account=True, end_date="20240110", covered_through="20240108"
        ) == "20240108"
        assert money_history_start(
            conn, same_account=True, end_date="20240110", agreed_from="20240102"
        ) == "20240102"
        with pytest.raises(ValueError):
            money_history_start(conn, same_account=True, end_date="20240110")


def test_pending_fees_explicit_range_and_replay_preserve_notes(ledger):
    notes = "原备注，待交割后核对"
    db.insert_trade_executions([
        _fill("20240104", fee=0, notes=notes, source="broker_export"),
        _fill("20240105", notes=notes),
        _fill(fee=0, notes=notes),
    ], db_path=ledger)
    with db.get_connection(ledger) as conn:
        args = dict(same_account=True, end_date="20240111", covered_through="20240110")
        assert money_history_start(conn, **args) == "20240108"
        assert money_history_start(conn, requested_from="20240111", **args) == "20240111"
        original = conn.execute("SELECT * FROM trade_executions WHERE trade_date='20240108'").fetchone()
        paid = dict(_fill(fee=2, notes=notes), id=original["id"])
        assert original["exec_hash"] == paid["exec_hash"]
        check_execution_changes(conn, [paid], same_account=True)
        conn.execute(
            "UPDATE trade_executions SET commission=:commission, net_cash_flow=:net_cash_flow WHERE id=:id",
            paid,
        )
    with db.get_connection(ledger) as conn:
        conn.execute("PRAGMA query_only=ON")
        assert money_history_start(conn, **args) == "20240110"
        # An unfiltered replay must not reinsert the provisional fill or add its fees again.
        with pytest.raises(ValueError, match="冲突"):
            check_execution_changes(conn, [_fill(fee=0, notes=notes)], same_account=True)
        updated = conn.execute("SELECT * FROM trade_executions WHERE id=?", (paid["id"],)).fetchone()
        assert (updated["notes"], updated["commission"], updated["net_cash_flow"]) == (notes, 2, -1002)
        assert updated["exec_hash"] == original["exec_hash"] and conn.total_changes == 0


@pytest.mark.parametrize("same_account", [False, None, "unknown"])
def test_mixed_or_unverified_account_blocks_even_explicit_range(ledger, same_account):
    with db.get_connection(ledger) as conn:
        with pytest.raises(ValueError, match="账户"):
            money_history_start(
                conn, same_account=same_account, end_date="20240110", requested_from="20240108"
            )
        with pytest.raises(ValueError, match="账户"):
            check_execution_changes(conn, [_fill()], same_account=same_account)
        assert conn.total_changes == 0


def test_invalid_or_reversed_range_is_rejected(ledger):
    with db.get_connection(ledger) as conn:
        for start in ("", "20240230", "20240112", "２０２４０１０８"):
            with pytest.raises(ValueError):
                money_history_start(conn, same_account=True, end_date="20240111", covered_through=start)


@pytest.mark.parametrize(("time", "order"), [("", ""), ("10:00:00", "00012")])
def test_identical_split_fills_are_flagged_before_insert_or_ignore(ledger, time, order):
    fill = _fill(time=time, order=order)
    with db.get_connection(ledger) as conn:
        with pytest.raises(ValueError, match="冲突"):
            check_execution_changes(conn, [fill, dict(fill)], same_account=True)
        check_execution_changes(conn, [fill, _fill(time="10:00:01", order=order)], same_account=True)
        assert conn.total_changes == 0
    db.insert_trade_executions([fill], db_path=ledger)
    with db.get_connection(ledger) as conn:
        with pytest.raises(ValueError, match="冲突"):
            check_execution_changes(conn, [fill], same_account=True)
        assert conn.execute("SELECT count(*) FROM trade_executions").fetchone()[0] == 1


@pytest.mark.parametrize(("header", "field"), [("", ""), (",委托编号", ",")])
def test_broker_preview_placeholders_cannot_disambiguate_split_fills(ledger, header, field):
    columns = f"成交日期,证券代码,操作,成交价,成交数量{header}\n"
    fill = f"20240108,000001,买入,10,100{field}\n"
    rows = CSVExcelTradeAdapter().load_executions(
        file_bytes=(columns + fill * 2).encode("utf-8"), filename="preview.csv",
    ).records
    assert len(rows) == 2
    with db.get_connection(ledger) as conn:
        with pytest.raises(ValueError, match="占位"):
            check_execution_changes(conn, rows, same_account=True)
        for row in rows:
            row["order_id"] = ""
            row["exec_hash"] = compute_execution_hash(row)
        with pytest.raises(ValueError, match="冲突"):
            check_execution_changes(conn, rows, same_account=True)
        assert conn.total_changes == 0


def test_enrichment_checks_final_hash_and_original_identity(ledger):
    filled = _fill(time="10:00:00", order="00012")
    db.insert_trade_executions([_fill(), filled], db_path=ledger)
    with db.get_connection(ledger) as conn:
        conn.execute("PRAGMA query_only=ON")
        row = dict(conn.execute("SELECT * FROM trade_executions WHERE trade_time=''").fetchone())
        with pytest.raises(ValueError, match="冲突"):
            check_execution_changes(conn, [dict(filled, id=row["id"])], same_account=True)
        with pytest.raises(ValueError, match="重算"):
            check_execution_changes(conn, [dict(row, order_id="00012")], same_account=True)
        with pytest.raises(ValueError, match="重复"):
            check_execution_changes(conn, [row, row], same_account=True)
        with pytest.raises(ValueError, match="不存在"):
            check_execution_changes(conn, [dict(row, id=999)], same_account=True)
        with pytest.raises(ValueError, match="完整"):
            check_execution_changes(conn, [{"id": row["id"]}], same_account=True)
        check_execution_changes(conn, [dict(_fill(time="10:00:01"), id=row["id"])], same_account=True)
