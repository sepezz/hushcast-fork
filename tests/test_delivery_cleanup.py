"""Complete delivery evidence, lifecycle coordination, and safe purge."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from hushcast import delivery
from hushcast.db import Base
from hushcast.models import AudioDeliveryObservation, Episode, Feed
from hushcast.pipeline import scheduler
from hushcast.pipeline.steps import finalize
from hushcast.serve import rss

NOW = datetime(2026, 9, 27, 15, 0, tzinfo=UTC)


def observation(**changes):
    row = {
        "method": "GET", "response_status": 200, "file_size": 100,
        "bytes_sent": 100, "response_completed": True,
        "disconnect_observed": None, "range_start": None, "range_end": None,
        "range_spans_json": None,
    }
    row.update(changes)
    return row


@pytest.mark.parametrize(("changes", "expected"), [
    ({}, True),
    ({"response_status": 206, "range_start": 0, "range_end": 99}, True),
    ({"method": "HEAD", "bytes_sent": 0}, False),
    ({"response_status": 206, "range_start": 0, "range_end": 49, "bytes_sent": 50}, False),
    ({"response_status": 206, "range_start": 0, "range_end": 99, "range_spans_json": "[[0,49],[50,99]]"}, False),
    ({"response_completed": False}, False),
    ({"disconnect_observed": True}, False),
    ({"bytes_sent": 99}, False),
    ({"response_status": 416}, False),
    ({"file_size": 0, "bytes_sent": 0}, False),
])
def test_qualifying_delivery(changes, expected):
    assert delivery.qualifies(observation(**changes)) is expected


def test_several_partial_ranges_do_not_aggregate():
    assert not any(delivery.qualifies(observation(
        response_status=206, range_start=start, range_end=end, bytes_sent=50
    )) for start, end in ((0, 49), (50, 99)))


@pytest.fixture
async def store(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(delivery, "session_factory", lambda: maker)
    config = SimpleNamespace(
        original_audio_dir=tmp_path / "audio" / "original",
        processed_audio_dir=tmp_path / "audio" / "processed",
        transcripts_dir=tmp_path / "transcripts",
        cues_dir=tmp_path / "cues",
    )
    for path in vars(config).values():
        path.mkdir(parents=True)
    monkeypatch.setattr(delivery, "get_config", lambda: config)
    delivery._active.clear()
    delivery._locks.clear()
    async with maker() as session:
        session.add(Feed(id=1, slug="show", source_url="https://example.test/feed.xml", title="Show"))
        session.add(Episode(
            id=2, feed_id=1, guid="stable-guid", title="Episode",
            source_enclosure_url="https://example.test/2.mp3", status="processed",
            processed_path=str(config.processed_audio_dir / "2.mp3"),
            original_path=str(config.original_audio_dir / "2.mp3"),
        ))
        await session.commit()
    yield maker, config, db_path
    delivery._active.clear()
    delivery._locks.clear()
    await engine.dispose()


def add_observation(session, number, when, **changes):
    values = observation(**changes)
    session.add(AudioDeliveryObservation(
        id=number, episode_id=2, request_id=f"request-{number}",
        started_at=when - timedelta(seconds=1), completed_at=when,
        **values,
    ))


async def test_record_keeps_earliest_delivery(store):
    maker, _, _ = store
    await delivery.record_delivered_at(2, NOW)
    await delivery.record_delivered_at(2, NOW + timedelta(minutes=5))
    await delivery.record_delivered_at(2, NOW - timedelta(minutes=1))
    async with maker() as session:
        assert (await session.get(Episode, 2)).delivered_at == NOW - timedelta(minutes=1)


async def test_reconciliation_ignores_head_and_partial_then_backfills(store):
    maker, _, _ = store
    async with maker() as session:
        add_observation(session, 1, NOW - timedelta(minutes=3), method="HEAD", bytes_sent=0)
        add_observation(session, 2, NOW - timedelta(minutes=2), response_status=206,
                        range_start=0, range_end=49, bytes_sent=50)
        add_observation(session, 3, NOW, response_status=206,
                        range_start=0, range_end=99)
        await session.commit()
    assert await delivery.reconcile_deliveries() == 1
    assert await delivery.reconcile_deliveries() == 0
    async with maker() as session:
        assert (await session.get(Episode, 2)).delivered_at == NOW


async def test_reconciliation_ignores_previous_processing_generation(store):
    maker, _, _ = store
    async with maker() as session:
        (await session.get(Episode, 2)).processed_at = NOW
        add_observation(session, 1, NOW - timedelta(days=1))
        await session.commit()
    assert await delivery.reconcile_deliveries() == 0
    async with maker() as session:
        assert (await session.get(Episode, 2)).delivered_at is None


async def _prepare_files(store):
    maker, config, _ = store
    files = [
        config.processed_audio_dir / "2.mp3",
        config.original_audio_dir / "2.mp3",
        config.original_audio_dir / "2.upload.ogg",
        config.transcripts_dir / "2.json",
        config.transcripts_dir / "2.raw.json",
        config.cues_dir / "2.json",
    ]
    for file in files:
        file.write_bytes(b"data")
    async with maker() as session:
        (await session.get(Episode, 2)).delivered_at = NOW
        await session.commit()
    return files


async def test_grace_period_and_active_transfer_prevent_purge(store):
    maker, _, _ = store
    files = await _prepare_files(store)
    assert not await delivery.purge_episode(2, grace_minutes=60, now=NOW + timedelta(minutes=59))
    delivery.reserve_transfer(2)
    assert not await delivery.purge_episode(2, grace_minutes=60, now=NOW + timedelta(minutes=61))
    delivery.release_transfer(2)
    async with maker() as session:
        assert (await session.get(Episode, 2)).status == "processed"
    assert all(p.exists() for p in files)


async def test_purge_unpublishes_before_deleting_and_keeps_history(store, monkeypatch):
    maker, _, db_path = store
    files = await _prepare_files(store)
    original_unlink = delivery._unlink_all

    def check_order(paths):
        import sqlite3
        with sqlite3.connect(db_path) as db:
            assert db.execute("SELECT status FROM episodes WHERE id=2").fetchone()[0] == "expired"
        return original_unlink(paths)

    monkeypatch.setattr(delivery, "_unlink_all", check_order)
    assert await delivery.purge_episode(2, grace_minutes=60, now=NOW + timedelta(minutes=61))
    assert all(not p.exists() for p in files)
    async with maker() as session:
        episode = await session.get(Episode, 2)
        assert episode.status == "expired"
        assert episode.guid == "stable-guid"
        assert episode.delivery_purged_at is not None
        assert episode.delivered_at == NOW
    assert not await delivery.purge_episode(2, grace_minutes=60, now=NOW + timedelta(minutes=62))


async def test_partial_delete_failure_retries_when_expired(store, monkeypatch):
    maker, _, _ = store
    files = await _prepare_files(store)
    actual = delivery._unlink_all
    monkeypatch.setattr(delivery, "_unlink_all", lambda _paths: False)
    assert not await delivery.purge_episode(2, grace_minutes=60, now=NOW + timedelta(minutes=61))
    async with maker() as session:
        episode = await session.get(Episode, 2)
        assert episode.status == "expired" and episode.delivery_purged_at is None
    assert all(path.exists() for path in files)
    monkeypatch.setattr(delivery, "_unlink_all", actual)
    assert await delivery.purge_episode(2, grace_minutes=60, now=NOW + timedelta(minutes=62))
    assert all(not path.exists() for path in files)


async def test_missing_files_are_idempotent(store):
    maker, _, _ = store
    async with maker() as session:
        (await session.get(Episode, 2)).delivered_at = NOW
        await session.commit()
    assert await delivery.purge_episode(2, grace_minutes=60, now=NOW + timedelta(minutes=61))
    async with maker() as session:
        assert (await session.get(Episode, 2)).delivery_purged_at is not None


async def test_admitted_transfer_blocks_waiting_purge(store):
    maker, _, _ = store
    await _prepare_files(store)
    lock = delivery.episode_lock(2)
    async with lock:
        task = asyncio.create_task(delivery.purge_episode(2, grace_minutes=60, now=NOW + timedelta(minutes=61)))
        await asyncio.sleep(0)
        delivery.reserve_transfer(2)
    assert not await task
    delivery.release_transfer(2)
    async with maker() as session:
        assert (await session.get(Episode, 2)).status == "processed"


async def test_new_audio_request_after_purge_is_rejected(store, monkeypatch):
    maker, _, _ = store
    await _prepare_files(store)

    async def accepted(_session, _token):
        pass

    monkeypatch.setattr(rss, "_check_token", accepted)
    assert await delivery.purge_episode(2, grace_minutes=60, now=NOW + timedelta(minutes=61))
    scope = {"type": "http", "method": "GET", "path": "/p/tok/audio/2.mp3", "headers": []}
    async with maker() as session:
        with pytest.raises(HTTPException) as error:
            await rss.serve_audio("tok", 2, Request(scope), session)
    assert error.value.status_code == 404
    assert delivery.active_transfers(2) == 0


async def test_waiting_request_rechecks_status_after_purge_commit(store, monkeypatch):
    maker, _, _ = store
    await _prepare_files(store)

    async def token_lookup(session, _token):
        # Open a read snapshot before the route waits for its lifecycle lock.
        await session.execute(select(Feed.id))

    monkeypatch.setattr(rss, "_check_token", token_lookup)
    scope = {"type": "http", "method": "GET", "path": "/p/tok/audio/2.mp3", "headers": []}
    async with maker() as request_session:
        async with delivery.episode_lock(2):
            request = asyncio.create_task(rss.serve_audio("tok", 2, Request(scope), request_session))
            await asyncio.sleep(0)
            async with maker() as cleanup_session:
                (await cleanup_session.get(Episode, 2)).status = "expired"
                await cleanup_session.commit()
        with pytest.raises(HTTPException) as error:
            await request
    assert error.value.status_code == 404
    assert delivery.active_transfers(2) == 0


async def test_rss_excludes_purged_episode(store, monkeypatch):
    maker, _, _ = store
    await _prepare_files(store)

    async def accepted(_session, _token):
        pass

    monkeypatch.setattr(rss, "_check_token", accepted)
    monkeypatch.setattr(rss, "get_config", lambda: SimpleNamespace(public_url="https://example.test"))
    assert await delivery.purge_episode(2, grace_minutes=60, now=NOW + timedelta(minutes=61))
    async with maker() as session:
        result = await rss.serve_feed("tok", "show", session)
    assert b"<item>" not in result.body


async def test_expired_guid_prevents_rediscovery(store):
    maker, _, _ = store
    async with maker() as session:
        (await session.get(Episode, 2)).status = "expired"
        await session.commit()
    parsed = SimpleNamespace(episodes=[SimpleNamespace(guid="stable-guid")])
    async with maker() as session:
        feed = await session.get(Feed, 1)
        assert await scheduler.upsert_new_episodes(session, feed, parsed) == []
        assert len((await session.execute(select(Episode))).scalars().all()) == 1


async def test_existing_original_cleanup_does_not_touch_processed(store):
    maker, config, _ = store
    files = await _prepare_files(store)
    assert await delivery.cleanup_existing_originals([2]) == {2: True}
    assert not (config.original_audio_dir / "2.mp3").exists()
    assert not (config.original_audio_dir / "2.upload.ogg").exists()
    assert (config.processed_audio_dir / "2.mp3").exists()
    async with maker() as session:
        episode = await session.get(Episode, 2)
        assert episode.status == "processed" and episode.original_path is None
    assert files[3].exists()  # transcript remains until delivery purge


async def test_legacy_original_path_can_point_to_upload(store):
    maker, config, _ = store
    source = config.original_audio_dir / "2.mp3"
    upload = config.original_audio_dir / "2.upload.ogg"
    source.write_bytes(b"source")
    upload.write_bytes(b"upload")
    (config.processed_audio_dir / "2.mp3").write_bytes(b"processed")
    async with maker() as session:
        episode = await session.get(Episode, 2)
        episode.original_path = str(upload)
        await session.commit()
    assert await delivery.cleanup_existing_originals([2]) == {2: True}
    assert not source.exists() and not upload.exists()
    assert (config.processed_audio_dir / "2.mp3").read_bytes() == b"processed"
    async with maker() as session:
        assert (await session.get(Episode, 2)).original_path is None


@pytest.mark.parametrize("keep_originals", [False, True])
async def test_finalize_removes_upload_and_respects_original_setting(store, monkeypatch, keep_originals):
    maker, config, _ = store
    processed = config.processed_audio_dir / "2.mp3"
    original = config.original_audio_dir / "2.mp3"
    upload = config.original_audio_dir / "2.upload.ogg"
    for path in (processed, original, upload):
        path.write_bytes(b"audio")

    async def probe(_path):
        return 10.0

    monkeypatch.setattr(finalize, "session_factory", lambda: maker)
    monkeypatch.setattr(finalize.ffmpeg, "probe_duration", probe)
    ctx = SimpleNamespace(
        episode_id=2, processed_path=processed, original_path=original,
        config=config, metrics={}, log=[], settings={"keep_originals": keep_originals},
    )
    await finalize.run(ctx)
    assert processed.exists()
    assert not upload.exists()
    assert original.exists() is keep_originals


async def test_finalize_failure_keeps_source_and_upload(store):
    _, config, _ = store
    original = config.original_audio_dir / "2.mp3"
    upload = config.original_audio_dir / "2.upload.ogg"
    original.write_bytes(b"audio")
    upload.write_bytes(b"upload")
    ctx = SimpleNamespace(episode_id=2, processed_path=config.processed_audio_dir / "2.mp3")
    with pytest.raises(RuntimeError, match="processed file missing"):
        await finalize.run(ctx)
    assert original.exists() and upload.exists()
