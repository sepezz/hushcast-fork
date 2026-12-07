"""Privacy-safe audio delivery evidence and episode lifecycle coordination."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select, update

from . import settings_store
from .config import get_config
from .db import session_factory
from .models import AudioDeliveryObservation, Episode, utcnow
from .notification_outbox import observe, resolve
from .pipeline import state

log = logging.getLogger(__name__)

# One Uvicorn worker serves audio and runs the scheduler. Admission and purge
# use the same per-episode lock in that process. The count remains reserved from
# route validation until the ASGI response finishes or aborts.
_locks: dict[int, asyncio.Lock] = {}
_active: dict[int, int] = {}


def episode_lock(episode_id: int) -> asyncio.Lock:
    return _locks.setdefault(episode_id, asyncio.Lock())


def reserve_transfer(episode_id: int) -> None:
    _active[episode_id] = _active.get(episode_id, 0) + 1


def release_transfer(episode_id: int) -> None:
    remaining = _active.get(episode_id, 0) - 1
    if remaining > 0:
        _active[episode_id] = remaining
    else:
        _active.pop(episode_id, None)


def active_transfers(episode_id: int) -> int:
    return _active.get(episode_id, 0)


def _field(observation: AudioDeliveryObservation | dict[str, Any], name: str) -> Any:
    return observation[name] if isinstance(observation, dict) else getattr(observation, name)


def qualifies(observation: AudioDeliveryObservation | dict[str, Any]) -> bool:
    """A single completed full response, never HEAD or aggregated ranges."""
    size = _field(observation, "file_size")
    if (
        _field(observation, "method") != "GET"
        or not _field(observation, "response_completed")
        or _field(observation, "disconnect_observed") is True
        or type(size) is not int or size <= 0
        or _field(observation, "bytes_sent") != size
    ):
        return False
    status = _field(observation, "response_status")
    if status == 200:
        return True
    return bool(
        status == 206
        and _field(observation, "range_spans_json") is None
        and _field(observation, "range_start") == 0
        and _field(observation, "range_end") == size - 1
    )


async def record_delivered_at(episode_id: int, completed_at: datetime) -> None:
    """Keep the earliest qualifying completion, including out-of-order writes."""
    async with session_factory()() as session:
        await session.execute(
            update(Episode)
            .where(
                Episode.id == episode_id,
                Episode.status == state.PROCESSED,
                or_(Episode.delivered_at.is_(None), Episode.delivered_at > completed_at),
            )
            .values(delivered_at=completed_at)
        )
        await session.commit()


async def reconcile_deliveries() -> int:
    """Backfill missing timestamps from the earliest complete observation."""
    async with session_factory()() as session:
        rows = (
            await session.execute(
                select(AudioDeliveryObservation, Episode)
                .join(Episode, AudioDeliveryObservation.episode_id == Episode.id)
                .where(
                    Episode.status == state.PROCESSED,
                    Episode.delivered_at.is_(None),
                    or_(Episode.processed_at.is_(None), AudioDeliveryObservation.completed_at >= Episode.processed_at),
                )
                .order_by(AudioDeliveryObservation.completed_at, AudioDeliveryObservation.id)
            )
        ).all()
        seen: set[int] = set()
        for observation, episode in rows:
            if episode.id not in seen and qualifies(observation):
                episode.delivered_at = observation.completed_at
                seen.add(episode.id)
        if seen:
            await session.commit()
        return len(seen)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _original_path(episode: Episode) -> Path | None:
    if not episode.original_path:
        return None
    path = Path(episode.original_path)
    root = get_config().original_audio_dir
    source_name = path.stem == str(episode.id) and path.suffix.lower() in {
        ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".mp4"
    }
    upload_name = path.name == f"{episode.id}.upload.ogg"
    if path.parent != root or not (source_name or upload_name):
        raise ValueError(f"episode {episode.id} has an unexpected original path")
    return path


def _source_paths(episode: Episode) -> list[Path]:
    """Only this episode's known enclosure names; legacy rows can point to upload."""
    root = get_config().original_audio_dir
    stored = _original_path(episode)
    candidates = [root / f"{episode.id}{ext}" for ext in (
        ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".mp4",
    )]
    candidates.append(root / f"{episode.id}.upload.ogg")
    if stored is not None and stored not in candidates:
        raise ValueError(f"episode {episode.id} has an unexpected original path")
    return candidates


def _purge_paths(episode: Episode) -> list[Path]:
    config = get_config()
    processed = config.processed_audio_dir / f"{episode.id}.mp3"
    if episode.processed_path and Path(episode.processed_path) != processed:
        raise ValueError(f"episode {episode.id} has an unexpected processed path")
    return [
        processed,
        config.transcripts_dir / f"{episode.id}.json",
        config.transcripts_dir / f"{episode.id}.raw.json",
        config.cues_dir / f"{episode.id}.json",
        *_source_paths(episode),
    ]


def _unlink_all(paths: list[Path]) -> bool:
    ok = True
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.warning("delivery cleanup could not remove %s", path.name, exc_info=True)
            ok = False
    return ok and all(not path.exists() for path in paths)


async def purge_episode(episode_id: int, *, grace_minutes: int, now: datetime | None = None) -> bool:
    """Unpublish first, then delete. Expired partial purges retry safely."""
    now = now or utcnow()
    async with episode_lock(episode_id):
        if active_transfers(episode_id):
            return False
        async with session_factory()() as session:
            episode = await session.get(Episode, episode_id)
            if episode is None or episode.delivery_purged_at is not None or episode.delivered_at is None:
                return False
            if _aware(episode.delivered_at) + timedelta(minutes=grace_minutes) > now:
                return False
            if episode.status not in (state.PROCESSED, state.EXPIRED):
                return False
            # Validate paths before unpublishing. A bad path requires review,
            # never deletion of a file outside this episode's storage slots.
            try:
                paths = _purge_paths(episode)
            except ValueError:
                log.exception("delivery cleanup rejected episode %d paths", episode_id)
                settings = await settings_store.get_all(session)
                await observe(session, kind="delivery_cleanup_failed", key=f"cleanup:{episode_id}",
                              reason="invalid_path", open_after=3,
                              subject="[Hushcast] Cleanup requires attention",
                              body=f"Episode ID: {episode_id}. Stored delivery path is invalid. Manual attention required.",
                              settings=settings)
                await session.commit()
                return False
            if episode.status == state.PROCESSED:
                state.validate_transition(episode.status, state.EXPIRED)
                episode.status = state.EXPIRED
                await session.commit()
            # The lock prevents a new route from passing validation while the
            # committed expired state is becoming visible to other sessions.
            if not _unlink_all(paths):
                settings = await settings_store.get_all(session)
                await observe(session, kind="delivery_cleanup_failed", key=f"cleanup:{episode_id}",
                              reason="file_deletion_failed", open_after=3,
                              subject="[Hushcast] Cleanup requires attention",
                              body=f"Episode ID: {episode_id}. File deletion failed on repeated sweeps. Hushcast will retry.",
                              settings=settings)
                await session.commit()
                return False
            episode.processed_path = None
            episode.original_path = None
            episode.delivery_purged_at = now
            settings = await settings_store.get_all(session)
            await resolve(session, key=f"cleanup:{episode_id}",
                          subject="[Hushcast] Cleanup recovered",
                          body=f"Episode ID: {episode_id}. Delivery cleanup completed.", settings=settings)
            await session.commit()
            log.info("delivery cleanup purged episode %d", episode_id)
            return True


async def delivery_sweep() -> dict[str, int]:
    """Maintain diagnostic delivery timestamps without expiring episodes."""
    reconciled = await reconcile_deliveries()
    if reconciled:
        log.info("delivery sweep: %d reconciled", reconciled)
    return {"reconciled": reconciled, "purged": 0}


async def cleanup_existing_originals(episode_ids: list[int]) -> dict[int, bool]:
    """One-time maintenance for known processed IDs, never their cleaned MP3s."""
    results: dict[int, bool] = {}
    for episode_id in episode_ids:
        async with session_factory()() as session:
            episode = await session.get(Episode, episode_id)
            if episode is None or episode.status != state.PROCESSED:
                results[episode_id] = False
                continue
            try:
                source_paths = _source_paths(episode)
            except ValueError:
                log.exception("original cleanup rejected episode %d path", episode_id)
                results[episode_id] = False
                continue
            ok = _unlink_all(source_paths)
            if ok and episode.original_path:
                episode.original_path = None
                await session.commit()
            results[episode_id] = ok
    return results
