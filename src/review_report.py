"""Read one session-authored, local review report. See DATA_CONTRACTS §3.3."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import stat
from typing import Literal

from src.config import load_local_config


_MAX_BYTES = 64 * 1024
DISCUSSION_LIMIT = 256 * 1024
SECTION_TITLES = {
    "market": "市场整体",
    "relay": "短线接力",
    "themes": "题材龙头",
    "trades": "个人交易复盘",
    "outlook": "次日思考",
}


@dataclass(frozen=True)
class ReviewReport:
    status: Literal["ready", "missing", "invalid", "date_mismatch", "unreadable"]
    sections: tuple[tuple[str, str], ...] = ()
    revision: str = ""
    trade_date: str = ""


def _valid_date(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value):
        return False
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError:
        return False
    return True


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate report field")
    return fields


def _read_local_file(root: Path, trade_date: str, *, discussion: bool = False) -> bytes:
    if root.as_posix().startswith("//"):
        raise OSError("Network path")
    folder = root / "review_reports"
    suffix = ".discussion.json" if discussion else ".json"
    path = folder / (trade_date + suffix)
    # Inspect parents first so a report directory junction can't redirect the read.
    for entry in (root, folder, path):
        info = entry.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("Reparse point")
        expected = stat.S_ISREG if entry == path else stat.S_ISDIR
        if not expected(info.st_mode):
            raise OSError("Unexpected file type")
        if entry == path and info.st_nlink != 1:
            raise OSError("Multiple links")
    with path.open("rb") as stream:
        return stream.read((DISCUSSION_LIMIT if discussion else _MAX_BYTES) + 1)


def load_review_report(trade_date: str, *, data_dir: Path | None = None) -> ReviewReport:
    """Read only the requested day. Never expose a path, exception or partial body."""
    if not _valid_date(trade_date):
        return ReviewReport("invalid")
    try:
        root = data_dir if data_dir is not None else load_local_config().data_dir
        raw = _read_local_file(root, trade_date)
        if len(raw) > _MAX_BYTES:
            return ReviewReport("invalid")
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
        if not isinstance(data, dict) or data.keys() != {"schema_version", "trade_date", *SECTION_TITLES}:
            return ReviewReport("invalid")
        version = data["schema_version"]
        if type(version) is not int or version != 1 or not _valid_date(data["trade_date"]):
            return ReviewReport("invalid")
        if data["trade_date"] != trade_date:
            return ReviewReport("date_mismatch")
        sections = []
        for key, title in SECTION_TITLES.items():
            body = data[key]
            if not isinstance(body, str) or not body.strip() or "\x00" in body:
                return ReviewReport("invalid")
            # JSON escapes can introduce lone surrogates that cannot be encoded as UTF-8.
            body.encode("utf-8")
            sections.append((title, body.strip()))
        return ReviewReport("ready", tuple(sections), hashlib.sha256(raw).hexdigest(), trade_date)
    except FileNotFoundError:
        return ReviewReport("missing")
    except OSError:
        return ReviewReport("unreadable")
    except (ValueError, RecursionError):
        return ReviewReport("invalid")
