"""Temporary, privacy-limited observations for processed podcast audio only.

These are ASGI send observations, not proof that a remote client saved a file.
Uvicorn may silently accept send calls after disconnecting, and Caddy is an
additional network hop. No URL, token, path, client address, or headers persist.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from starlette.responses import FileResponse
from starlette.types import Receive, Scope, Send

from ..db import session_factory
from ..delivery import qualifies, record_delivered_at, release_transfer
from ..models import AudioDeliveryObservation, utcnow

log = logging.getLogger(__name__)
_pending_saves: set[asyncio.Task[None]] = set()


async def save_observation(values: dict[str, Any]) -> None:
    async with session_factory()() as session:
        session.add(AudioDeliveryObservation(**values))
        await session.commit()


async def _save_safely(values: dict[str, Any]) -> None:
    try:
        await save_observation(values)
    except Exception as exc:  # observation failure must never interrupt audio
        log.warning("audio delivery observation for episode %d failed (%s)", values["episode_id"], type(exc).__name__)
    if qualifies(values):
        try:
            await record_delivered_at(values["episode_id"], values["completed_at"])
        except Exception as exc:  # a later sweep can recover from the observation
            log.warning("delivery timestamp for episode %d failed (%s)", values["episode_id"], type(exc).__name__)


def _numeric_ranges(response: FileResponse, header: str | None, file_size: int) -> list[list[int]]:
    if not header:
        return []
    try:
        # Match the ranges FileResponse will actually interpret. Its end is exclusive.
        return [[start, end - 1] for start, end in response._parse_range_header(header, file_size)]
    except Exception:
        # Malformed and unsatisfiable ranges are still observed via their status.
        return []


class ObservedAudioResponse(FileResponse):
    """Count body messages from FileResponse without buffering or changing them."""

    def __init__(self, path: Path, *, episode_id: int, range_header: str | None,
                 transfer_reserved: bool = False) -> None:
        super().__init__(path, media_type="audio/mpeg", filename=f"{episode_id}.mp3")
        self.episode_id = episode_id
        self.file_size = path.stat().st_size
        self.ranges = _numeric_ranges(self, range_header, self.file_size)
        self.transfer_reserved = transfer_reserved

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        method = str(scope.get("method", "GET")).upper()
        started_at = utcnow()
        status: int | None = None
        bytes_sent = 0
        completed = False
        # NULL means we have no reliable signal, not that the client stayed connected.
        disconnect_observed: bool | None = None

        async def observed_send(message: dict[str, Any]) -> None:
            nonlocal status, bytes_sent, completed, disconnect_observed
            try:
                await send(message)
            except OSError:
                disconnect_observed = True
                raise
            if message["type"] == "http.response.start":
                status = int(message["status"])
            elif message["type"] == "http.response.body":
                if method != "HEAD":
                    bytes_sent += len(message.get("body", b""))
                if not message.get("more_body", False):
                    completed = True

        try:
            try:
                await super().__call__(scope, receive, observed_send)
            finally:
                values = {
                "episode_id": self.episode_id,
                "request_id": uuid4().hex,
                "method": method,
                "range_start": self.ranges[0][0] if len(self.ranges) == 1 else None,
                "range_end": self.ranges[0][1] if len(self.ranges) == 1 else None,
                "range_spans_json": json.dumps(self.ranges) if len(self.ranges) > 1 else None,
                "file_size": self.file_size,
                "response_status": status,
                "bytes_sent": bytes_sent,
                "response_completed": completed,
                "disconnect_observed": disconnect_observed,
                "started_at": started_at,
                "completed_at": utcnow(),
                }
                task = asyncio.create_task(_save_safely(values))
                _pending_saves.add(task)
                task.add_done_callback(_pending_saves.discard)
                # Normally finish the small DB write before returning. If the request
                # is cancelled, shield leaves the save running and audio still ends.
                await asyncio.shield(task)
        finally:
            if self.transfer_reserved:
                release_transfer(self.episode_id)
