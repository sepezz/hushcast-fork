"""Age retention keeps served material despite completed downloads."""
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
from hushcast.serve import rss

NOW = datetime(2026, 9, 28, 12, tzinfo=UTC)


@pytest.fixture
async def store(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    config = SimpleNamespace(
        original_audio_dir=tmp_path / "audio" / "original",
        processed_audio_dir=tmp_path / "audio" / "processed",
        transcripts_dir=tmp_path / "transcripts",
        cues_dir=tmp_path / "cues",
        public_url="https://example.test",
    )
    for directory in (config.original_audio_dir, config.processed_audio_dir,
                      config.transcripts_dir, config.cues_dir):
        directory.mkdir(parents=True)
    for module in (scheduler, delivery, rss):
        monkeypatch.setattr(module, "session_factory", lambda: maker, raising=False)
        monkeypatch.setattr(module, "get_config", lambda: config, raising=False)
    settings = {"max_kept_episodes": 0, "max_kept_days": 14, "keep_originals": False,
                "delete_after_delivery": False}

    async def get_settings(_session):
        return settings

    monkeypatch.setattr(scheduler.settings_store, "get_all", get_settings)
    async with maker() as session:
        session.add(Feed(id=1, slug="show", source_url="https://example.test/feed", title="Show"))
        for episode_id, status, age in ((1, "processed", 13), (2, "processed", 15),
                                        (3, "failed", 20)):
            session.add(Episode(
                id=episode_id, feed_id=1, guid=f"guid-{episode_id}", title=f"Episode {episode_id}",
                source_enclosure_url=f"https://example.test/{episode_id}.mp3",
                status=status, published_at=NOW - timedelta(days=age),
                processed_at=NOW - timedelta(days=age),
                processed_path=str(config.processed_audio_dir / f"{episode_id}.mp3") if status == "processed" else None,
                original_path=str(config.original_audio_dir / f"{episode_id}.mp3") if status == "failed" else None,
            ))
        await session.commit()
    for episode_id in (1, 2, 3):
        paths = (config.processed_audio_dir / f"{episode_id}.mp3",
                 config.transcripts_dir / f"{episode_id}.json",
                 config.transcripts_dir / f"{episode_id}.raw.json",
                 config.cues_dir / f"{episode_id}.json")
        for path in paths:
            path.write_bytes(b"retained")
    (config.original_audio_dir / "3.mp3").write_bytes(b"source")
    (config.original_audio_dir / "3.upload.ogg").write_bytes(b"upload")
    delivery._active.clear()
    delivery._locks.clear()
    yield maker, config, settings
    delivery._active.clear()
    delivery._locks.clear()
    await engine.dispose()


async def test_delivery_remains_diagnostic_after_repeated_gets(store):
    maker, config, settings = store
    async with maker() as session:
        for number in (1, 2):
            session.add(AudioDeliveryObservation(
                episode_id=1, request_id=f"request-{number}", method="GET",
                response_status=200, file_size=8, bytes_sent=8,
                response_completed=True, started_at=NOW + timedelta(minutes=number),
                completed_at=NOW + timedelta(minutes=number),
            ))
        await session.commit()
    assert (await delivery.delivery_sweep())["purged"] == 0
    settings["delete_after_delivery"] = True  # legacy setting cannot reactivate purge
    assert (await delivery.delivery_sweep())["purged"] == 0
    await scheduler.cleanup(now=NOW + timedelta(hours=1))
    async with maker() as session:
        episode = await session.get(Episode, 1)
        assert episode.status == "processed" and episode.delivered_at is not None
        assert len((await session.execute(select(AudioDeliveryObservation))).scalars().all()) == 2
    assert (config.processed_audio_dir / "1.mp3").exists()


async def test_age_expiry_unpublishes_before_deletion_and_preserves_history(store, monkeypatch):
    maker, config, _ = store
    actual_unlink = delivery._unlink_all

    def check_order(paths):
        import sqlite3
        with sqlite3.connect(config.original_audio_dir.parent.parent / "test.db") as conn:
            assert conn.execute("SELECT status FROM episodes WHERE id=2").fetchone()[0] == "expired"
        return actual_unlink(paths)

    monkeypatch.setattr(delivery, "_unlink_all", check_order)
    await scheduler.cleanup(now=NOW)
    async with maker() as session:
        young, old, failed = [await session.get(Episode, i) for i in (1, 2, 3)]
        assert young.status == "processed"
        assert old.status == "expired" and old.guid == "guid-2" and old.processed_path is None
        assert failed.status == "failed" and failed.guid == "guid-3"
        assert len((await session.execute(select(Episode))).scalars().all()) == 3
    assert (config.processed_audio_dir / "1.mp3").exists()
    for directory, name in ((config.processed_audio_dir, "2.mp3"),
                            (config.transcripts_dir, "2.json"),
                            (config.transcripts_dir, "2.raw.json"),
                            (config.cues_dir, "2.json")):
        assert not (directory / name).exists()
    assert (config.original_audio_dir / "3.mp3").exists()
    assert (config.original_audio_dir / "3.upload.ogg").exists()
    assert (config.transcripts_dir / "3.json").exists()


async def test_expired_audio_and_rss_are_unavailable(store, monkeypatch):
    maker, _, _ = store

    async def accepted(_session, _token):
        return None

    monkeypatch.setattr(rss, "_check_token", accepted)
    await scheduler.cleanup(now=NOW)
    async with maker() as session:
        feed = await rss.serve_feed("redacted", "show", session)
        assert b"guid-1" in feed.body and b"guid-2" not in feed.body
        scope = {"type": "http", "method": "GET", "path": "/p/redacted/audio/2.mp3", "headers": []}
        with pytest.raises(HTTPException) as error:
            await rss.serve_audio("redacted", 2, Request(scope), session)
        assert error.value.status_code == 404
        parsed = SimpleNamespace(episodes=[SimpleNamespace(guid="guid-2")])
        assert await scheduler.upsert_new_episodes(session, await session.get(Feed, 1), parsed) == []


async def test_failed_file_deletion_retries_on_later_age_sweep(store, monkeypatch):
    maker, config, _ = store
    actual_unlink = delivery._unlink_all
    monkeypatch.setattr(delivery, "_unlink_all", lambda _paths: False)
    await scheduler.cleanup(now=NOW)
    async with maker() as session:
        old = await session.get(Episode, 2)
        assert old.status == "expired" and old.processed_path is not None
    assert (config.processed_audio_dir / "2.mp3").exists()
    monkeypatch.setattr(delivery, "_unlink_all", actual_unlink)
    await scheduler.cleanup(now=NOW + timedelta(days=1))
    async with maker() as session:
        assert (await session.get(Episode, 2)).processed_path is None
    assert not (config.processed_audio_dir / "2.mp3").exists()
