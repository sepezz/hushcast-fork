"""Durable incident and SMTP behavior without making network calls."""
from __future__ import annotations

import logging
import smtplib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hushcast import notification_outbox, notifications
from hushcast.db import Base
from hushcast.models import (
    Episode,
    Feed,
    NotificationDelivery,
    NotificationIncident,
    utcnow,
)
from hushcast.settings_store import (
    APPRISE_MASK,
    DEFAULTS,
    masked,
    restore_notification_urls,
)


@pytest.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'alerts.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def settings(*, email=True, apprise=False):
    return {**DEFAULTS, "email_notifications_enabled": email,
            "notification_urls": ["mock://secret"] if apprise else []}


async def test_feed_incident_threshold_dedupe_recovery_and_new_outage(factory):
    async with factory() as session:
        for n in range(1, 8):
            await notification_outbox.observe(session, kind="feed_failure", key="feed:4",
                reason="rss_fetch_failed", subject="Feed failing", body=f"Failure {n}",
                settings=settings(), open_after=5)
            await session.commit()
        incident = (await session.execute(select(NotificationIncident))).scalar_one()
        deliveries = (await session.execute(select(NotificationDelivery))).scalars().all()
        assert incident.occurrence_count == 7
        assert incident.status == "open"
        assert len(deliveries) == 1
        await notification_outbox.resolve(session, key="feed:4", subject="Feed recovered",
                                          body="Recovered", settings=settings())
        await session.commit()
        assert len((await session.execute(select(NotificationDelivery))).scalars().all()) == 2
        for _ in range(5):
            await notification_outbox.observe(session, kind="feed_failure", key="feed:4",
                reason="rss_fetch_failed", subject="Feed failing", body="Failure", settings=settings(), open_after=5)
        await session.commit()
        assert len((await session.execute(select(NotificationDelivery))).scalars().all()) == 3


async def test_disabled_email_and_independent_apprise(factory):
    async with factory() as session:
        await notification_outbox.observe(session, kind="processing_failed", key="episode:1:job:2",
            reason="processing_error", subject="Failed", body="Manual retry", settings=settings(email=False, apprise=True))
        await session.commit()
        rows = (await session.execute(select(NotificationDelivery))).scalars().all()
        assert [row.destination_type for row in rows] == ["apprise"]


async def test_successful_episode_closes_only_its_old_job_alerts(factory):
    async with factory() as session:
        for key in ['episode:12:job:1','episode:12:job:2','episode:13:job:3']:
            await notification_outbox.observe(session,kind='processing_failed',key=key,reason='transcription_failed',
                                              subject='Failed',body='Failure',settings=settings())
        await session.commit()
        count = await notification_outbox.resolve_episode_failures(session,12)
        await session.commit()
        rows=(await session.execute(select(NotificationIncident))).scalars().all()
        assert count == 2
        assert [r.status for r in rows] == ['resolved','resolved','open']
        assert len((await session.execute(select(NotificationDelivery))).scalars().all()) == 3


async def test_pending_delivery_survives_restart_and_retries(factory, monkeypatch):
    from hushcast import db

    monkeypatch.setattr(db, "session_factory", lambda: factory)

    async def current(_):
        return settings()

    monkeypatch.setattr(notification_outbox.settings_store, "get_all", current)
    attempts = []

    async def sender(*_):
        attempts.append(1)
        return (len(attempts) == 2, "sent" if len(attempts) == 2 else "smtp_timeout")

    monkeypatch.setattr(notification_outbox, "deliver_email", sender)
    async with factory() as session:
        await notification_outbox.observe(session, kind="processing_failed", key="episode:9:job:8",
            reason="processing_error", subject="Failed", body="Manual retry", settings=settings())
        await session.commit()
    assert await notification_outbox.dispatch_due() == 0
    async with factory() as session:
        delivery = (await session.execute(select(NotificationDelivery))).scalar_one()
        assert delivery.state == "failed" and delivery.attempt_count == 1
        delivery.next_attempt_at = notification_outbox.utcnow()
        await session.commit()
    assert await notification_outbox.dispatch_due() == 1
    async with factory() as session:
        delivery = (await session.execute(select(NotificationDelivery))).scalar_one()
        assert delivery.state == "sent" and delivery.sent_at is not None
    assert len(attempts) == 2


def test_safe_content_and_masked_apprise():
    assert "secret" not in notification_outbox.safe_text("Podcast https://host/private?secret=1")
    assert masked({**DEFAULTS, "notification_urls": ["mailto://user:secret@host"]})["notification_urls"] == [f"{APPRISE_MASK} #1"]
    assert restore_notification_urls([f"{APPRISE_MASK} #2", "new://target", f"{APPRISE_MASK} #1"],
                                     ["old://one", "old://two"]) == ["old://two", "new://target", "old://one"]


async def test_email_disabled_makes_no_smtp_attempt(monkeypatch):
    monkeypatch.setattr(notifications, "_send_email_sync", lambda *_: pytest.fail("SMTP attempted"))
    assert await notifications.deliver_email("Test", "Body", settings(email=False)) == (False, "smtp_not_configured")


@pytest.mark.parametrize("exception,code", [
    (smtplib.SMTPAuthenticationError(535, b"secret password"), "smtp_auth_failed"),
    (TimeoutError("secret password"), "smtp_timeout"),
])
def test_smtp_failures_sanitized(tmp_path, monkeypatch, caplog, exception, code):
    class Config:
        smtp_password_file = tmp_path / "password"

    Config.smtp_password_file.write_text("secret password")
    monkeypatch.setattr(notifications, "get_config", lambda: Config())

    class SMTP:
        def __init__(self, *_args, **_kwargs):
            self.sock = None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def starttls(self, **_kwargs):
            pass

        def login(self, *_args):
            raise exception

    monkeypatch.setattr(notifications.smtplib, "SMTP", SMTP)
    config = {**settings(), "smtp_host": "host", "smtp_port": 587,
              "smtp_security": "starttls", "smtp_username": "user",
              "smtp_from_address": "from@example.com", "smtp_to_address": "to@example.com"}
    with caplog.at_level(logging.WARNING):
        assert notifications._send_email_sync("Test", "Body", config) == (False, code)
    assert "secret password" not in caplog.text


def test_email_endpoint_auth_origin_and_rate_limit(tmp_path, monkeypatch):
    from hushcast import settings_store
    from hushcast.api import settings as settings_api
    from hushcast.config import get_config
    from hushcast.main import app

    monkeypatch.setenv("HUSHCAST_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("HUSHCAST_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HUSHCAST_AUTH", "enabled")
    get_config.cache_clear()
    settings_store.invalidate_cache()
    now = 5.0
    monkeypatch.setattr(settings_api, "monotonic", lambda: now)
    monkeypatch.setattr(settings_api, "_last_test_email", None)

    async def fake_sender(*_):
        return True, "sent"

    monkeypatch.setattr(settings_api, "deliver_email", fake_sender)
    with TestClient(app) as client:
        assert client.post("/api/settings/test-email", headers={"Origin": "http://localhost:4874"}).status_code == 401
        assert client.post("/api/settings/test-email", headers={"Origin": "https://wrong.example"}).status_code == 403
        client.post("/api/auth/setup", headers={"Origin": "http://localhost:4874"},
                    json={"username": "owner", "password": "correct horse battery"})
        first = client.post("/api/settings/test-email", headers={"Origin": "http://localhost:4874"})
        assert first.status_code == 200 and first.json() == {"ok": True, "message": "sent"}
        now = 64.0
        assert client.post("/api/settings/test-email", headers={"Origin": "http://localhost:4874"}).status_code == 429
        now = 65.0
        assert client.post("/api/settings/test-email", headers={"Origin": "http://localhost:4874"}).status_code == 200
    get_config.cache_clear()
    settings_store.invalidate_cache()


@pytest.mark.parametrize("failure,expected_status", [
    ("quota", "waiting_quota"),
    ("transient_then_success", "detecting"),
    ("transient_exhausted", "failed"),
])
async def test_step_wait_and_retry_do_not_alert_early(monkeypatch, failure, expected_status):
    from hushcast.detection.gemini_quota import QuotaDeferred
    from hushcast.models import Episode, Job
    from hushcast.pipeline import worker as worker_module

    episode = Episode(id=1, status="transcribing", retry_count=0, last_failed_step=None)
    jobs = {}
    observed = []
    calls = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, model, ident):
            return episode if model is Episode else jobs.get(ident)

        def add(self, row):
            if isinstance(row, Job):
                row.id = 1
                jobs[1] = row

        async def commit(self):
            pass

    async def record(*_, **kwargs):
        observed.append(kwargs)

    async def no_sleep(_):
        pass

    async def step(_):
        calls.append(1)
        if failure == "quota":
            raise QuotaDeferred(datetime.now(UTC) + timedelta(minutes=5), "provider rate limit")
        if failure == "transient_exhausted" or len(calls) == 1:
            raise httpx.ConnectError("unavailable")

    monkeypatch.setattr(worker_module, "session_factory", lambda: Session)
    monkeypatch.setattr(worker_module, "observe", record)
    monkeypatch.setattr(worker_module.asyncio, "sleep", no_sleep)
    ctx = SimpleNamespace(episode_id=1, episode_title="Episode", podcast_title="Show",
                          settings=dict(DEFAULTS), log=[], metrics={})
    await worker_module.Worker()._run_step(ctx, "detect", "detecting", step)
    assert episode.status == expected_status
    assert not observed


async def test_saved_transcription_failure_sends_terminal_alert(monkeypatch):
    from hushcast.errors import TranscriptionJobFailed
    from hushcast.models import Episode
    from hushcast.pipeline import worker as worker_module

    episode = Episode(id=1, status="downloading", retry_count=0, last_failed_step=None)
    jobs = {}
    observed = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, model, ident):
            return episode if model is Episode else jobs.get(ident)

        def add(self, row):
            row.id = 1
            jobs[1] = row

        async def commit(self):
            pass

    async def observe(*_, **kwargs):
        observed.append(kwargs)

    async def step(_):
        raise TranscriptionJobFailed("Whisper job failed: alignment crashed")

    monkeypatch.setattr(worker_module, "session_factory", lambda: Session)
    monkeypatch.setattr(worker_module, "observe", observe)
    ctx = SimpleNamespace(episode_id=1, episode_title="Episode", podcast_title="Show",
                          settings=dict(DEFAULTS), log=[], metrics={})
    assert not await worker_module.Worker()._run_step(ctx, "transcribe", "transcribing", step)
    assert episode.status == "failed"
    assert episode.retry_count == DEFAULTS["max_episode_retries"]
    assert len(observed) == 1
    assert observed[0]["reason"] == "transcription_failed"
    assert "alignment crashed" in observed[0]["body"]
    assert "alignment crashed" in jobs[1].error


async def test_whisper_outage_defers_episode_and_recovers(factory, monkeypatch):
    from hushcast import db
    from hushcast.pipeline import state
    from hushcast.pipeline import worker as worker_module

    monkeypatch.setattr(worker_module, "session_factory", lambda: factory)
    monkeypatch.setattr(db, "session_factory", lambda: factory)

    async def no_sleep(_):
        pass

    class Unhealthy:
        async def health_check(self):
            raise httpx.ConnectError("offline")

    monkeypatch.setattr(worker_module.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(worker_module, "build_transcriber", lambda _: Unhealthy())
    conf = {**settings(), "transcription_base_url": "http://whisper.local/v1"}
    async with factory() as session:
        feed = Feed(slug="show", source_url="https://example.test/rss", title="Show")
        session.add(feed)
        await session.flush()
        episode = Episode(feed_id=feed.id, guid="ep", title="Episode",
                          source_enclosure_url="https://example.test/audio", status=state.TRANSCRIBING)
        session.add(episode)
        await session.commit()
        episode_id = episode.id

    async def unavailable(_):
        raise httpx.ConnectError("offline")

    for run in range(3):
        async with factory() as session:
            episode = await session.get(Episode, episode_id)
            episode.status = state.TRANSCRIBING
            await session.commit()
        ctx = SimpleNamespace(episode_id=episode_id, episode_title="Episode", podcast_title="Show",
                              settings=conf, log=[], metrics={})
        await worker_module.Worker()._run_step(ctx, "transcribe", state.TRANSCRIBING, unavailable)
        async with factory() as session:
            episode = await session.get(Episode, episode_id)
            assert episode.status == (state.QUEUED if run == 2 else state.FAILED)
    async with factory() as session:
        incident = (await session.execute(select(NotificationIncident))).scalar_one()
        assert incident.incident_type == "whisper_unavailable" and incident.status == "open"
        assert len((await session.execute(select(NotificationDelivery))).scalars().all()) == 1

    class Healthy:
        async def health_check(self):
            return None

    from hushcast.transcription import openai_compat

    monkeypatch.setattr(openai_compat, "build_transcriber", lambda _: Healthy())
    async def current(_):
        return conf

    monkeypatch.setattr(notification_outbox.settings_store, "get_all", current)
    await notification_outbox.probe_whisper_outage()
    await notification_outbox.probe_whisper_outage()
    async with factory() as session:
        incident = (await session.execute(select(NotificationIncident))).scalar_one()
        assert incident.status == "resolved"
        assert len((await session.execute(select(NotificationDelivery))).scalars().all()) == 2


async def test_cleanup_three_failures_then_recovery(factory, tmp_path, monkeypatch):
    from hushcast import db, delivery
    from hushcast.pipeline import state

    monkeypatch.setattr(db, "session_factory", lambda: factory)
    monkeypatch.setattr(delivery, "session_factory", lambda: factory)
    root = tmp_path / "data"
    for part in ("original", "processed", "transcripts", "cues"):
        (root / part).mkdir(parents=True)
    config = SimpleNamespace(original_audio_dir=root / "original", processed_audio_dir=root / "processed",
                             transcripts_dir=root / "transcripts", cues_dir=root / "cues")
    monkeypatch.setattr(delivery, "get_config", lambda: config)
    conf = {**settings(), "delete_after_delivery": True, "delivery_grace_minutes": 1}

    async def current(_):
        return conf

    monkeypatch.setattr(delivery.settings_store, "get_all", current)
    async with factory() as session:
        feed = Feed(slug="show", source_url="https://example.test/rss", title="Show")
        session.add(feed)
        await session.flush()
        episode = Episode(feed_id=feed.id, guid="ep", title="Episode",
                          source_enclosure_url="https://example.test/audio", status=state.PROCESSED,
                          processed_path=str(root / "processed" / "1.mp3"),
                          delivered_at=utcnow() - timedelta(hours=2))
        session.add(episode)
        await session.commit()
        episode_id = episode.id
    monkeypatch.setattr(delivery, "_unlink_all", lambda _: False)
    for _ in range(3):
        assert await delivery.purge_episode(episode_id, grace_minutes=1) is False
    async with factory() as session:
        incident = (await session.execute(select(NotificationIncident))).scalar_one()
        assert incident.status == "open" and incident.occurrence_count == 3
        assert len((await session.execute(select(NotificationDelivery))).scalars().all()) == 1
    monkeypatch.setattr(delivery, "_unlink_all", lambda _: True)
    assert await delivery.purge_episode(episode_id, grace_minutes=1) is True
    async with factory() as session:
        incident = (await session.execute(select(NotificationIncident))).scalar_one()
        assert incident.status == "resolved"
        assert len((await session.execute(select(NotificationDelivery))).scalars().all()) == 2
