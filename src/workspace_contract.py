"""Shared validation and revision values. This module must stay usable without a service or store."""
from __future__ import annotations

import hashlib
import json


class WorkspaceError(Exception):
    def __init__(self, code: str, status: int = 400, *, evidence_note: str = ""):
        self.code, self.status = code, status
        self.evidence_note = evidence_note


def require(ok, code="invalid", status=400):
    if not ok:
        raise WorkspaceError(code, status)


def version(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
