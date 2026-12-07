"""Manual ad selections survive an explicit audio rebuild in whole-episode mode."""
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hushcast.api import episodes
from hushcast.config import AppConfig
from hushcast.db import Base
from hushcast.models import Episode, Feed, Job, Segment
from hushcast.pipeline import worker
from hushcast.pipeline.steps import download, finalize
from hushcast.settings_store import DEFAULTS


@pytest.mark.parametrize("missing_original", [False, True])
@pytest.mark.parametrize("keep_originals", [False, True])
async def test_recut_preserves_manual_selection_and_skips_detection(tmp_path, monkeypatch, missing_original, keep_originals):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    config = AppConfig(config_dir=tmp_path / "config", data_dir=tmp_path / "data")
    config.ensure_dirs()
    original = config.original_audio_dir / "1.mp3"
    original.write_bytes(b"original" * 20000)
    transcript = config.transcripts_dir / "1.json"
    transcript.write_text("existing transcript")
    processed = config.processed_audio_dir / "1.mp3"
    processed.write_bytes(b"old audio")
    async with maker() as session:
        session.add(Feed(id=1, slug="test", source_url="https://example.com/feed"))
        session.add(Episode(id=1, feed_id=1, guid="one", source_enclosure_url="https://example.com/audio",
                            status="processed", original_path=str(original), processed_path=str(processed)))
        session.add(Segment(episode_id=1, start_s=30, end_s=45, category="ad", confidence=1,
                            source="manual", kept=False, reason="added manually"))
        await session.commit()
    monkeypatch.setattr(episodes, "get_config", lambda: config)
    monkeypatch.setattr(episodes.worker, "enqueue", lambda _: None)
    if missing_original:
        original.unlink()
    try:
        async with maker() as session:
            await episodes.reprocess_episode(1, "cut", session)
        monkeypatch.setattr(worker, "session_factory", lambda: maker)
        monkeypatch.setattr(worker, "get_config", lambda: config)
        monkeypatch.setattr(worker.settings_store, "get_all", AsyncMock(return_value=dict(DEFAULTS, ad_detection_mode="whole_episode", keep_originals=keep_originals)))
        monkeypatch.setattr(download, "session_factory", lambda: maker)
        monkeypatch.setattr(finalize, "session_factory", lambda: maker)
        monkeypatch.setattr(download.ffmpeg, "probe_duration", AsyncMock(return_value=120))

        async def fetch_source(ctx, url):
            assert url == "https://example.com/audio"
            original.write_bytes(b"original" * 20000)
            return original, original.stat().st_size

        fetch = AsyncMock(side_effect=fetch_source)
        monkeypatch.setattr(download, "_fetch", fetch)
        preflight = AsyncMock(side_effect=AssertionError("must not request detection quota"))
        monkeypatch.setattr(worker, "preflight", preflight)
        monkeypatch.setattr(worker, "resolve", AsyncMock())

        async def fake_cut(ctx):
            assert ctx.original_path == original
            async with maker() as session:
                segments = (await session.execute(select(Segment))).scalars().all()
                assert [(s.start_s, s.end_s, s.source) for s in segments] == [(30, 45, "manual")]
            ctx.processed_path.write_bytes(b"rebuilt audio")

        monkeypatch.setattr(worker, "FULL_PIPELINE", [
            ("download", "downloading", download.run),
            ("transcribe", "transcribing", AsyncMock(side_effect=AssertionError("must preserve transcript"))),
            ("detect", "detecting", AsyncMock(side_effect=AssertionError("must preserve corrections"))),
            ("cut", "cutting", fake_cut), ("finalize", "cutting", finalize.run),
        ])
        # A new worker reads the saved intent, as after a restart.
        await worker.Worker()._process(1)
        preflight.assert_not_awaited()
        async with maker() as session:
            ep = await session.get(Episode, 1)
            assert ep.status == "processed"
            assert ep.reprocess_from_step is None
            assert [j.step for j in (await session.execute(select(Job).order_by(Job.id))).scalars()] == ["download", "cut", "finalize"]
            assert bool(ep.original_path) == keep_originals
        assert fetch.await_count == int(missing_original)
        assert original.exists() == keep_originals
        assert transcript.read_text() == "existing transcript"
        assert processed.read_bytes() == b"rebuilt audio"
    finally:
        await engine.dispose()
