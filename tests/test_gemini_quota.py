"""Persistent quota, provider backoff, and existing-worker integration."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hushcast.db import Base
from hushcast.detection import gemini_quota, whole_episode
from hushcast.models import Episode, Feed, GeminiQuotaAttempt, GeminiQuotaHold
from hushcast.pipeline import state
from hushcast.pipeline.worker import Worker
from hushcast.settings_store import DEFAULTS
from hushcast.transcription.base import Transcript, TranscriptSegment

NOW = datetime(2026, 9, 27, 15, 0, tzinfo=UTC)


@pytest.fixture
async def quota_store(tmp_path, monkeypatch):
    path = tmp_path / "quota.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(gemini_quota, "session_factory", lambda: maker)
    clock = [NOW]
    monkeypatch.setattr(gemini_quota, "utcnow", lambda: clock[0])
    yield maker, path, clock
    await engine.dispose()


def settings(**overrides):
    return dict(DEFAULTS, **overrides)


async def count(maker):
    async with maker() as session:
        return (await session.execute(select(func.count()).select_from(GeminiQuotaAttempt))).scalar_one()


async def test_first_four_allowed_fifth_waits_then_rolling_window_expires(quota_store):
    maker, _, clock = quota_store
    limiter = gemini_quota.GeminiQuotaLimiter()
    for number in range(4):
        async with limiter.attempt(settings(), 10, 100) as attempt_id:
            assert attempt_id == number + 1
    with pytest.raises(gemini_quota.QuotaDeferred) as error:
        async with limiter.attempt(settings(), 10, 100):
            pytest.fail("fifth request was issued")
    assert error.value.ready_at == NOW + timedelta(seconds=60)
    assert await count(maker) == 4  # waiting did not consume a slot
    clock[0] += timedelta(seconds=61)
    async with limiter.attempt(settings(), 10, 100):
        pass
    assert await count(maker) == 5


async def test_daily_18_limit_survives_new_limiter_and_new_engine(quota_store):
    maker, path, clock = quota_store
    limiter = gemini_quota.GeminiQuotaLimiter()
    for _ in range(18):
        async with limiter.attempt(settings(), 10, 100):
            pass
        clock[0] += timedelta(seconds=61)
    restarted_engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    restarted_maker = async_sessionmaker(restarted_engine, expire_on_commit=False)
    original = gemini_quota.session_factory
    gemini_quota.session_factory = lambda: restarted_maker
    try:
        with pytest.raises(gemini_quota.QuotaDeferred) as error:
            async with gemini_quota.GeminiQuotaLimiter().attempt(settings(), 11, 100):
                pytest.fail("nineteenth request issued after restart")
        assert error.value.reason == "daily local budget"
        assert error.value.ready_at == gemini_quota.pacific_day(clock[0])[1]
        assert await count(restarted_maker) == 18
        with pytest.raises(gemini_quota.QuotaDeferred):
            await gemini_quota.preflight(settings(), now=clock[0])
        clock[0] = error.value.ready_at + timedelta(seconds=1)
        async with gemini_quota.GeminiQuotaLimiter().attempt(settings(), 11, 100):
            pass
        assert await count(restarted_maker) == 19
    finally:
        gemini_quota.session_factory = original
        await restarted_engine.dispose()


async def test_concurrency_one_holds_second_request(quota_store):
    maker, _, _ = quota_store
    limiter = gemini_quota.GeminiQuotaLimiter()
    entered = asyncio.Event()
    release = asyncio.Event()
    second = asyncio.Event()

    async def first():
        async with limiter.attempt(settings(), 1, 100):
            entered.set()
            await release.wait()

    async def next_request():
        async with limiter.attempt(settings(), 2, 100):
            second.set()

    a = asyncio.create_task(first())
    await entered.wait()
    b = asyncio.create_task(next_request())
    await asyncio.sleep(0)
    assert not second.is_set() and await count(maker) == 1
    release.set()
    await asyncio.gather(a, b)
    assert second.is_set() and await count(maker) == 2


def test_pacific_day_resets_at_midnight_including_dst():
    for now, expected in (
        (datetime(2026, 9, 27, 15, tzinfo=UTC), datetime(2026, 9, 28, 7, tzinfo=UTC)),
        (datetime(2026, 12, 27, 15, tzinfo=UTC), datetime(2026, 12, 28, 8, tzinfo=UTC)),
    ):
        assert gemini_quota.pacific_day(now)[1] == expected


def test_provider_429_retry_after_and_daily_metadata():
    short = httpx.Response(429, headers={"Retry-After": "95"}, json={"error": {"type": "rate_limit_exceeded"}})
    assert gemini_quota.provider_429(short, now=NOW) == (NOW + timedelta(seconds=95), "provider rate limit")
    daily = httpx.Response(429, headers={"Retry-After": "3600"}, json={"error": {
        "status": "RESOURCE_EXHAUSTED", "message": "GenerateRequestsPerDayPerProjectPerModel quota exhausted",
        "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "7200s"}],
    }})
    assert gemini_quota.provider_429(daily, now=NOW) == (
        gemini_quota.pacific_day(NOW)[1], "provider daily quota"
    )
    later = httpx.Response(429, headers={"Retry-After": "90000"}, json={"error": {
        "type": "quota_exceeded"
    }})
    assert gemini_quota.provider_429(later, now=NOW)[0] == NOW + timedelta(seconds=90000)


async def test_provider_hold_is_persistent_and_preflight_stops_work(quota_store):
    maker, _, clock = quota_store
    async with maker() as session:
        session.add(GeminiQuotaHold(id=1, not_before=NOW + timedelta(hours=4), reason="provider daily quota"))
        await session.commit()
    with pytest.raises(gemini_quota.QuotaDeferred) as error:
        await gemini_quota.preflight(settings())
    assert error.value.ready_at == NOW + timedelta(hours=4)
    assert await count(maker) == 0
    clock[0] += timedelta(hours=4, seconds=1)
    await gemini_quota.preflight(settings())


async def test_worker_waits_before_download_and_requeues_once(quota_store, monkeypatch):
    maker, _, clock = quota_store
    from hushcast.pipeline import worker as worker_module

    async with maker() as session:
        session.add(Feed(id=1, slug="show", source_url="https://example.test/feed", title="Show"))
        session.add(Episode(id=2, feed_id=1, guid="stable", title="Episode",
                            source_enclosure_url="https://example.test/audio", status=state.QUEUED))
        await session.commit()
    monkeypatch.setattr(worker_module, "session_factory", lambda: maker)
    monkeypatch.setattr(worker_module.settings_store, "get_all", lambda _session: _settings_async())
    monkeypatch.setattr(worker_module, "get_config", lambda: SimpleNamespace())
    monkeypatch.setattr(worker_module, "utcnow", lambda: clock[0])
    calls = []

    async def forbidden(_ctx):
        calls.append("download/Whisper")

    monkeypatch.setattr(worker_module.download, "run", forbidden)
    async with maker() as session:
        session.add(GeminiQuotaHold(id=1, not_before=NOW + timedelta(hours=4), reason="provider daily quota"))
        await session.commit()
    worker = Worker()
    await worker._process(2)
    async with maker() as session:
        episode = await session.get(Episode, 2)
        assert episode.status == state.WAITING_QUOTA and episode.retry_count == 0
        assert episode.quota_ready_at == NOW + timedelta(hours=4)
    assert not calls and await count(maker) == 0
    assert await worker.wake_quota_waiters() == 0
    clock[0] += timedelta(hours=4, seconds=1)
    monkeypatch.setattr(worker_module, "utcnow", lambda: clock[0])
    assert await asyncio.gather(worker.wake_quota_waiters(), worker.wake_quota_waiters()) == [1, 0]
    assert worker.queue.qsize() == 1
    async with maker() as session:
        assert (await session.get(Episode, 2)).status == state.QUEUED


async def _settings_async():
    return settings(ad_detection_mode="whole_episode")


async def test_already_transcribed_episode_is_reusable(tmp_path):
    from hushcast.pipeline.steps.transcribe import load_transcript, run

    path = tmp_path / "2.json"
    transcript = Transcript(language="en", duration=1, segments=[TranscriptSegment(text="Hello", start=0, end=1)])
    path.write_text(__import__("json").dumps(transcript.to_json_dict()))
    ctx = SimpleNamespace(transcript_path=path, original_path=None, log=[])
    assert load_transcript(ctx) is not None
    await run(ctx)
    assert ctx.log == ["transcribe skipped: transcript already on disk"]


async def test_oversized_request_fails_before_http(quota_store, tmp_path, monkeypatch):
    key = tmp_path / "key"
    key.write_text("placeholder")
    transcript = Transcript(language="en", duration=1, segments=[TranscriptSegment(text="a " * 1000, start=0, end=1)])
    config = settings(whole_episode_llm_api_key_file=str(key), gemini_tokens_per_minute=100)
    with pytest.raises(whole_episode.WholeEpisodeDetectionError, match="TPM safety limit"):
        await whole_episode.detect_whole_episode(transcript, "Show", "Episode", config)


async def test_attempt_metadata_and_provider_hold_update(quota_store):
    maker, _, _ = quota_store
    async with gemini_quota.GeminiQuotaLimiter().attempt(settings(), 2, 100) as attempt_id:
        await gemini_quota.complete_attempt(attempt_id, status_code=429, actual_tokens=None,
                                           outcome="HTTP 429", hold_until=NOW + timedelta(hours=2),
                                           hold_reason="provider daily quota")
    async with maker() as session:
        row = await session.get(GeminiQuotaAttempt, attempt_id)
        hold = await session.get(GeminiQuotaHold, 1)
        assert row.status_code == 429 and row.estimated_tokens == 100
        assert hold.not_before == NOW + timedelta(hours=2)


@pytest.mark.parametrize("response_status", [200, 429, 500, 502, 503, 504])
async def test_real_detection_path_counts_each_http_attempt(quota_store, tmp_path, monkeypatch, response_status):
    maker, _, clock = quota_store
    key = tmp_path / "key"
    key.write_text("placeholder")
    sent = []
    sleeps = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def post(self, *_args, **_kwargs):
            sent.append(1)
            if response_status == 200 or len(sent) == 2:
                content = json.dumps({"remove": [], "protected_keep": []})
                return httpx.Response(200, json={"choices": [{"message": {"content": content},
                                                              "finish_reason": "stop"}],
                                                 "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                                           "total_tokens": 15}})
            if response_status == 429:
                return httpx.Response(429, headers={"Retry-After": "3600"},
                                      json={"error": {"type": "rate_limit_exceeded"}})
            return httpx.Response(response_status)

    monkeypatch.setattr(whole_episode.httpx, "AsyncClient", lambda **_: Client())

    async def no_sleep(seconds):
        sleeps.append(seconds)
        clock[0] += timedelta(seconds=seconds)

    config = settings(whole_episode_llm_api_key_file=str(key))
    transcript = Transcript(language="en", duration=1,
                            segments=[TranscriptSegment(text="Hello", start=0, end=1)])
    if response_status == 429:
        with pytest.raises(gemini_quota.QuotaDeferred) as error:
            await whole_episode.detect_whole_episode(transcript, "Show", "Episode", config,
                                                     episode_id=2, sleep=no_sleep)
        assert error.value.ready_at == NOW + timedelta(hours=1)
        assert len(sent) == 1 and await count(maker) == 1 and not sleeps
    else:
        selected, kept, rejected = await whole_episode.detect_whole_episode(
            transcript, "Show", "Episode", config, episode_id=2, sleep=no_sleep)
        assert not selected and not kept and not rejected
        assert len(sent) == (1 if response_status == 200 else 2)
        assert await count(maker) == len(sent)
        assert sleeps == ([] if response_status == 200 else [10])


async def test_daily_exhaustion_makes_no_http_request(quota_store, tmp_path, monkeypatch):
    maker, _, _ = quota_store
    async with maker() as session:
        for index in range(18):
            session.add(GeminiQuotaAttempt(episode_id=index + 1, model="gemini-3.8-flash",
                                           attempted_at=NOW - timedelta(minutes=index + 1),
                                           estimated_tokens=100))
        await session.commit()
    key = tmp_path / "key"
    key.write_text("placeholder")

    class NoClient:
        def __init__(self, **_):
            pytest.fail("Gemini HTTP client created despite exhausted daily quota")

    monkeypatch.setattr(whole_episode.httpx, "AsyncClient", NoClient)
    transcript = Transcript(language="en", duration=1,
                            segments=[TranscriptSegment(text="Hello", start=0, end=1)])
    with pytest.raises(gemini_quota.QuotaDeferred):
        await whole_episode.detect_whole_episode(transcript, "Show", "Episode",
                                                 settings(whole_episode_llm_api_key_file=str(key)))
    assert await count(maker) == 18
