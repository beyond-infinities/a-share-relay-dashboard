from __future__ import annotations

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_frontend_is_a_separate_vite_typescript_app():
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    assert package["scripts"]["build"] == "tsc -b && vite build"
    assert "react" in package["dependencies"]
    assert "echarts" in package["dependencies"]
    assert (ROOT / "frontend/src/App.tsx").is_file()
    assert (ROOT / "frontend/src/api/client.ts").is_file()
    assert (ROOT / "frontend/vite.config.ts").is_file()
    assert (ROOT / "frontend/tsconfig.json").is_file()


def test_frontend_uses_versioned_readonly_api_and_professional_chart():
    client = (ROOT / "frontend/src/api/client.ts").read_text(encoding="utf-8")
    chart = (ROOT / "frontend/src/components/ActivityStageChart.tsx").read_text(encoding="utf-8")
    deviation = (ROOT / "frontend/src/components/DeviationSpaceChart.tsx").read_text(encoding="utf-8")
    cycle = (ROOT / "frontend/src/components/CycleObservationPanel.tsx").read_text(encoding="utf-8")
    backend = (ROOT / "scripts/experience_frontend.py").read_text(encoding="utf-8")
    assert "/api/v1/home-relay" in client
    assert "echarts.init" in chart
    assert "echarts.init" in deviation
    assert "双层周期观察" in cycle
    assert "/api/v1/home-relay" in backend
    app = (ROOT / "frontend/src/App.tsx").read_text(encoding="utf-8")
    assert "show_first_board" in app and "board_shape" in app
