"""Client recovers unknown upload outcomes and reconnects to the same job."""
import json
from types import SimpleNamespace

import httpx
import pytest

from hushcast.errors import TranscriptionJobFailed
from hushcast.transcription import durable_jobs


@pytest.mark.asyncio
async def test_lost_upload_response_reconnects_without_duplicate_work(tmp_path, monkeypatch):
    audio = tmp_path / "test.wav"
    audio.write_bytes(b"audio")
    submissions = []
    checks = 0
    result_checks = 0
    progress = []

    async def report(value):
        progress.append(value)

    def handle(request):
        nonlocal checks, result_checks
        if request.url.path.endswith("capabilities"):
            return httpx.Response(200, json={"durable_jobs": True})
        if request.method == "POST":
            submissions.append(request)
            raise httpx.ReadTimeout("response lost", request=request)
        if request.url.path.endswith("result"):
            result_checks += 1
            if result_checks == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"text": "hello", "segments": []})
        checks += 1
        if checks == 1:
            return httpx.Response(404)
        if checks == 2:
            raise httpx.ConnectError("temporarily offline", request=request)
        if checks == 3:
            return httpx.Response(200, json={"status": "running", "stage": "aligning", "progress": 50})
        return httpx.Response(200, json={"status": "completed", "stage": "completed", "progress": 100})

    original = httpx.AsyncClient
    monkeypatch.setattr(durable_jobs.httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    monkeypatch.setattr(durable_jobs, "POLL_SECONDS", 0)
    provider = SimpleNamespace(base_url="http://whisper/v1", model="small", word_timestamps=True, _headers=lambda: {}, progress_callback=report)
    result = await durable_jobs.transcribe_job(provider, audio, {"model": "small"}, "audio/wav")
    assert result["text"] == "hello"
    assert len(submissions) == 1
    assert result_checks == 2
    assert any(item["stage"] == "reconnecting" for item in progress)
    assert any(item.get("percent") == 50 for item in progress)
    ticket = json.loads(audio.with_name(audio.name + ".whisper-job.json").read_text())
    assert ticket["accepted"] is True
    # A restarted Hushcast retrieves the completed job without uploading again.
    await durable_jobs.transcribe_job(provider, audio, {"model": "small"}, "audio/wav")
    assert len(submissions) == 1


@pytest.mark.asyncio
async def test_terminal_failure_is_not_resubmitted(tmp_path, monkeypatch):
    audio = tmp_path / "test.wav"
    audio.write_bytes(b"audio")
    original = httpx.AsyncClient

    def handle(request):
        if request.url.path.endswith("capabilities"):
            return httpx.Response(200, json={"durable_jobs": True})
        return httpx.Response(200, json={"status": "failed", "stage": "failed", "error": "alignment crashed"})

    monkeypatch.setattr(durable_jobs.httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    provider = SimpleNamespace(base_url="http://whisper/v1", model="small", word_timestamps=True, _headers=lambda: {})
    with pytest.raises(TranscriptionJobFailed, match="alignment crashed"):
        await durable_jobs.transcribe_job(provider, audio, {}, "audio/wav")


@pytest.mark.asyncio
async def test_legacy_provider_falls_back_to_synchronous_api(tmp_path, monkeypatch):
    audio = tmp_path / "test.wav"
    audio.write_bytes(b"audio")
    original = httpx.AsyncClient
    monkeypatch.setattr(durable_jobs.httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(lambda request: httpx.Response(404)), **kwargs))
    provider = SimpleNamespace(base_url="http://legacy/v1", model="small", _headers=lambda: {})
    assert await durable_jobs.transcribe_job(provider, audio, {}, "audio/wav") is None


@pytest.mark.asyncio
async def test_missing_saved_upload_is_restored_without_terminal_episode_failure(tmp_path, monkeypatch):
    audio = tmp_path / 'test.wav'
    audio.write_bytes(b'original audio')
    original = httpx.AsyncClient
    checks = 0
    uploads = []
    def handle(request):
        nonlocal checks
        if request.url.path.endswith('capabilities'):
            return httpx.Response(200,json={'durable_jobs':True})
        if request.method == 'POST':
            uploads.append(request.content)
            return httpx.Response(202,json={'status':'queued','stage':'queued'})
        if request.url.path.endswith('result'):
            return httpx.Response(200,json={'text':'Recovered','segments':[]})
        checks += 1
        if checks == 1:
            return httpx.Response(200,json={'status':'failed','stage':'failed','failure_code':'input_missing','retryable':True})
        return httpx.Response(200,json={'status':'completed','stage':'completed','progress':100})
    monkeypatch.setattr(durable_jobs.httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(handle),**kwargs))
    monkeypatch.setattr(durable_jobs,'POLL_SECONDS',0)
    provider=SimpleNamespace(base_url='http://whisper/v1',model='small',word_timestamps=True,_headers=lambda:{})
    result=await durable_jobs.transcribe_job(provider,audio,{},'audio/wav')
    assert result['text']=='Recovered'
    assert len(uploads)==1 and b'original audio' in uploads[0]
