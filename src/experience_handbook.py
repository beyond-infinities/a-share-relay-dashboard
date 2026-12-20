"""Read only the curated local handbook index. Source text never crosses the API."""
from __future__ import annotations

from datetime import date
import hashlib
import json
from pathlib import Path
import re

from src.review_files import _safe_entry
from src.review_report import _unique_fields

CATEGORIES = ("市场认知", "交易模式", "选股与入场", "仓位管理", "持有与退出", "交易纪律", "研究与假设")
ADOPTION = {"已确认", "仅限本例", "个人倾向", "个人回忆", "未采纳", "待核"}
EVIDENCE = {"个人经验", "情境讨论", "历史对照", "待验证", "待核"}
FIELDS = {"id", "category", "title", "scope", "reason", "example", "limit", "adoption",
          "evidence", "source", "revision", "digest"}
INDEX = "~~~relay-handbook-v1"
MAX_BYTES = 4 * 1024 * 1024


def _read(path: Path) -> str:
    try:
        _safe_entry(path)
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) <= MAX_BYTES:
            return raw.decode("utf-8-sig").replace("\r\n", "\n")
    except (OSError, UnicodeError):
        pass
    return ""


def _fingerprints(text: str, manual: bool) -> dict[str, str]:
    """Bind each reading note to a unique source section, excluding adjacent notes."""
    sections = {}
    marker = r"^\*\*(P\d{2,4})\s" if manual else r'^<a id="([a-z][a-z0-9-]*)"></a>[ \t]*$'
    boundary = r"^(?:<a id=|#{2,3} |\*\*P\d{2,4}\s)" if manual else r"^(?:<a id=|#{2,3} )"
    next_section = re.compile(boundary, re.M)
    for match in re.finditer(marker, text, re.M):
        start = match.start()
        # A discussion heading directly below its anchor belongs to the section.
        body = text.find("\n", match.end()) + 1
        if not manual and text.startswith(("## ", "### "), body):
            body = text.find("\n", body) + 1
        end = next_section.search(text, body or len(text))
        section = text[start:end.start() if end else len(text)].strip()
        key = match[1]
        sections[key] = "" if key in sections else hashlib.sha256(section.encode()).hexdigest()
    return sections


def _validate(row: dict) -> None:
    if (not isinstance(row, dict) or row.keys() != FIELDS
            or any(not isinstance(v, str) or len(v) > 500 or not v.isprintable() for v in row.values())
            or not re.fullmatch(r"[A-Z][A-Za-z0-9-]{1,23}", row["id"])
            or not row["title"].strip() or row["category"] not in CATEGORIES
            or row["adoption"] not in ADOPTION or row["evidence"] not in EVIDENCE
            or not re.fullmatch(r"[0-9a-f]{64}", row["digest"])):
        raise ValueError
    if row["category"] == "研究与假设" and row["adoption"] not in {"未采纳", "待核"}:
        raise ValueError
    if row["revision"] and date.fromisoformat(row["revision"]).isoformat() != row["revision"]:
        raise ValueError
    if row["source"].startswith("P"):
        if row["source"] != row["id"] or not re.fullmatch(r"P\d{2,4}", row["source"]):
            raise ValueError
    elif not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", row["source"]):
        raise ValueError


def read_handbook(root: Path) -> dict:
    result = dict(categories=list(CATEGORIES), entries=[], pending=[], status="missing")
    if root.as_posix().startswith("//") or not root.is_absolute():
        return result
    try:
        for parent in (*reversed(root.parents), root):
            _safe_entry(parent, folder=True)
    except OSError:
        return result
    discussion = _read(root / "DISCUSSIONS.local.md")
    if not discussion:
        return result
    lines = discussion.splitlines()
    if INDEX not in lines:
        return result
    try:
        start = lines.index(INDEX) + 1
        stop = lines.index("~~~", start)
        rows = json.loads("\n".join(lines[start:stop]), object_pairs_hook=_unique_fields)
        if lines.count(INDEX) != 1 or not isinstance(rows, list) or len(rows) > 256:
            raise ValueError
        for row in rows:
            _validate(row)
            for key in ("title", "scope", "reason", "example", "limit"):
                row[key] = row[key].strip()
        if len({r["id"] for r in rows}) != len(rows):
            raise ValueError
    except (ValueError, RecursionError):
        return dict(result, status="invalid")

    manual = _fingerprints(_read(root / "TRADING_PRINCIPLES.local.md"), True)
    notes = _fingerprints("\n".join(lines[:start - 1] + lines[stop + 1:]), False)
    for row in rows:
        source = row["source"]
        book = source.startswith("P")
        if (manual if book else notes).get(source) != row.pop("digest"):
            result["pending"].append(row["id"])
            continue
        row["source"] = ("交易原则手册 · " if book else "讨论档 · #") + source
        result["entries"].append(row)
    result["status"] = "ready" if rows else "missing"
    return result
