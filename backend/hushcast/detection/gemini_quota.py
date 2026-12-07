"""Persistent local safety ceilings for whole-episode Gemini HTTP attempts.

The ledger records an attempt immediately before HTTP dispatch. A process
crash in that tiny gap can conservatively overcount; it cannot grant extra
quota. No transcript, URL, API key, or client identity is stored here.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select

from ..db import session_factory
from ..errors import parse_retry_after
from ..models import GeminiQuotaAttempt, GeminiQuotaHold, utcnow

log = logging.getLogger(__name__)
PACIFIC = ZoneInfo("America/Los_Angeles")
MINUTE = timedelta(seconds=60)


class QuotaDeferred(RuntimeError):
    def __init__(self, ready_at: datetime, reason: str):
        self.ready_at = ready_at
        self.reason = reason
        super().__init__(f"Waiting for Gemini quota ({reason}) until {ready_at.isoformat()}")


@dataclass(frozen=True)
class QuotaStatus:
    minute_used: int
    day_used: int
    minute_limit: int
    day_limit: int
    next_day_reset: datetime
    ready_at: datetime
    reason: str | None


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def pacific_day(now: datetime) -> tuple[datetime, datetime]:
    local = _aware(now).astimezone(PACIFIC)
    start = datetime.combine(local.date(), time.min, PACIFIC).astimezone(UTC)
    end = datetime.combine(local.date() + timedelta(days=1), time.min, PACIFIC).astimezone(UTC)
    return start, end


async def status(settings: dict[str, Any], *, now: datetime | None = None) -> QuotaStatus:
    now = _aware(now or utcnow())
    day_start, day_end = pacific_day(now)
    minute_start = now - MINUTE
    async with session_factory()() as session:
        attempts = (
            await session.execute(
                select(GeminiQuotaAttempt)
                .where(GeminiQuotaAttempt.attempted_at >= min(day_start, minute_start),
                       GeminiQuotaAttempt.attempted_at <= now)
                .order_by(GeminiQuotaAttempt.attempted_at, GeminiQuotaAttempt.id)
            )
        ).scalars().all()
        hold = await session.get(GeminiQuotaHold, 1)
    day = [a for a in attempts if _aware(a.attempted_at) >= day_start]
    minute = [a for a in attempts if _aware(a.attempted_at) > minute_start]
    ready = now
    reason = None
    if settings["gemini_quota_enabled"]:
        if len(day) >= int(settings["gemini_requests_per_day"]):
            ready, reason = day_end, "daily local budget"
        rpm = int(settings["gemini_requests_per_minute"])
        if len(minute) >= rpm:
            candidate = _aware(minute[len(minute) - rpm].attempted_at) + MINUTE
            if candidate > ready:
                ready, reason = candidate, "rolling request limit"
        ceiling = int(settings["gemini_tokens_per_minute"])
        tokens = sum(a.actual_tokens if a.actual_tokens is not None else a.estimated_tokens for a in minute)
        if tokens >= ceiling:
            remaining = tokens
            for attempt in minute:
                remaining -= attempt.actual_tokens if attempt.actual_tokens is not None else attempt.estimated_tokens
                candidate = _aware(attempt.attempted_at) + MINUTE
                if remaining < ceiling:
                    if candidate > ready:
                        ready, reason = candidate, "rolling token limit"
                    break
        if hold is not None and _aware(hold.not_before) > ready:
            ready, reason = _aware(hold.not_before), hold.reason
    return QuotaStatus(len(minute), len(day), int(settings["gemini_requests_per_minute"]),
                       int(settings["gemini_requests_per_day"]), day_end, ready, reason)


async def preflight(settings: dict[str, Any], *, now: datetime | None = None) -> None:
    """Avoid download/Whisper when a daily or long provider hold is known."""
    if not settings.get("gemini_quota_enabled", False):
        return
    now = _aware(now or utcnow())
    state = await status(settings, now=now)
    if state.reason == "daily local budget" or (
        state.reason and state.reason.startswith("provider") and state.ready_at - now > timedelta(minutes=10)
    ):
        raise QuotaDeferred(state.ready_at, state.reason)


class GeminiQuotaLimiter:
    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._admission = asyncio.Lock()
        self._active = 0

    @asynccontextmanager
    async def attempt(self, settings: dict[str, Any], episode_id: int | None,
                      estimated_tokens: int) -> AsyncIterator[int]:
        limit = int(settings["gemini_max_concurrent_requests"]) if settings["gemini_quota_enabled"] else 1
        async with self._condition:
            while self._active >= limit:
                await self._condition.wait()
            self._active += 1
        try:
            async with self._admission:
                now = utcnow()
                current = await status(settings, now=now)
                if settings["gemini_quota_enabled"]:
                    ceiling = int(settings["gemini_tokens_per_minute"])
                    if estimated_tokens > ceiling:
                        raise ValueError("whole-episode request estimate exceeds Gemini TPM safety limit")
                    if current.ready_at > now:
                        raise QuotaDeferred(current.ready_at, current.reason or "local limit")
                    # Include this request in the rolling token ceiling.
                    async with session_factory()() as session:
                        prior = (
                            await session.execute(select(GeminiQuotaAttempt).where(
                                GeminiQuotaAttempt.attempted_at > now - MINUTE,
                                GeminiQuotaAttempt.attempted_at <= now,
                            ))
                        ).scalars().all()
                    used = sum(a.actual_tokens if a.actual_tokens is not None else a.estimated_tokens for a in prior)
                    if used + estimated_tokens > ceiling:
                        remaining = used
                        ready = now
                        for old in sorted(prior, key=lambda a: a.attempted_at):
                            remaining -= old.actual_tokens if old.actual_tokens is not None else old.estimated_tokens
                            ready = _aware(old.attempted_at) + MINUTE
                            if remaining + estimated_tokens <= ceiling:
                                break
                        raise QuotaDeferred(ready, "rolling token limit")
                async with session_factory()() as session:
                    row = GeminiQuotaAttempt(
                        episode_id=episode_id, model=str(settings["whole_episode_llm_model"]),
                        attempted_at=now, estimated_tokens=estimated_tokens,
                    )
                    session.add(row)
                    await session.commit()
                    attempt_id = row.id
            yield attempt_id
        finally:
            async with self._condition:
                self._active -= 1
                self._condition.notify_all()


limiter = GeminiQuotaLimiter()


def _retry_info_seconds(details: Any) -> float | None:
    if not isinstance(details, list):
        return None
    for entry in details:
        if not isinstance(entry, dict) or not str(entry.get("@type", "")).endswith("RetryInfo"):
            continue
        value = entry.get("retryDelay")
        if isinstance(value, (int, float)) and value >= 0:
            return float(value)
        if isinstance(value, str):
            match = re.fullmatch(r"(\d+(?:\.\d+)?)s", value)
            if match:
                return float(match.group(1))
    return None


def provider_429(response: httpx.Response, *, now: datetime | None = None) -> tuple[datetime, str]:
    now = _aware(now or utcnow())
    try:
        body = response.json()
        error = body.get("error", {}) if isinstance(body, dict) else {}
        if not isinstance(error, dict):
            error = {}
    except ValueError:
        error = {}
    details = error.get("details")
    fields = [str(error.get(k, "")) for k in ("type", "status", "message")]
    if isinstance(details, list):
        fields.extend(str(d.get(k, "")) for d in details if isinstance(d, dict)
                      for k in ("reason", "quotaId", "quotaMetric", "message"))
    description = " ".join(fields).lower()
    daily = any(term in description for term in ("quota_exceeded", "per day", "daily", "rpd", "requestsperday"))
    wait = max(filter(lambda x: x is not None,
                      (parse_retry_after(response.headers), _retry_info_seconds(details))), default=0.0)
    if daily:
        return max(now + timedelta(seconds=wait), pacific_day(now)[1]), "provider daily quota"
    return now + timedelta(seconds=max(60.0, wait)), "provider rate limit"


async def complete_attempt(attempt_id: int, *, status_code: int | None, actual_tokens: int | None,
                           outcome: str, hold_until: datetime | None = None,
                           hold_reason: str | None = None) -> None:
    async with session_factory()() as session:
        row = await session.get(GeminiQuotaAttempt, attempt_id)
        if row is None:
            raise RuntimeError("Gemini quota attempt disappeared")
        row.status_code = status_code
        row.actual_tokens = actual_tokens if actual_tokens is not None and actual_tokens >= 0 else None
        row.outcome = outcome[:40]
        if hold_until is not None:
            hold = await session.get(GeminiQuotaHold, 1)
            if hold is None:
                session.add(GeminiQuotaHold(id=1, not_before=hold_until, reason=hold_reason or "provider quota"))
            elif hold_until > _aware(hold.not_before):
                hold.not_before = hold_until
                hold.reason = hold_reason or "provider quota"
        await session.commit()
