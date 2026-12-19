from __future__ import annotations

import json

from scripts.experience_probe import main


def test_probe_emits_ready_payload(capsys):
    assert main(["--date", "20261219", "--show-first-board"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ready"
    assert payload["trade_date"] == "20261219"
    assert payload["relay"]["ladder"]
    assert payload["relay"]["first_board"]


def test_probe_preserves_missing_date_boundary(capsys):
    assert main(["--date", "20261218"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "missing"
    assert payload["relay"]["ladder"] == []
