"""Bounded local JSON files. Callers own schemas and lock the read-modify-write."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from src.config import LocalConfig
from src.review_report import _unique_fields

MAX_SIZE = 1024 * 1024


def _safe_entry(path: Path, *, folder=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    ordinary = stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not ordinary or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("unsafe_file")


def review_path(cfg: LocalConfig, name: str) -> Path:
    root = cfg.data_dir.absolute()
    folder = root / "review_reports"
    if root.as_posix().startswith("//") or not name or Path(name).name != name or ":" in name:
        raise OSError("invalid_path")
    for entry in (root, folder):
        _safe_entry(entry, folder=True)
    path = folder / name
    for blocked in cfg.forbidden_legacy_paths:
        if path.resolve().is_relative_to((cfg.repo_root / blocked).resolve()):
            raise OSError("forbidden_path")
    _safe_entry(path)
    _safe_entry(path.with_name(path.name + ".sync.lock"))
    return path


def read_json(path: Path) -> dict | None:
    _safe_entry(path)
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_SIZE + 1)
    except FileNotFoundError:
        return None
    if len(raw) > MAX_SIZE:
        raise ValueError("too_large")
    result = json.loads(raw.decode(), object_pairs_hook=_unique_fields)
    if not isinstance(result, dict):
        raise ValueError("invalid_record")
    return result


def encode(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def write_json(path: Path, value: dict) -> None:
    raw = encode(value)
    if len(raw) > MAX_SIZE:
        raise ValueError("too_large")
    _safe_entry(path)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if read_json(temp) != value:
                raise OSError("invalid_write")
            temp.replace(path)
            if read_json(path) != value:
                raise OSError("unverified_write")
        finally:
            stream.close()
            temp.unlink(missing_ok=True)
