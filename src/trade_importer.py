"""Broker CSV/Excel trade execution importer with adapter interface for future QMT sync."""

from __future__ import annotations

import hashlib
import io
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pandas as pd

COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "trade_date": ("成交日期", "交割日期", "发生日期", "交易日期", "委托日期", "日期", "trade_date", "date"),
    "trade_time": ("成交时间", "委托时间", "时间", "trade_time", "time"),
    "code": ("证券代码", "股票代码", "标的代码", "代码", "stock_code", "code"),
    "name": ("证券名称", "股票名称", "简称", "名称", "stock_name", "name"),
    "side": ("买卖标志", "操作", "买卖", "交易类型", "委托方向", "业务名称", "摘要", "side", "direction"),
    "price": ("成交均价", "成交价格", "成交价", "价格", "price"),
    "quantity": ("成交数量", "成交股数", "发生数量", "数量", "股数", "quantity", "qty"),
    "amount": ("成交金额", "成交额", "金额", "amount"),
    "commission": ("手续费", "佣金", "净佣金", "commission", "fee"),
    "stamp_duty": ("印花税", "stamp_duty"),
    "transfer_fee": ("过户费", "其他费", "经手费", "证管费", "规费", "transfer_fee"),
    "order_id": ("成交编号", "委托编号", "合同编号", "order_id"),
}

BUY_TOKENS = ("买入", "证券买入", "买", "buy", "b", "担保品买入", "融资买入")
SELL_TOKENS = ("卖出", "证券卖出", "卖", "sell", "s", "担保品卖出", "融券卖出")


@dataclass
class ImportParseResult:
    records: list[dict[str, Any]] = field(default_factory=list)
    skipped_rows: int = 0
    warnings: list[str] = field(default_factory=list)
    detected_columns: dict[str, str] = field(default_factory=dict)


def normalize_stock_code(raw: object) -> str:
    """Extract 6-digit A-share stock code from values like '000158.SZ', 'SH600519', or 158."""
    text = str(raw or "").strip()
    if not text or text.lower() in ("nan", "none"):
        return ""
    # Strip decimal suffix if Excel read code as float like '158.0'
    if text.endswith(".0"):
        text = text[:-2]
    match = re.search(r"(\d{1,6})", text)
    if not match:
        return ""
    return match.group(1).zfill(6)


def normalize_trade_date(raw: object) -> str:
    """Normalize date strings/timestamps to YYYYMMDD."""
    text = str(raw or "").strip()
    if not text or text.lower() in ("nan", "none", "nat"):
        return ""
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 8:
        candidate = digits[:8]
        try:
            datetime.strptime(candidate, "%Y%m%d")
            return candidate
        except ValueError:
            pass
    try:
        dt = pd.to_datetime(text)
        return dt.strftime("%Y%m%d")
    except Exception:
        return ""


def normalize_trade_time(raw: object) -> str:
    """Normalize HH:MM:SS or HHMMSS time strings."""
    text = str(raw or "").strip()
    if not text or text.lower() in ("nan", "none"):
        return ""
    if ":" in text:
        parts = text.split(":")
        if len(parts) >= 2:
            hh = parts[0].zfill(2)[:2]
            mm = parts[1].zfill(2)[:2]
            ss = (parts[2].zfill(2)[:2] if len(parts) >= 3 else "00")
            return f"{hh}:{mm}:{ss}"
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 6:
        return f"{digits[:2]}:{digits[2:4]}:{digits[4:6]}"
    if len(digits) == 4:
        return f"{digits[:2]}:{digits[2:4]}:00"
    return text


def normalize_side(raw: object) -> str | None:
    """Map Chinese/English trade side strings to BUY or SELL, returning None for non-trade rows."""
    text = str(raw or "").strip().lower()
    if not text or text in ("nan", "none"):
        return None
    for token in BUY_TOKENS:
        if text == token or token in text:
            # Guard against e.g. '新股申购' or '逆回购'
            if "逆回购" in text or "申购" in text:
                return None
            return "BUY"
    for token in SELL_TOKENS:
        if text == token or token in text:
            if "逆回购" in text:
                return None
            return "SELL"
    return None


def _to_float(val: object, default: float = 0.0) -> float:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return default if pd.isna(val) else float(val)
    text = str(val).strip().replace(",", "").replace("元", "")
    if not text or text.lower() in ("nan", "none", "--", "-"):
        return default
    try:
        return float(text)
    except ValueError:
        return default


def compute_execution_hash(record: dict[str, Any]) -> str:
    """Compute a stable deduplication hash for an execution record."""
    parts = [
        str(record.get("trade_date", "")),
        str(record.get("trade_time", "")),
        str(record.get("code", "")),
        str(record.get("side", "")),
        f"{float(record.get('price', 0.0)):.4f}",
        str(int(record.get("quantity", 0))),
        f"{float(record.get('amount', 0.0)):.2f}",
        str(record.get("order_id", "")),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def build_execution_record(
    *,
    trade_date: str,
    trade_time: str,
    code: str,
    name: str,
    side: str,
    price: float,
    quantity: int,
    amount: float | None = None,
    commission: float = 0.0,
    stamp_duty: float = 0.0,
    transfer_fee: float = 0.0,
    source: str = "csv",
    order_id: str = "",
    notes: str = "",
) -> dict[str, Any]:
    """Construct a normalized execution dictionary ready for DB insertion."""
    norm_date = normalize_trade_date(trade_date)
    norm_code = normalize_stock_code(code)
    norm_side = side.upper() if side.upper() in ("BUY", "SELL") else normalize_side(side)
    qty = abs(int(round(quantity)))
    px = abs(float(price))
    amt = abs(float(amount)) if amount and abs(float(amount)) > 0 else round(px * qty, 2)
    comm = abs(float(commission))
    stamp = abs(float(stamp_duty))
    xfer = abs(float(transfer_fee))
    fees = comm + stamp + xfer
    net_cash = -(amt + fees) if norm_side == "BUY" else (amt - fees)

    rec: dict[str, Any] = {
        "trade_date": norm_date,
        "trade_time": normalize_trade_time(trade_time),
        "code": norm_code,
        "name": str(name or "").strip(),
        "side": norm_side or "",
        "price": round(px, 4),
        "quantity": qty,
        "amount": round(amt, 2),
        "commission": round(comm, 2),
        "stamp_duty": round(stamp, 2),
        "transfer_fee": round(xfer, 2),
        "net_cash_flow": round(net_cash, 2),
        "source": source,
        "order_id": str(order_id or "").strip(),
        "notes": str(notes or "").strip(),
        "imported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    rec["exec_hash"] = compute_execution_hash(rec)
    return rec


def read_tabular_bytes(file_bytes: bytes, filename: str) -> pd.DataFrame:
    """Read CSV or Excel (including Tonghuashun GBK tab-separated .xls exports) into a DataFrame."""
    lower = filename.lower()
    if lower.endswith((".xlsx", ".xls")):
        try:
            return pd.read_excel(io.BytesIO(file_bytes), dtype=str)
        except Exception:
            # Tonghuashun often exports tab-separated GB18030 text with a '.xls' extension.
            pass

    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            text = file_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
        sep = "\t" if "\t" in text.splitlines()[0] else ","
        df = pd.read_csv(io.StringIO(text), sep=sep, dtype=str)
        if len(df.columns) >= 3:
            return df

    raise ValueError("无法识别文件编码或分隔符，请确认导出为标准 CSV 或 Excel (.xlsx/.xls) 格式。")


def detect_column_mapping(columns: list[str]) -> dict[str, str]:
    """Auto-detect broker export column names into internal field names."""
    clean_cols = {str(c).strip(): str(c) for c in columns}
    mapping: dict[str, str] = {}
    for field_name, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in clean_cols:
                mapping[field_name] = clean_cols[alias]
                break
        if field_name in mapping:
            continue
        for col_stripped, orig_col in clean_cols.items():
            if any(alias in col_stripped for alias in aliases):
                mapping[field_name] = orig_col
                break
    return mapping


class TradeSourceAdapter(ABC):
    """Abstract adapter interface so CSV/Excel today and QMT (xtquant) later share one pipeline."""

    @abstractmethod
    def load_executions(self, **kwargs: Any) -> ImportParseResult:
        """Fetch and normalize execution records from the source."""


class CSVExcelTradeAdapter(TradeSourceAdapter):
    """Parses broker CSV/Excel exports (Tonghuashun, Eastmoney, generic) into execution records."""

    def load_executions(
        self,
        *,
        file_bytes: bytes,
        filename: str,
        column_overrides: dict[str, str] | None = None,
        source_label: str = "broker_export",
    ) -> ImportParseResult:
        df = read_tabular_bytes(file_bytes, filename)
        df.columns = [str(c).strip() for c in df.columns]
        mapping = detect_column_mapping(list(df.columns))
        if column_overrides:
            for k, v in column_overrides.items():
                if v and v in df.columns:
                    mapping[k] = v

        required = ("trade_date", "code", "side", "price", "quantity")
        missing = [r for r in required if r not in mapping]
        if missing:
            raise ValueError(f"缺少必要列映射: {', '.join(missing)}（请在列映射面板手动指定）")

        result = ImportParseResult(detected_columns=mapping)
        for idx, row in df.iterrows():
            td = normalize_trade_date(row.get(mapping["trade_date"]))
            code = normalize_stock_code(row.get(mapping["code"]))
            side = normalize_side(row.get(mapping["side"]))
            price = _to_float(row.get(mapping["price"]), 0.0)
            qty = abs(int(round(_to_float(row.get(mapping["quantity"]), 0.0))))

            if not td or not code or side is None or price <= 0 or qty <= 0:
                result.skipped_rows += 1
                continue

            amt = (
                abs(_to_float(row.get(mapping["amount"]), 0.0))
                if "amount" in mapping
                else 0.0
            )
            comm = abs(_to_float(row.get(mapping["commission"]), 0.0)) if "commission" in mapping else 0.0
            stamp = abs(_to_float(row.get(mapping["stamp_duty"]), 0.0)) if "stamp_duty" in mapping else 0.0
            xfer = abs(_to_float(row.get(mapping["transfer_fee"]), 0.0)) if "transfer_fee" in mapping else 0.0
            name = str(row.get(mapping["name"], "") if "name" in mapping else "").strip()
            ttime = str(row.get(mapping["trade_time"], "") if "trade_time" in mapping else "").strip()
            oid = str(row.get(mapping["order_id"], "") if "order_id" in mapping else f"row-{idx}").strip()

            result.records.append(
                build_execution_record(
                    trade_date=td,
                    trade_time=ttime,
                    code=code,
                    name=name,
                    side=side,
                    price=price,
                    quantity=qty,
                    amount=amt if amt > 0 else None,
                    commission=comm,
                    stamp_duty=stamp,
                    transfer_fee=xfer,
                    source=source_label,
                    order_id=oid,
                )
            )
        return result


def generate_sample_csv_bytes() -> bytes:
    """Return a UTF-8-SIG CSV template demonstrating supported broker export columns."""
    sample = pd.DataFrame(
        [
            {
                "成交日期": "2026-11-26",
                "成交时间": "09:33:15",
                "证券代码": "000158",
                "证券名称": "常山北明",
                "买卖标志": "证券买入",
                "成交均价": 15.20,
                "成交数量": 1000,
                "成交金额": 15200.00,
                "手续费": 5.00,
                "印花税": 0.00,
                "过户费": 0.15,
                "成交编号": "EX0001",
            },
            {
                "成交日期": "2026-11-27",
                "成交时间": "10:05:40",
                "证券代码": "000158",
                "证券名称": "常山北明",
                "买卖标志": "证券卖出",
                "成交均价": 16.72,
                "成交数量": 1000,
                "成交金额": 16720.00,
                "手续费": 5.00,
                "印花税": 8.36,
                "过户费": 0.17,
                "成交编号": "EX0002",
            },
        ]
    )
    return sample.to_csv(index=False).encode("utf-8-sig")
