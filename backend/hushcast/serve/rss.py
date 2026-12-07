"""Public (token-gated) feed + audio routes consumed by podcast clients."""
from __future__ import annotations

import secrets as pysecrets
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import settings_store
from ..api.deps import get_session
from ..config import get_config
from ..delivery import episode_lock, reserve_transfer
from ..episode_exclusions import matching_exclusion
from ..models import Episode, Feed
from ..pipeline import state
from ..rss.rewrite import build_feed_xml
from .audio_delivery import ObservedAudioResponse

router = APIRouter(prefix="/p", tags=["public"])


async def _check_token(session: AsyncSession, token: str) -> None:
    expected = await settings_store.ensure_feed_token(session)
    if not pysecrets.compare_digest(token, expected):
        raise HTTPException(404)  # 404 (not 403) to avoid confirming the URL scheme


@router.get("/{token}/{slug}/feed.xml")
async def serve_feed(
    token: str, slug: str, session: AsyncSession = Depends(get_session)
) -> Response:
    await _check_token(session, token)
    feed = (
        await session.execute(select(Feed).where(Feed.slug == slug))
    ).scalar_one_or_none()
    if feed is None:
        raise HTTPException(404, "feed not found")
    episodes = (
        await session.execute(
            select(Episode)
            .where(Episode.feed_id == feed.id, Episode.status == state.PROCESSED)
            .order_by(Episode.published_at.desc().nulls_last())
        )
    ).scalars().all()
    xml = build_feed_xml(
        feed, episodes, public_url=get_config().public_url, token=token
    )
    return Response(content=xml, media_type="application/rss+xml")


@router.get("/{token}/audio/{episode_id}.mp3")
@router.head("/{token}/audio/{episode_id}.mp3")
async def serve_audio(
    token: str, episode_id: int, request: Request, session: AsyncSession = Depends(get_session)
) -> ObservedAudioResponse:
    await _check_token(session, token)
    # Token lookup may have opened a read transaction before we waited on the
    # lifecycle lock. End that snapshot so the status check sees a purge that
    # committed while this request was waiting.
    await session.rollback()
    async with episode_lock(episode_id):
        episode = await session.get(Episode, episode_id)
        if episode is None or episode.status != state.PROCESSED or not episode.processed_path:
            raise HTTPException(404, "episode not available")
        feed = await session.get(Feed, episode.feed_id)
        if feed and matching_exclusion(episode.title, feed.excluded_title_phrases):
            raise HTTPException(404, "episode excluded")
        path = Path(episode.processed_path)
        if not path.exists():
            raise HTTPException(404, "audio file missing")
        # Reserve before leaving the lock. The response releases after its
        # ASGI body finishes or aborts, so purge cannot race with this request.
        response = ObservedAudioResponse(
            path, episode_id=episode_id, range_header=request.headers.get("range"),
            transfer_reserved=True,
        )
        reserve_transfer(episode_id)
        return response
