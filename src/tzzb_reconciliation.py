"""Read-only checks for manual ledger reconciliation. No account IDs are stored."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
import re
import sqlite3
from typing import Any

from src.trade_importer import compute_execution_hash

_HASH_FIELDS = {"trade_date", "trade_time", "code", "side", "price", "quantity", "amount", "order_id"}


def _require_same_account(same_account: bool) -> None:
    # Neither the executions table nor its unique key can distinguish accounts.
    if same_account is not True:
        raise ValueError("未核实为同一账户，仅可分来源核对")


def _day(value: str | None) -> str:
    if not isinstance(value, str) or len(value) != 8 or not value.isascii() or not value.isdigit():
        raise ValueError("需要明确的八位日期 YYYYMMDD")
    datetime.strptime(value, "%Y%m%d")
    return value


def money_history_start(
    conn: sqlite3.Connection,
    *,
    same_account: bool,
    end_date: str,
    requested_from: str | None = None,
    covered_through: str | None = None,
    agreed_from: str | None = None,
) -> str:
    """Return an inclusive start. Only a verified, contiguous ledger check proves coverage."""
    _require_same_account(same_account)
    end = _day(end_date)
    if requested_from is not None:
        start = _day(requested_from)
    else:
        start = _day(covered_through if covered_through is not None else agreed_from)
    if start > end:
        raise ValueError("查询起点晚于请求末日，请核对范围")
    if requested_from is not None or covered_through is None:
        return start

    pending = conn.execute(
        """
        SELECT min(trade_date) FROM trade_executions
        WHERE trade_date < ? AND source LIKE '同花顺账本MCP%'
          AND commission + stamp_duty + transfer_fee = 0
          AND notes LIKE '%待交割后核对%'
        """,
        (start,),
    ).fetchone()[0]
    return _day(pending) if pending is not None else start


def check_execution_changes(
    conn: sqlite3.Connection,
    changes: Iterable[Mapping[str, Any]],
    *,
    same_account: bool,
) -> None:
    """Validate proposed inserts and matched updates before any INSERT OR IGNORE."""
    _require_same_account(same_account)
    seen_ids: set[int] = set()
    seen_hashes: set[str] = set()
    for record in changes:
        change = dict(record)
        # The hash helper has defaults. A partial update could hide an order
        # number or fill time that remains in the database after the patch.
        if not _HASH_FIELDS.issubset(change):
            raise ValueError("请提供补全后的完整成交字段")
        order_id = change["order_id"]
        if not isinstance(order_id, str) or re.fullmatch(r"row-[0-9]+|nan", order_id.strip(), re.IGNORECASE):
            raise ValueError("委托号含占位值或类型无效，请核对原文后重算哈希")
        row_id = change.get("id")
        if row_id is not None:
            if type(row_id) is not int or row_id in seen_ids:
                raise ValueError("拟补全的原记录 ID 无效或重复")
            if not conn.execute("SELECT 1 FROM trade_executions WHERE id = ?", (row_id,)).fetchone():
                raise ValueError("待补全的原记录不存在")
            seen_ids.add(row_id)

        digest = compute_execution_hash(change)
        if digest != change.get("exec_hash"):
            raise ValueError("请按最终成交字段重算哈希")
        owner = conn.execute("SELECT id FROM trade_executions WHERE exec_hash = ?", (digest,)).fetchone()
        if digest in seen_hashes or (owner is not None and owner[0] != row_id):
            raise ValueError("成交哈希冲突，请保留分笔并单列待核")
        seen_hashes.add(digest)
