"""Identity, time and plan version rules shared by local D10 evidence readers."""
from datetime import datetime
import re

from src.workspace_contract import require


def check_day(value):
    require(isinstance(value, str) and re.fullmatch("[0-9]{8}", value))
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError:
        require(False)
    return value


def _text(value, limit=200):
    require(type(value) is str and value and value == value.strip() and len(value) <= limit
            and all(c.isprintable() for c in value))
    value.encode("utf-8")
    return value


def _clock(value):
    require(isinstance(value, str) and re.fullmatch("[0-9]{2}:[0-9]{2}:[0-9]{2}", value))
    datetime.strptime(value, "%H:%M:%S")
    return value


def _identity(item, book):
    require(item["account"] == book["account"] and item["currency"] == book["currency"]
            and item["date"] == book["date"])


def effective_plan(plans, at):
    return next((p for p in reversed(plans) if p["source"] == "当时计划" and p["at"] < at), None)
