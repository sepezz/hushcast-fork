"""Push notifications for events that need a human's attention.

Delivery is via Apprise (https://github.com/caronc/apprise): users configure
one or more Apprise URLs (Discord, Slack, ntfy, email, Telegram, a generic
webhook, and ~100 other services), we just hand it a title/body. Dispatch is
fire-and-forget: a slow or broken notification target must never delay the
pipeline, so callers get a no-op on misconfiguration and errors are only
logged, never raised.
"""
from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage
from enum import StrEnum
from typing import Any

import apprise

from .config import get_config

log = logging.getLogger(__name__)

# Must use jsDelivr for hotlinking from the repo
_ICON_URL = "https://cdn.jsdelivr.net/gh/msitt/hushcast@master/frontend/public/icon-512.png"
_ASSET = apprise.AppriseAsset(
    app_id="Hushcast",
    app_desc="Self-hosted podcast ad-removal server",
    app_url="https://github.com/msitt/hushcast",
    image_url_mask=_ICON_URL,
    image_url_logo=_ICON_URL,
)


class NotificationEvent(StrEnum):
    EPISODE_RETRIES_EXHAUSTED = "episode_retries_exhausted"
    FEED_POLL_FAILING = "feed_poll_failing"


EVENT_LABELS = {
    NotificationEvent.EPISODE_RETRIES_EXHAUSTED: "Episode retries exhausted",
    NotificationEvent.FEED_POLL_FAILING: "Feed polling failing repeatedly",
}


def notify(event: NotificationEvent, title: str, body: str, settings: dict[str, Any]) -> None:
    """Fire a notification to the configured channels, if enabled. Never blocks."""
    urls = settings.get("notification_urls") or []
    events = settings.get("notification_events") or {}
    if not urls or not events.get(event.value, True):
        return
    asyncio.create_task(_send(urls, title, body))


async def _send(urls: list[str], title: str, body: str) -> None:
    try:
        apobj = _build(urls)
        if apobj:
            await apobj.async_notify(title=title, body=body)
    except Exception:
        log.exception("notification dispatch failed")


def _build(urls: list[str]) -> apprise.Apprise:
    apobj = apprise.Apprise(asset=_ASSET)
    for url in urls:
        if not apobj.add(url):
            log.warning("could not parse notification URL (check the scheme/format)")
    return apobj


async def send_test(urls: list[str]) -> tuple[bool, str]:
    """Used by the settings "Send test notification" action."""
    if not urls:
        return False, "no notification URLs configured"
    apobj = apprise.Apprise(asset=_ASSET)
    bad = sum(1 for u in urls if not apobj.add(u))
    if bad:
        return False, f"could not parse {bad} of {len(urls)} URL(s), check the scheme/format"
    try:
        ok = await apobj.async_notify(
            title="Hushcast test notification",
            body="This is a test notification from Hushcast.",
        )
        return ok, ("sent" if ok else "one or more targets rejected the notification")
    except Exception:
        log.warning("Apprise test notification failed")
        return False, "notification_delivery_failed"


async def deliver_apprise(title: str, body: str, settings: dict[str, Any]) -> tuple[bool, str]:
    urls = settings.get("notification_urls") or []
    if not urls:
        return False, "apprise_not_configured"
    try:
        ok = await asyncio.wait_for(_build(urls).async_notify(title=title, body=body), timeout=15)
        return bool(ok), "sent" if ok else "apprise_rejected"
    except TimeoutError:
        return False, "apprise_timeout"
    except Exception:
        return False, "apprise_delivery_failed"


def _send_email_sync(title: str, body: str, settings: dict[str, Any]) -> tuple[bool, str]:
    host = settings.get("smtp_host") or ""
    sender = settings.get("smtp_from_address") or ""
    recipient = settings.get("smtp_to_address") or ""
    if not host or not sender or not recipient:
        return False, "smtp_not_configured"
    security = settings.get("smtp_security")
    username = settings.get("smtp_username") or ""
    secret_path = get_config().smtp_password_file
    if username and secret_path is None:
        return False, "smtp_password_missing"
    password = ""
    if username:
        try:
            password = secret_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return False, "smtp_password_missing"
        if not password:
            return False, "smtp_password_missing"
    try:
        message = EmailMessage()
        message["Subject"] = title
        message["From"] = sender
        message["To"] = recipient
        message.set_content(body)
        port = int(settings["smtp_port"])
        smtp_class = smtplib.SMTP_SSL if security == "tls" else smtplib.SMTP
        with smtp_class(host, port, timeout=10, context=ssl.create_default_context()) if security == "tls" else smtp_class(host, port, timeout=10) as smtp:
            if smtp.sock is not None:
                smtp.sock.settimeout(10)
            if security == "starttls":
                smtp.starttls(context=ssl.create_default_context())
            if username:
                smtp.login(username, password)
            smtp.send_message(message)
        return True, "sent"
    except smtplib.SMTPAuthenticationError:
        return False, "smtp_auth_failed"
    except smtplib.SMTPRecipientsRefused:
        return False, "smtp_recipient_rejected"
    except TimeoutError:
        return False, "smtp_timeout"
    except ssl.SSLError:
        return False, "smtp_tls_failed"
    except (OSError, smtplib.SMTPException):
        return False, "smtp_connection_failed"


async def deliver_email(title: str, body: str, settings: dict[str, Any]) -> tuple[bool, str]:
    if not settings.get("email_notifications_enabled"):
        return False, "smtp_not_configured"
    try:
        return await asyncio.wait_for(asyncio.to_thread(_send_email_sync, title, body, settings), timeout=35)
    except TimeoutError:
        return False, "smtp_timeout"
    except Exception:
        return False, "smtp_connection_failed"
