"""Private audio observations must leave FileResponse behavior and privacy intact."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from hushcast.serve import audio_delivery


@pytest.fixture
def observed_client(tmp_path, monkeypatch):
    path = tmp_path / "1.mp3"
    path.write_bytes(bytes(range(256)) * 40)
    records = []

    async def capture(values):
        records.append(values)

    monkeypatch.setattr(audio_delivery, "save_observation", capture)
    async def record_delivery(_episode_id, _completed_at):
        pass

    monkeypatch.setattr(audio_delivery, "record_delivered_at", record_delivery)
    app = FastAPI()

    @app.get("/p/SECRET-TOKEN/audio/1.mp3")
    @app.head("/p/SECRET-TOKEN/audio/1.mp3")
    async def audio(request: Request):
        return audio_delivery.ObservedAudioResponse(
            path, episode_id=1, range_header=request.headers.get("range")
        )

    with TestClient(app) as client:
        yield client, records, path


def test_head_records_no_body(observed_client):
    client, rows, _ = observed_client
    r = client.head("/p/SECRET-TOKEN/audio/1.mp3")
    assert r.status_code == 200 and r.content == b""
    assert rows[-1]["method"] == "HEAD"
    assert rows[-1]["bytes_sent"] == 0
    assert rows[-1]["response_completed"] is True


def test_full_get_and_privacy(observed_client):
    client, rows, _ = observed_client
    r = client.get(
        "/p/SECRET-TOKEN/audio/1.mp3?query-secret=NOPE",
        headers={
            "User-Agent": "PRIVATE-AGENT", "Authorization": "Bearer PRIVATE-AUTH",
            "Cookie": "secret=PRIVATE-COOKIE", "Referer": "https://example.test/PRIVATE-REFERER",
            "X-Forwarded-For": "PRIVATE-IP",
        },
    )
    assert r.status_code == 200 and len(r.content) == 10240
    row = rows[-1]
    assert row["method"] == "GET" and row["response_status"] == 200
    assert row["bytes_sent"] == 10240 and row["response_completed"] is True
    assert row["range_start"] is None and row["range_end"] is None
    assert row["file_size"] == 10240
    assert len(row["request_id"]) == 32
    assert row["started_at"] <= row["completed_at"]
    serialized = json.dumps(row, default=str)
    for forbidden in ("SECRET-TOKEN", "/p/", "query-secret", "PRIVATE-AGENT",
                      "PRIVATE-AUTH", "PRIVATE-COOKIE", "PRIVATE-REFERER", "PRIVATE-IP", "example.test"):
        assert forbidden not in serialized
    assert set(row) == {
        "episode_id", "request_id", "method", "range_start", "range_end",
        "range_spans_json", "file_size", "response_status", "bytes_sent",
        "response_completed", "disconnect_observed", "started_at", "completed_at",
    }


def test_partial_and_complete_ranges(observed_client):
    client, rows, _ = observed_client
    partial = client.get("/p/SECRET-TOKEN/audio/1.mp3", headers={"Range": "bytes=100-199"})
    full = client.get("/p/SECRET-TOKEN/audio/1.mp3", headers={"Range": "bytes=0-10239"})
    assert partial.status_code == full.status_code == 206
    assert len(partial.content) == 100 and len(full.content) == 10240
    assert (rows[-2]["range_start"], rows[-2]["range_end"], rows[-2]["bytes_sent"]) == (100, 199, 100)
    assert (rows[-1]["range_start"], rows[-1]["range_end"], rows[-1]["bytes_sent"]) == (0, 10239, 10240)


def test_invalid_range_and_sequential_ranges(observed_client):
    client, rows, _ = observed_client
    invalid = client.get("/p/SECRET-TOKEN/audio/1.mp3", headers={"Range": "bytes=999999-"})
    assert invalid.status_code == 416
    assert rows[-1]["response_status"] == 416
    assert rows[-1]["range_start"] is None
    for spec in ("bytes=0-5119", "bytes=5120-10239"):
        assert client.get("/p/SECRET-TOKEN/audio/1.mp3", headers={"Range": spec}).status_code == 206
    assert [(r["range_start"], r["range_end"]) for r in rows[-2:]] == [(0, 5119), (5120, 10239)]


def test_multipart_ranges_have_numeric_spans(observed_client):
    client, rows, _ = observed_client
    r = client.get("/p/SECRET-TOKEN/audio/1.mp3", headers={"Range": "bytes=0-3,8-11"})
    assert r.status_code == 206
    row = rows[-1]
    assert json.loads(row["range_spans_json"]) == [[0, 3], [8, 11]]
    assert row["range_start"] is None and row["range_end"] is None
    assert row["bytes_sent"] > 8  # multipart framing is included in ASGI body bytes


def test_database_failure_does_not_break_audio(observed_client, monkeypatch, caplog):
    client, _, _ = observed_client

    async def broken(_values):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(audio_delivery, "save_observation", broken)
    r = client.get("/p/SECRET-TOKEN/audio/1.mp3", headers={"Range": "bytes=0-15"})
    assert r.status_code == 206 and len(r.content) == 16
    assert "audio delivery observation" in caplog.text
    assert "SECRET-TOKEN" not in caplog.text


def test_delivery_timestamp_failure_does_not_break_audio(observed_client, monkeypatch, caplog):
    client, rows, _ = observed_client

    async def broken(_episode_id, _completed_at):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(audio_delivery, "record_delivered_at", broken)
    response = client.get("/p/SECRET-TOKEN/audio/1.mp3")
    assert response.status_code == 200 and len(response.content) == 10240
    assert rows[-1]["response_completed"] is True
    assert "delivery timestamp" in caplog.text
    assert "SECRET-TOKEN" not in caplog.text


@pytest.mark.asyncio
async def test_send_failure_marks_incomplete_and_disconnect(tmp_path, monkeypatch):
    path = tmp_path / "1.mp3"
    path.write_bytes(b"x" * 1024)
    rows = []

    async def capture(values):
        rows.append(values)

    monkeypatch.setattr(audio_delivery, "save_observation", capture)
    response = audio_delivery.ObservedAudioResponse(path, episode_id=1, range_header=None)
    scope = {"type": "http", "method": "GET", "headers": [], "extensions": {}}

    async def receive():
        await asyncio.sleep(100)

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("connection closed")

    with pytest.raises(OSError):
        await response(scope, receive, send)
    assert rows[-1]["response_completed"] is False
    assert rows[-1]["disconnect_observed"] is True
    assert rows[-1]["bytes_sent"] == 0
