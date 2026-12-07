"""Settings API: read (masked), update, provider connection tests."""
from __future__ import annotations

import asyncio
from time import monotonic
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from .. import loglevel, settings_store
from ..config import get_config
from ..detection.llm import LLMClient
from ..notifications import deliver_email, send_test
from ..pipeline import scheduler
from ..transcription.openai_compat import build_transcriber
from .deps import get_session

router = APIRouter(prefix="/api/settings", tags=["settings"])


@router.get("")
async def get_settings(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    await settings_store.ensure_feed_token(session)
    result = settings_store.masked(await settings_store.get_all(session))
    result["smtp_password_configured"] = bool(get_config().smtp_password_file and get_config().smtp_password_file.is_file())
    return result


@router.put("")
async def put_settings(
    body: dict[str, Any], session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    if "log_level" in body:
        body["log_level"] = str(body["log_level"]).upper()
        if body["log_level"] not in loglevel.LEVELS:
            raise HTTPException(400, f"log_level must be one of {', '.join(loglevel.LEVELS)}")
    try:
        await settings_store.set_many(session, body)
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    settings = await settings_store.get_all(session)
    if "poll_interval_minutes" in body:
        scheduler.reschedule_poll(int(settings["poll_interval_minutes"]))
    if "log_level" in body:
        loglevel.apply(loglevel.effective(settings))
    result = settings_store.masked(settings)
    result["smtp_password_configured"] = bool(get_config().smtp_password_file and get_config().smtp_password_file.is_file())
    return result


@router.post("/regenerate-token")
async def regenerate_token(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    await settings_store.set_many(session, {"feed_token": ""})
    token = await settings_store.ensure_feed_token(session)
    return {"feed_token": token}


async def _effective_settings(
    session: AsyncSession, overrides: dict[str, Any] | None
) -> dict[str, Any]:
    """Stored settings overlaid with unsaved form values from the request.

    Masked secrets in the overrides mean "use the stored value".
    """
    settings = await settings_store.get_all(session)
    for key, value in (overrides or {}).items():
        if key not in settings_store.DEFAULTS:
            raise HTTPException(400, f"unknown setting: {key}")
        if key in settings_store.SECRET_KEYS and value == settings_store.MASK:
            continue
        if key == "notification_urls":
            try:
                value = settings_store.restore_notification_urls(value, settings["notification_urls"])
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        settings[key] = value
    return settings


@router.post("/test/transcription")
async def test_transcription(
    overrides: dict[str, Any] | None = None, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    settings = await _effective_settings(session, overrides)
    try:
        await build_transcriber(settings).health_check()
        return {"ok": True, "message": "transcription server reachable"}
    except Exception as exc:
        return {"ok": False, "message": str(exc)}


@router.post("/test/llm")
async def test_llm(
    overrides: dict[str, Any] | None = None, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    settings = await _effective_settings(session, overrides)
    try:
        await LLMClient(settings).health_check()
        return {"ok": True, "message": "LLM responded with valid JSON"}
    except Exception as exc:
        return {"ok": False, "message": str(exc)}


@router.post("/test/notifications")
async def test_notifications(
    overrides: dict[str, Any] | None = None, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    settings = await _effective_settings(session, overrides)
    ok, message = await send_test(settings["notification_urls"])
    return {"ok": ok, "message": message}


_test_email_lock = asyncio.Lock()
_last_test_email: float | None = None


@router.post("/test-email")
async def test_email(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    global _last_test_email
    async with _test_email_lock:
        now = monotonic()
        if _last_test_email is not None and now - _last_test_email < 60:
            raise HTTPException(429, "test_email_rate_limited")
        _last_test_email = now
    settings = await settings_store.get_all(session)
    ok, code = await deliver_email("[Hushcast] Test email", "This is a Hushcast test email.", settings)
    return {"ok": ok, "message": code}
