"""Read-only comparison of the selected session and its previous market session."""

from datetime import datetime
import re

from src.relay_comparison import build_comparison_payload, read_legacy
from src.relay_market_sample import load_market_sample


def load_relay_comparison(trade_date: str, db_path, history_db_path) -> dict:
    if not isinstance(trade_date, str) or not re.fullmatch("[0-9]{8}", trade_date):
        raise ValueError("invalid comparison date")
    datetime.strptime(trade_date, "%Y%m%d")
    original = read_legacy(trade_date, db_path)
    sample = load_market_sample(trade_date, history_db_path, original["previous_hint"], original["previous_codes"])
    return build_comparison_payload(trade_date, original["legacy"], sample)
