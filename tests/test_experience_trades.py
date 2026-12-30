from dataclasses import replace
import pytest

from src.experience_workspace import Workspace, WorkspaceError
from src.config import load_local_config
from src.storage.duckdb_concepts import upsert_concept_members
from src import trade_analytics as analytics, trade_ledger


@pytest.fixture()
def account(tmp_path):
    cfg = replace(load_local_config(), market_db_path=tmp_path / "market.db",
                  history_db_path=tmp_path / "history.duckdb", data_dir=tmp_path, log_dir=tmp_path / "logs")
    return Workspace(cfg.market_db_path, cfg.history_db_path, cfg)


BUY = dict(trade_date="2024-01-08", trade_time="09:35:00", side="BUY", code="600001", name="合成甲",
           price=10, quantity=100, fees=1, notes="私有备注")


def call(api, action="trades", **args):
    return api.request(action, args)["data"]


def write(api, action="trade-add", **args):
    return call(api, action, revision=call(api)["revision"], **args)


def test_ledger_overlap_closed_metrics_and_version(account):
    assert call(account)["trips"] == [] and not account.market.exists()
    assert write(account, **BUY)["inserted"] == 1
    assert write(account, **BUY)["duplicates"] == 1
    open_view = call(account)
    assert open_view["kpi"]["closed_count"] == 0 and open_view["kpi"]["total_fees"] == 1
    assert "私有备注" not in str(open_view)
    first = open_view["trips"][0]
    note = "第一行\r\n第二行\n尾行  "
    write(account, "trade-tags", id=first["id"], strategy="test", mistake="", note=note)
    protected = call(account)
    with pytest.raises(WorkspaceError) as conflict:
        call(account, "trade-clear", revision=open_view["revision"], confirm="清空全部交割单")
    assert conflict.value.status == 409 and call(account)["revision"] == protected["revision"]
    with pytest.raises(WorkspaceError):
        call(account, "trade-tags", revision=open_view["revision"], id=first["id"], strategy="", mistake="", note="")
    write(account, **dict(BUY, trade_date="2024-01-09", price=12, side="SELL"))
    for i in range(6):
        upsert_concept_members(f"EM_{i}", f"概念{i}", [BUY["code"]], db_path=account.history)
    view = call(account, "trade-filter", tag="概念5")
    assert view["trips"][0]["review_note"] == note and len(view["tags"]) == 6
    assert view["groups"]["strategy_tag"][0]["总盈亏"] == view["history"][0]["cumulative"] == 198
    with pytest.raises(WorkspaceError):
        write(account, "trade-delete", id=1, confirm="1")
    assert call(account)["revision"] == view["revision"]


def test_trade_import_delete_clear_and_rollback(account, monkeypatch):
    data = dict(file=call(account, "trade-sample")["csv"], extension="csv", columns={})
    n = write(account, "trade-import", **data)["inserted"]
    assert n > 0 and write(account, "trade-import", **data)["duplicates"] == n
    first = call(account)["executions"][0]["id"]
    write(account, "trade-delete", id=first, confirm=str(first))
    assert len(call(account)["executions"]) == n - 1
    with pytest.raises(WorkspaceError):
        write(account, "trade-clear", confirm="yes")
    write(account, "trade-clear", confirm="清空全部交割单")
    assert call(account)["executions"] == []
    monkeypatch.setattr(trade_ledger, "_enrich_trips", lambda *a, **k: 1/0)
    with pytest.raises(ZeroDivisionError):
        write(account, **BUY)
    assert not call(account)["executions"]


def test_tagged_trip_protected_from_earlier_import_and_missing_chart(account):
    write(account, **BUY)
    key = call(account)["trips"][0]["id"]
    assert write(account, "trade-chart", id=key)["missing"] == 1
    write(account, "trade-tags", id=key, strategy="标签", mistake="", note="保留")
    with pytest.raises(WorkspaceError):
        write(account, **dict(BUY, trade_date="2024-01-05"))
    assert len(call(account)["executions"]) == 1


def test_already_stale_tag_cannot_be_reassigned(account):
    from src.trade_importer import build_execution_record
    from src.storage.sqlite_trades import insert_trade_executions
    write(account, **BUY)
    key = call(account)["trips"][0]["id"]
    write(account, "trade-tags", id=key, strategy="标签", mistake="", note="保留")
    # A legacy importer may have committed its rows before refreshing the ledger.
    insert_trade_executions([build_execution_record(trade_date=BUY["trade_date"], trade_time=tm,
        code=BUY["code"], name="合成甲", price=8, quantity=100, side=side)
        for tm, side in [("09:31:00","BUY"), ("09:33:00","SELL")]], account.market)
    original = call(account)
    with pytest.raises(WorkspaceError):
        write(account, **dict(BUY, code="600002"))
    assert call(account)["revision"] == original["revision"]


@pytest.mark.parametrize("operation", ["add", "delete", "refresh"])
def test_failure_after_replacing_trips_restores_both_tables_and_tags(account, monkeypatch, operation):
    from src.storage import sqlite_trades
    write(account, **BUY)
    key = call(account)["trips"][0]["id"]
    write(account, "trade-tags", id=key, strategy="甲", mistake="乙", note="丙")
    write(account, **dict(BUY, code="600002"))
    original = call(account)
    replace_trips = sqlite_trades._replace_trips

    def fail(conn, trips):
        replace_trips(conn, trips)
        raise RuntimeError("after replace")

    monkeypatch.setattr(sqlite_trades, "_replace_trips", fail)
    with pytest.raises(RuntimeError, match="after replace"):
        if operation == "add":
            write(account, **dict(BUY, code="600003"))
        elif operation == "delete":
            row_id = original["executions"][-1]["id"]
            write(account, "trade-delete", id=row_id, confirm=str(row_id))
        else:
            analytics.refresh_trade_round_trips(account.market, account.history)
    assert call(account) == original


def test_first_tag_checks_matching_ledger_and_rejects_missing_members(account):
    import sqlite3
    write(account, **BUY)
    with sqlite3.connect(account.market) as conn:
        conn.execute("DELETE FROM trade_executions")
    view = call(account)
    with pytest.raises(WorkspaceError) as exc:
        write(account, "trade-tags", id=view["trips"][0]["id"], strategy="甲", mistake="", note="")
    assert (exc.value.status, exc.value.code) == (409, "tag_conflict")
    assert call(account) == view


def test_column_override_trim_or_reject(account):
    import base64
    csv = "成交日期,证券代码,买卖标志,成交均价,实际价,成交数量\n20240108,600001,买入,1,2,100\n"
    data = dict(extension="csv",file=base64.b64encode(csv.encode()).decode())
    write(account, "trade-import", **data, columns={"price":" 实际价 "})
    assert call(account)["executions"][0]["price"] == 2
    with pytest.raises(WorkspaceError):
        write(account, "trade-import", **data, columns={"price":"不存在"})


def test_post_exit_batch_uses_one_connection_for_100_trips(account, monkeypatch):
    import pandas as pd
    from src.storage.duckdb_core import get_history_connection, init_history_db
    from src.trade_importer import build_execution_record

    init_history_db(account.history)
    rows = []
    for i in range(100):
        for side, day in (("BUY", "20240108"), ("SELL", "20240109")):
            rows.append(dict(id=len(rows)+1, **build_execution_record(
                trade_date=day, trade_time="09:30:00", code=str(600001+i), side=side,
                price=10, quantity=100, name="合成")))
    with get_history_connection(account.history) as db:
        db.execute("INSERT INTO daily_bars(trade_date,code,high) VALUES "
                   "('20240109','600001',50),('20240110','600001',11),('20240111','600001',12),"
                   "('20240112','600001',11),('20240115','600001',14)")
    calls = []
    def counted(*a, **kw):
        calls.append(1)
        return get_history_connection(*a, **kw)
    monkeypatch.setattr(trade_ledger, "get_history_connection", counted)
    trips = trade_ledger._enrich_trips(pd.DataFrame(rows), {}, {}, account.history)
    assert len(calls) == 1 and len(trips) == 100
    assert trips[0]["post_exit_3d_max_pct"] == 20 and trips[1]["post_exit_3d_max_pct"] is None


def test_trip_review_is_read_only_and_bound_to_current_revision(account, monkeypatch):
    assert "trade-review" in Workspace.posts and "trade-review" not in Workspace.writes
    with pytest.raises(WorkspaceError) as missing:
        call(account, "trade-review", id=1, revision="empty")
    assert missing.value.status == 409 and not account.market.exists()
    write(account, **BUY)
    original = call(account)
    selected = original["trips"][0]
    opened = call(account, "trade-review", id=selected["id"], revision=original["revision"])
    assert opened["result"]["state"] == "open" and opened["result"]["netPnl"] is None
    write(account, **dict(BUY, side="SELL", trade_date="2024-01-09", price=12))
    write(account, **dict(BUY, trade_date="2024-01-10", price=11))
    view = call(account)
    with pytest.raises(WorkspaceError) as stale:
        call(account, "trade-review", id=selected["id"], revision=original["revision"])
    assert stale.value.status == 409
    monkeypatch.setattr(account, "check_write", lambda: pytest.fail("unexpected write"))
    closed = next(t for t in view["trips"] if t["status"] == "CLOSED")
    review = call(account, "trade-review", id=closed["id"], revision=view["revision"])
    assert review["revision"] == view["revision"] and review["code"] == BUY["code"]
    assert review["execution"]["state"] == "matched"
    assert [row["day"] for row in review["execution"]["rows"]] == ["20240108", "20240109"]
    assert review["result"]["netPnl"] == 198 and review["result"]["fees"] == 2
    assert all(key not in str(review) for key in ["私有备注", "trip_key", "order_id", "review_note", "exec_hash"])
    assert call(account)["revision"] == view["revision"]


def test_trip_review_hides_unmatched_results(account):
    import sqlite3
    write(account, **BUY)
    write(account, **dict(BUY, side="SELL", trade_date="2024-01-09", price=12))
    with sqlite3.connect(account.market) as conn:
        conn.execute("UPDATE trade_round_trips SET buy_qty=buy_qty+1")
    view = call(account)
    review = call(account, "trade-review", id=view["trips"][0]["id"], revision=view["revision"])
    assert review["execution"] == {"state": "unknown", "rows": []}
    assert review["result"]["state"] == "unknown" and review["result"]["netPnl"] is None


def test_trip_review_partial_sale_and_real_zero_remain_distinct(account):
    write(account, **dict(BUY, fees=0))
    write(account, **dict(BUY, trade_date="2024-01-09", side="SELL", fees=0))
    write(account, **dict(BUY, trade_date="2024-01-10"))
    write(account, **dict(BUY, trade_date="2024-01-11", side="SELL", quantity=150))
    view = call(account)
    last, first = view["trips"]
    zero = call(account, "trade-review", id=first["id"], revision=view["revision"])
    assert zero["result"]["state"] == "closed" and zero["result"]["netPnl"] == 0
    partial = call(account, "trade-review", id=last["id"], revision=view["revision"])
    assert partial["execution"]["state"] == "partial"
    sale = partial["execution"]["rows"][-1]
    assert sale["quantity"] == 150 and sale["matchedQuantity"] == 100
    assert partial["result"]["reason"] == "membership" and partial["result"]["netPnl"] is None
