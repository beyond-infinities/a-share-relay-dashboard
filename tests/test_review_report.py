"""Local files only. Exercise the published fixtures through the real reader."""

import json
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from src.config import REPO_ROOT
from src.review_report import ReviewReport, load_review_report


DAY = "20240108"
EXAMPLE = (REPO_ROOT / "docs" / "review_report.example.json").read_bytes()


@pytest.fixture
def report_path(tmp_path):
    folder = tmp_path / "review_reports"
    folder.mkdir()
    return folder / f"{DAY}.json"


def test_missing_has_no_side_effects_and_only_selected_date_is_read(tmp_path, monkeypatch):
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(tmp_path / "config.toml"))
    monkeypatch.setenv("ASHARE_DATA_DIR", str(tmp_path))
    assert load_review_report(DAY) == ReviewReport("missing")
    assert not list(tmp_path.iterdir())
    folder = tmp_path / "review_reports"
    folder.mkdir()
    path = folder / f"{DAY}.json"
    path.write_bytes(EXAMPLE)
    before = path.stat().st_mtime_ns
    assert load_review_report("20240105") == ReviewReport("missing")
    report = load_review_report(DAY)
    assert report.status == "ready"
    assert [title for title, _ in report.sections] == ["市场整体", "短线接力", "题材龙头", "个人交易复盘", "次日思考"]
    assert "合成示例" in report.sections[0][1]
    assert "事前理由" in report.sections[-1][1] and "失效条件" in report.sections[-1][1]
    assert path.stat().st_mtime_ns == before and path.read_bytes() == EXAMPLE


def test_template_and_size_boundary(report_path, tmp_path):
    template = (REPO_ROOT / "docs" / "review_report.template.json").read_text(encoding="utf-8")
    raw = template.replace("YYYYMMDD", DAY).encode("utf-8-sig").ljust(65536)
    report_path.write_bytes(raw)
    assert load_review_report(DAY, data_dir=tmp_path).status == "ready"
    report_path.write_bytes(raw + b" ")
    assert load_review_report(DAY, data_dir=tmp_path) == ReviewReport("invalid")


def test_invalid_date_never_touches_disk(monkeypatch):
    monkeypatch.setattr("src.review_report.load_local_config", lambda: pytest.fail("unexpected lookup"))
    for bad in ("", "../20240108", "20230229", "２０２４０１０８", "20240108\n", None):
        assert load_review_report(bad) == ReviewReport("invalid")


def test_broken_reports_never_return_partial_content(tmp_path, report_path):
    for raw in (
        b"", b"\xff", b"[]", b"null", EXAMPLE[:-5], b"[" * 5000 + b"]" * 5000,
        EXAMPLE.replace(b"{", b'{"trade_date":"20240101",', 1),
    ):
        report_path.write_bytes(raw)
        assert load_review_report(DAY, data_dir=tmp_path) == ReviewReport("invalid")

    data = json.loads(EXAMPLE)
    for change in (
        {"schema_version": True}, {"schema_version": 1.0}, {"schema_version": 2},
        {"trade_date": 20240108}, {"trade_date": "20240230"}, {"extra": "private"},
        {"market": " \t\n"}, {"themes": []}, {"trades": None}, {"outlook": "\ud800"}, {"relay": "a\0b"},
    ):
        report_path.write_text(json.dumps(data | change), encoding="utf-8")
        assert load_review_report(DAY, data_dir=tmp_path) == ReviewReport("invalid")
    del data["outlook"]
    report_path.write_text(json.dumps(data), encoding="utf-8")
    assert load_review_report(DAY, data_dir=tmp_path) == ReviewReport("invalid")


def test_non_file_and_permission_error_are_local_failures(tmp_path, report_path, monkeypatch):
    report_path.mkdir()
    assert load_review_report(DAY, data_dir=tmp_path) == ReviewReport("unreadable")
    report_path.rmdir()
    report_path.write_bytes(EXAMPLE)

    def deny(*args):
        raise PermissionError("private path")

    monkeypatch.setattr(Path, "open", deny)
    assert load_review_report(DAY, data_dir=tmp_path) == ReviewReport("unreadable")


def test_reject_network_paths_and_links_before_opening_report(tmp_path, report_path, monkeypatch):
    # Simulate junctions and symlinks without needing Windows link privileges.
    original = Path.lstat

    def inspect(path):
        if path == tmp_path:
            return original(path)
        if path == report_path.parent:
            return link
        pytest.fail("Traversed a network path or a linked directory")

    monkeypatch.setattr(Path, "lstat", inspect)
    assert load_review_report(DAY, data_dir=Path("//server/share")) == ReviewReport("unreadable")
    for link in (
        SimpleNamespace(st_mode=stat.S_IFLNK),
        SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT),
    ):
        assert load_review_report(DAY, data_dir=tmp_path) == ReviewReport("unreadable")
