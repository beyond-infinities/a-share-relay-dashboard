"""Exercise real requests/urllib3 body handling without opening a network connection."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPResponse
from io import BytesIO
from types import SimpleNamespace
import gzip
import json
import os

import pytest
import requests
import urllib3

from src import experience_sync, pipeline, quick_sync
from src.common.ak_http import read_ak
from src.common.http_client import http_session
from src.job_logger import JobLogRecord
from src.sync import SyncResult
from src.sync_jobs import _aggregate_step_metrics
from src.sync_meter import (active_http_meter, aggregate_traffic, download_label, measure_stages,
                            transfer_label)


def _reply(req, data, *, gzip_body=False, chunked=False, broken=False, status=200):
    """Feed urllib3 an in-memory HTTP/1.1 response with optional transfer and content codings."""
    encoded = gzip.compress(data) if gzip_body else data
    headers = f"HTTP/1.1 {status} Response\r\n"
    if status == 302:
        headers += "Location: https://example.invalid/redirect\r\n"
    if gzip_body:
        headers += "Content-Encoding: gzip\r\n"
    if chunked:
        headers += "Transfer-Encoding: chunked\r\n"
        body = b"".join(b"%x\r\n" % len(c) + c + b"\r\n" for c in (encoded[:3], encoded[3:]) if c)
        body += b"4\r\nX" if broken else b"0\r\n\r\n"
    else:
        headers += f"Content-Length: {len(encoded)}\r\n"
        body = encoded
    raw = HTTPResponse(SimpleNamespace(makefile=lambda mode: BytesIO(headers.encode() + b"\r\n" + body)), method="GET")
    raw.begin()
    wrapped = urllib3.response.HTTPResponse(body=raw, headers=dict(raw.headers), status=status,
                                            original_response=raw, preload_content=False, decode_content=False)
    return requests.adapters.HTTPAdapter().build_response(req, wrapped)


def _feed(monkeypatch, responder):
    def send(self, request, **kwargs):
        return responder(request)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)


@pytest.mark.parametrize("gzip_body,chunked", [(False, False), (False, True), (True, False), (True, True)])
def test_counts_response_payload_exactly_once(monkeypatch, gzip_body, chunked):
    data = b"market" * 2000
    _feed(monkeypatch, lambda req: _reply(req, data, gzip_body=gzip_body, chunked=chunked))
    with measure_stages() as take:
        with http_session() as session:
            r = session.get("https://example.invalid/data")
            assert r.content == data and r.text == data.decode()
        stats = take()["http_traffic"]
        assert take() == {}
    assert stats == dict(received_bytes=len(gzip.compress(data)) if gzip_body else len(data),
                         request_count=1, failures=0, decoded_fallback_bytes=0, partial_measurement=False)


def test_redirect_errors_and_failed_retries_keep_only_observed_bytes(monkeypatch):
    replies = iter([(b"jump", dict(status=302)), (b"done", {}), (b"failed", dict(status=503)),
                    (b"partial", dict(chunked=True, broken=True)), (b"", {}), None])

    def serve(req):
        pair = next(replies)
        if pair is None:
            raise requests.Timeout("private")
        return _reply(req, pair[0], **pair[1])

    _feed(monkeypatch, serve)
    with measure_stages() as take, http_session() as session:
        address = "https://example.invalid/start"
        assert session.get(address).content == b"done"
        assert session.get(address).status_code == 503
        with pytest.raises(requests.exceptions.ChunkedEncodingError):
            session.get(address)
        assert session.get(address).content == b""
        with pytest.raises(requests.Timeout):
            session.get(address)
        counts = take()
    assert "private" not in json.dumps(counts)
    assert counts["http_traffic"] == dict(received_bytes=21, request_count=6, failures=3,
                                          decoded_fallback_bytes=0, partial_measurement=True)


def test_unobservable_compression_is_separate_and_streams_are_not_consumed(monkeypatch):
    def serve(req):
        r = requests.Response()
        r.status_code = 200
        r.headers.update({"Content-Length": "100000", "Content-Encoding": "gzip"})
        r.raw = SimpleNamespace(tell=lambda: 0, stream=lambda *a, **kw: iter([b"decoded"]))
        return r

    _feed(monkeypatch, serve)
    with measure_stages() as take, http_session() as session:
        assert session.get("http://example.invalid").content == b"decoded"
        stream = session.get("http://example.invalid", stream=True)
        assert not stream._content_consumed
        assert stream.content == b"decoded"
        stats = take()
    assert stats["http_traffic"]["received_bytes"] == 0
    assert stats["http_traffic"]["decoded_fallback_bytes"] == 7
    assert "解码后 7 B 未计入" in download_label([stats])
    assert "部分计量" in transfer_label(stats)


def test_reader_transport_is_local_to_request(monkeypatch):
    import akshare as ak

    original = ak.stock_zt_pool_em
    before = dict(os.environ)
    globals_before = original.__globals__.copy()
    payload = b'{"data":{"pool":[]}}'
    _feed(monkeypatch, lambda req: _reply(req, payload, chunked=True))
    with measure_stages() as take:
        observed = []
        result = read_ak(original, bypass_proxy=True, date="20241008", observe=observed.append)
        assert result.empty and observed == [{"data": {"pool": []}}]
        assert take()["http_traffic"]["received_bytes"] == len(payload)
    assert globals_before == original.__globals__ and before == dict(os.environ)


def test_failed_redirect_does_not_persist_request_url_or_query(monkeypatch):
    from src import fetcher

    def serve(req):
        if "sensitive" in req.url:
            return _reply(req, b"failure", status=503)
        reply = _reply(req, b"redirect", status=302)
        reply.headers["Location"] = "https://example.invalid/data?token=sensitive"
        return reply

    _feed(monkeypatch, serve)
    monkeypatch.setattr(fetcher, "time", SimpleNamespace(sleep=lambda _: None))
    with measure_stages() as take:
        _, warning, failed = fetcher._retry_call(fetcher.ak.stock_zt_pool_em, "涨停池", date="20241008",
                                                 bypass_proxy=True, max_retries=2)
        metrics = take()
    assert failed and "503" in warning
    assert "sensitive" not in warning and "https" not in warning
    assert metrics["http_traffic"]["request_count"] == 4
    assert metrics["http_traffic"]["received_bytes"] == 30


def test_isolated_concurrent_jobs_and_multithreaded_f10(monkeypatch, tmp_path):
    body = b'{"ssbk":[]}'
    _feed(monkeypatch, lambda req: _reply(req, body, chunked=True, gzip_body=True))

    def run(n):
        with measure_stages() as take, http_session(bypass_proxy=bool(n % 2)) as session:
            assert session.trust_env == (n % 2 == 0)
            for _ in range(n):
                session.get("https://example.invalid")
            return take()["http_traffic"]["request_count"]

    with ThreadPoolExecutor(max_workers=3) as executor:
        assert list(executor.map(run, [1, 4, 7])) == [1, 4, 7]
    assert active_http_meter() is None
    codes = [str(i) for i in range(600001, 600013)]
    monkeypatch.setattr(pipeline, "collect_recent_active_codes", lambda **kw: codes)
    monkeypatch.setattr(pipeline, "sync_pruned_5m_bars", lambda **kw: pytest.fail("unexpected 5m"))
    report = pipeline.run_unified_sync_pipeline(
        pipeline.PipelineOptions(sync_eod=False, sync_concepts=True, refresh_trades=False),
        db_path=tmp_path / "market.db", history_db_path=tmp_path / "hist.duckdb")
    assert report.all_ok and report.steps[0].metrics["f10_new_stocks"] == len(codes)
    traffic = report.steps[0].metrics["http_traffic"]
    assert traffic["request_count"] == len(codes)
    assert traffic["received_bytes"] == len(codes) * len(gzip.compress(body))


def test_phase_attribution_on_failure_aggregation_and_legacy_safety(monkeypatch, tmp_path):
    _feed(monkeypatch, lambda req: _reply(req, b"receipt", chunked=True))

    def download(**kwargs):
        with http_session() as session:
            session.get("https://example.invalid/never-logged")
        return SyncResult(synced_dates=["20240103"])

    def stop(**kwargs):
        download()
        raise RuntimeError("failed")

    monkeypatch.setattr(pipeline, "sync_latest_n_days", download)
    monkeypatch.setattr(pipeline, "sync_benchmark_indices", lambda **kw: (0, []))
    monkeypatch.setattr(pipeline, "sync_anomaly_candidates_qfq", lambda **kw: (0, 0))
    monkeypatch.setattr(pipeline, "sync_daily_bars_today_tx", stop)
    report = pipeline.run_unified_sync_pipeline(
        pipeline.PipelineOptions(history_mode="today_tx", sync_concepts=True, refresh_trades=False),
        db_path=tmp_path / "market.db", history_db_path=tmp_path / "hist.duckdb")
    assert [s.ok for s in report.steps] == [True, False, False]
    assert "http_traffic" not in report.steps[-1].metrics
    assert _aggregate_step_metrics(report)["http_traffic"]["received_bytes"] == 14
    metrics = [s.metrics for s in report.steps]
    sdk = dict(traffic=dict(received_bytes=5, sent_bytes=7, request_count=1, connections=1,
                            timeouts=0, partial_measurement=False))
    assert "19 B" in download_label([*metrics, sdk])
    assert "private" not in transfer_label(dict(http_traffic={"received_bytes": "private"}))
    assert not aggregate_traffic([dict(traffic=dict(sdk["traffic"], sent_bytes=False))])
    old = JobLogRecord("abc12345", "title", "completed", "2024-01-01 11:12:13",
                       steps=[dict(stage="2. 日线", ok=True, metrics=sdk)])
    assert "5 B" in experience_sync._job(vars(old))["steps"][0]["transfer"]

    monkeypatch.setattr(pipeline, "get_recent_trade_dates", stop)
    report = pipeline.run_unified_sync_pipeline(
        pipeline.quick_sync_options(), target_date="20240103", db_path=tmp_path / "market.db",
        history_db_path=tmp_path / "hist.duckdb")
    job = SimpleNamespace(job_id="abc12345", status="failed", extra={}, report=report)
    result = quick_sync._result("20240103", job)
    assert result["steps"] == [] and result["warnings"] == ["calendar_unavailable"]
    assert result["downloads"]["http_traffic"]["received_bytes"] == 7
    assert "never-logged" not in json.dumps(result)
