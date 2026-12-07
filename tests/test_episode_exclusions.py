"""Title exclusions affect discovery, manual actions, workers and served RSS."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree as ET

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hushcast.api import episodes, feeds
from hushcast.db import Base
from hushcast.episode_exclusions import matching_exclusion, normalize_exclusions
from hushcast.models import Episode, Feed
from hushcast.pipeline import scheduler, worker
from hushcast.rss.rewrite import build_feed_xml


@pytest.mark.parametrize(('title', 'rules', 'expected'), [
    ('Interview - THE SPORTS AGENTS', 'The Sports Agents\nTrailer', 'The Sports Agents'),
    ('trailer: coming soon', 'The Sports Agents\nTrailer', 'Trailer'),
    ('A normal news episode', 'The Sports Agents\nTrailer', None),
    ('A normal news episode', '\n  \n', None),
    ('Straße interview', 'STRASSE', 'STRASSE'),
    ('The Sports\u00a0Agents', 'The  Sports Agents', 'The  Sports Agents'),
    ('Episode .* literally', '.*', '.*'),
    ('Normal episode', '.*', None),
])
def test_literal_matching(title, rules, expected):
    assert matching_exclusion(title, rules) == expected


def test_normalization():
    assert normalize_exclusions(' Sports Agents \n\nSPORTS AGENTS\n Trailer ') == 'Sports Agents\nTrailer'
    assert normalize_exclusions(' \n ') is None


@pytest.fixture
async def maker(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add(Feed(id=1, slug='news', source_url='https://example.com/rss',
                         excluded_title_phrases='Sports Agents\nTrailer',
                         created_at=datetime(2026, 1, 1, tzinfo=UTC)))
        session.add(Feed(id=2, slug='other', source_url='https://example.com/other'))
        session.add(Episode(id=1, feed_id=1, guid='old', title='Interview - Sports Agents',
                            source_enclosure_url='https://example.com/old', status='processed',
                            processed_path='/kept/audio.mp3'))
        await session.commit()
    yield factory
    await engine.dispose()


async def test_discovery_skips_any_phrase_and_is_scoped(maker):
    parsed = SimpleNamespace(episodes=[SimpleNamespace(
        guid=str(i), title=title, published_at=None, description_html='',
        enclosure_url='https://example.com/audio', enclosure_type='audio/mpeg',
        enclosure_length=None, duration_s=None,
    ) for i, title in enumerate(['Normal news', 'Interview - sports agents', 'TRAILER'])])
    async with maker() as session:
        feed = await session.get(Feed, 1)
        ids = await scheduler.upsert_new_episodes(session, feed, parsed)
        assert len(ids) == 1
        assert (await session.get(Episode, ids[0])).title == 'Normal news'
        # Other podcasts have no exclusions, even when their titles match.
        other = await session.get(Feed, 2)
        session.add(Episode(feed_id=2, guid='known', title='Known', source_enclosure_url='https://example.com'))
        await session.flush()
        assert len(await scheduler.upsert_new_episodes(session, other, parsed)) == 3


async def test_existing_rss_matches_are_hidden_and_restored(maker):
    async with maker() as session:
        feed, ep = await session.get(Feed, 1), await session.get(Episode, 1)
        def items():
            return ET.fromstring(build_feed_xml(feed, [ep], public_url='https://example.com', token='test')).findall('channel/item')
        assert items() == []
        feed.excluded_title_phrases = None
        assert len(items()) == 1
        assert ep.status == 'processed'
        assert ep.processed_path == '/kept/audio.mp3'


async def test_manual_actions_block_before_artifact_changes(maker):
    async with maker() as session:
        for action in [lambda: episodes._queue_episode(session, 1, {'processed'}),
                       lambda: episodes.reprocess_episode(1, 'download', session)]:
            with pytest.raises(HTTPException) as error:
                await action()
            assert error.value.status_code == 409
        ep = await session.get(Episode, 1)
        assert ep.status == 'processed'
        assert ep.processed_path == '/kept/audio.mp3'


async def test_queued_worker_does_no_work_for_excluded_episode(maker, monkeypatch):
    async with maker() as session:
        ep = await session.get(Episode, 1)
        ep.status = 'queued'
        await session.commit()
    monkeypatch.setattr(worker, 'session_factory', lambda: maker)
    settings = AsyncMock(side_effect=AssertionError('Excluded episodes must not start processing'))
    monkeypatch.setattr(worker.settings_store, 'get_all', settings)
    await worker.Worker()._process(1)
    async with maker() as session:
        assert (await session.get(Episode, 1)).status == 'skipped'
    settings.assert_not_awaited()


async def test_api_reports_match_and_can_clear_rules(maker, monkeypatch):
    monkeypatch.setattr(feeds, '_feed_out', AsyncMock(side_effect=lambda session, feed: feed))
    async with maker() as session:
        listing = await episodes.list_episodes(1, page=1, page_size=50, session=session)
        assert listing['items'][0].excluded_by == 'Sports Agents'
        # Omitted field keeps existing rules. Explicit null clears them.
        await feeds.patch_feed(1, feeds.FeedPatch(enabled=True), session)
        assert (await session.get(Feed, 1)).excluded_title_phrases
        await feeds.patch_feed(1, feeds.FeedPatch(excluded_title_phrases=None), session)
        listing = await episodes.list_episodes(1, page=1, page_size=50, session=session)
        assert listing['items'][0].excluded_by is None


async def test_rules_changed_during_processing_stop_next_step(maker, monkeypatch):
    async with maker() as session:
        ep = await session.get(Episode, 1)
        ep.status = 'transcribing'
        await session.commit()
    monkeypatch.setattr(worker, 'session_factory', lambda: maker)
    step = AsyncMock()
    assert not await worker.Worker()._run_step(SimpleNamespace(episode_id=1), 'detect', 'detecting', step)
    step.assert_not_awaited()
    async with maker() as session:
        assert (await session.get(Episode, 1)).status == 'skipped'


async def test_excluded_failures_are_not_requeued(maker, monkeypatch):
    async with maker() as session:
        ep = await session.get(Episode, 1)
        ep.status = 'failed'
        await session.commit()
    monkeypatch.setattr(scheduler, 'session_factory', lambda: maker)
    monkeypatch.setattr(scheduler.settings_store, 'get_all', AsyncMock(return_value={'max_episode_retries': 3}))
    enqueue = AsyncMock()
    monkeypatch.setattr(scheduler.worker, 'enqueue', enqueue)
    await scheduler.requeue_failed()
    enqueue.assert_not_called()


async def test_public_audio_exclusion(maker, monkeypatch):
    from hushcast.serve import rss
    monkeypatch.setattr(rss, '_check_token', AsyncMock())
    async with maker() as session:
        with pytest.raises(HTTPException) as error:
            await rss.serve_audio('token', 1, SimpleNamespace(), session)
        assert error.value.status_code == 404
        assert error.value.detail == 'episode excluded'
