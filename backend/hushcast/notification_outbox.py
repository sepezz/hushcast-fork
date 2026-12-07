"""Persistent, sanitized incidents and bounded destination delivery."""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import settings_store
from .models import NotificationDelivery, NotificationIncident, utcnow
from .notifications import deliver_apprise, deliver_email

log = logging.getLogger(__name__)
_dispatch_lock = asyncio.Lock()
MAX_ATTEMPTS = 6


def safe_text(value: str, limit: int = 120) -> str:
    """Only short display text. Never send raw exception bodies or URLs."""
    value = re.sub(r"https?://\S+", "[URL omitted]", value)
    value = " ".join(value.split())
    return value[:limit]


def _enqueue(session: AsyncSession, incident: NotificationIncident, event: str,
             subject: str, body: str, settings: dict) -> None:
    title = safe_text(subject, 230)
    message = safe_text(body, 900) + f"\nReference: HUSH-{incident.id}"
    legacy_event = {"feed_failure": "feed_poll_failing",
                    "processing_failed": "episode_retries_exhausted",
                    "gemini_failed": "episode_retries_exhausted"}.get(event)
    if settings.get("notification_urls") and (
        legacy_event is None or settings.get("notification_events", {}).get(legacy_event, True)
    ):
        session.add(NotificationDelivery(incident_id=incident.id, destination_type="apprise",
                                         event_type=event, subject=title, body=message,
                                         state="pending", attempt_count=0, next_attempt_at=utcnow()))
    if settings.get("email_notifications_enabled") and settings.get("email_alert_events", {}).get(event, True):
        session.add(NotificationDelivery(incident_id=incident.id, destination_type="smtp",
                                         event_type=event, subject=title, body=message,
                                         state="pending", attempt_count=0, next_attempt_at=utcnow()))


async def observe(session: AsyncSession, *, kind: str, key: str, reason: str,
                  subject: str, body: str, settings: dict, open_after: int = 1) -> NotificationIncident:
    """Call inside the producer's transaction. No network I/O here."""
    incident = (await session.execute(select(NotificationIncident).where(
        NotificationIncident.incident_key == key
    ))).scalar_one_or_none()
    now = utcnow()
    if incident is None:
        incident = NotificationIncident(incident_type=kind, incident_key=key, status="pending",
                                        first_seen_at=now, last_seen_at=now, occurrence_count=0,
                                        safe_reason_code=reason)
        session.add(incident)
        await session.flush()
    if incident.status == "resolved":
        incident.status = "pending"
        incident.first_seen_at = now
        incident.occurrence_count = 0
        incident.resolved_at = None
    if incident.status == "pending" and kind == "whisper_unavailable" and now - incident.first_seen_at > timedelta(minutes=10):
        incident.first_seen_at = now
        incident.occurrence_count = 0
    incident.last_seen_at = now
    incident.occurrence_count += 1
    incident.safe_reason_code = reason
    if incident.status == "pending" and incident.occurrence_count >= open_after:
        incident.status = "open"
        _enqueue(session, incident, kind, subject, body, settings)
    return incident


async def resolve(session: AsyncSession, *, key: str, subject: str, body: str,
                  settings: dict) -> bool:
    incident = (await session.execute(select(NotificationIncident).where(
        NotificationIncident.incident_key == key
    ))).scalar_one_or_none()
    if incident is None:
        return False
    was_open = incident.status == "open"
    incident.status = "resolved"
    incident.resolved_at = utcnow()
    if was_open:
        _enqueue(session, incident, "recovery", subject, body, settings)
    return was_open


async def resolve_episode_failures(session: AsyncSession, episode_id: int) -> int:
    """Close historical job alerts once the episode has actually processed."""
    rows = (await session.execute(select(NotificationIncident).where(
        NotificationIncident.incident_key.like(f'episode:{episode_id}:job:%'),
        NotificationIncident.status.in_(('open','pending')),
    ))).scalars().all()
    for incident in rows:
        incident.status = 'resolved'
        incident.resolved_at = utcnow()
    return len(rows)


async def dispatch_due() -> int:
    """Single-process, bounded batch. Failed sends remain durable until exhausted."""
    if _dispatch_lock.locked():
        return 0
    from .db import session_factory

    sent = 0
    async with _dispatch_lock:
        async with session_factory()() as session:
            ids = (await session.execute(select(NotificationDelivery.id).where(
                NotificationDelivery.state.in_(("pending", "failed")),
                NotificationDelivery.attempt_count < MAX_ATTEMPTS,
                NotificationDelivery.next_attempt_at <= utcnow(),
            ).order_by(NotificationDelivery.id).limit(20))).scalars().all()
        for delivery_id in ids:
            try:
                async with session_factory()() as session:
                    delivery = await session.get(NotificationDelivery, delivery_id)
                    if delivery is None or delivery.state == "sent":
                        continue
                    settings = await settings_store.get_all(session)
                    if delivery.destination_type == "smtp":
                        ok, code = await deliver_email(delivery.subject, delivery.body, settings)
                    else:
                        ok, code = await deliver_apprise(delivery.subject, delivery.body, settings)
                    delivery.attempt_count += 1
                    delivery.last_attempt_at = utcnow()
                    if ok:
                        delivery.state = "sent"
                        delivery.sent_at = utcnow()
                        incident = await session.get(NotificationIncident, delivery.incident_id)
                        if incident is not None:
                            incident.last_sent_at = delivery.sent_at
                        sent += 1
                    else:
                        delivery.state = "failed"
                        delivery.sanitized_failure_code = code
                        delay = min(3600, 60 * 2 ** (delivery.attempt_count - 1))
                        delivery.next_attempt_at = utcnow() + timedelta(seconds=delay)
                        log.warning("notification delivery %d failed: %s", delivery.id, code)
                    await session.commit()
            except Exception:
                log.exception("notification outbox processing failed for delivery %d", delivery_id)
    return sent


async def probe_whisper_outage() -> None:
    """Only probe when an outage is open; two successes close it."""
    from .db import session_factory
    from .transcription.openai_compat import build_transcriber

    async with session_factory()() as session:
        incidents = (await session.execute(select(NotificationIncident).where(
            NotificationIncident.incident_type == "whisper_unavailable",
            NotificationIncident.status == "open",
        ))).scalars().all()
        if not incidents:
            return
        settings = await settings_store.get_all(session)
    try:
        await asyncio.wait_for(build_transcriber(settings).health_check(), timeout=35)
    except Exception:
        return
    async with session_factory()() as session:
        settings = await settings_store.get_all(session)
        for old in incidents:
            incident = await session.get(NotificationIncident, old.id)
            if incident is None or incident.status != "open":
                continue
            if incident.safe_reason_code == "recovery_1":
                await resolve(session, key=incident.incident_key,
                              subject="[Hushcast] Service recovered: Whisper",
                              body="Transcription service is reachable again. Queued episodes will resume.",
                              settings=settings)
            else:
                incident.safe_reason_code = "recovery_1"
        await session.commit()


async def check_system_warnings() -> None:
    from .config import get_config
    from .db import session_factory

    try:
        free = shutil.disk_usage(get_config().data_dir).free
        conditions = {
            "low_disk": (free < 5 * 1024**3, "Low disk space on data volume"),
            "ffmpeg_missing": (shutil.which("ffmpeg") is None, "ffmpeg is missing at runtime"),
        }
    except OSError:
        log.warning("system warning check could not inspect data volume")
        return
    async with session_factory()() as session:
        settings = await settings_store.get_all(session)
        for code, (active, summary) in conditions.items():
            key = f"system:{code}"
            if active:
                await observe(session, kind="system_warning", key=key, reason=code,
                              subject=f"[Hushcast] System warning: {code}", body=summary,
                              settings=settings, open_after=2)
            else:
                await resolve(session, key=key, subject=f"[Hushcast] System recovered: {code}",
                              body=f"Condition cleared: {code}.", settings=settings)
        await session.commit()
