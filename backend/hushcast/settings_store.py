"""DB-backed settings, editable from the UI.

Values are JSON-encoded in the settings table, anything not stored falls back
to DEFAULTS. Secrets are never echoed by the API (masked, an unchanged mask on
PUT means "keep the stored value").
"""
from __future__ import annotations

import json
import math
import secrets
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Setting

MASK = "••••••••"
APPRISE_MASK = "•••••••• (saved destination)"


def restore_notification_urls(urls: list[str], previous: list[str]) -> list[str]:
    restored = []
    for url in urls:
        if url.startswith(f"{APPRISE_MASK} #"):
            try:
                index = int(url.removeprefix(f"{APPRISE_MASK} #")) - 1
                restored.append(previous[index] if index >= 0 else "")
            except (ValueError, IndexError) as exc:
                raise ValueError("unknown saved notification destination") from exc
        else:
            restored.append(url)
    if not all(restored):
        raise ValueError("notification destinations cannot be blank")
    return restored

DEFAULT_DETECTION_PROMPT = """\
You are an expert at identifying advertising content in podcast transcripts.

You will be given a podcast transcript where each line is prefixed with its
time range in seconds, like `[123.4-131.0] text` (and optionally a speaker
label). Identify every span of the episode that belongs to one of these
categories:

- "ad": a third-party advertisement, usually dynamically inserted, often with
  different audio production or a voice that does not appear elsewhere in the
  episode.
- "sponsor": a host-read sponsorship message, including lead-ins like "this
  episode is brought to you by", promo codes, and sponsor URLs.
- "self_promo": promotion of the podcast's own network, other shows, merch,
  Patreon/membership drives, or live events.

Rules:
- Use ONLY timestamps that appear in the transcript lines. A segment's start
  must be the start of some line and its end must be the end of some line.
- Extend each segment to its natural boundaries: include the lead-in sentence
  and the outro/bumper (e.g. "and now back to the show").
- Do NOT flag mere topical mentions of products or companies that are part of
  the show's actual content.
- If speaker labels are present, use them as a hint: a speaker heard nowhere
  else in the episode, or an abrupt speaker change, often indicates an
  inserted ad.
- If there are no ads, return an empty list.

Respond with ONLY a JSON object in exactly this shape:
{"segments": [{"start": 123.4, "end": 190.2, "category": "sponsor", "confidence": 0.9, "reason": "short explanation"}]}
"""

DEFAULTS: dict[str, Any] = {
    # transcription provider (OpenAI-compatible, primary target: whisperx-api-server)
    "transcription_base_url": "",
    "transcription_api_key": "",
    "transcription_model": "large-v3",
    "transcription_word_timestamps": False,
    "transcription_diarize": False,
    "transcription_max_upload_mb": 24,  # 0 = no limit, if exceeded, transcode to small opus first
    "transcription_timeout_s": 600,
    "transcription_extra_params": {},
    # ad-detection LLM (OpenAI-compatible chat completions)
    "llm_base_url": "https://api.openai.com/v1",
    "llm_api_key": "",
    "llm_model": "",
    "llm_temperature": 0.6,
    "llm_context_budget_tokens": 90000,
    "llm_max_tokens": 16384,
    "llm_timeout_s": 600,
    "llm_extra_params": {},
    "ad_detection_mode": "legacy",
    "whole_episode_llm_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
    "whole_episode_llm_model": "gemini-3.8-flash",
    "whole_episode_llm_extra_params": {"reasoning_effort": "medium"},
    "whole_episode_llm_timeout_s": 180,
    "whole_episode_llm_max_response_tokens": 32768,
    "whole_episode_llm_api_key_file": "/run/secrets/gemini_api_key",
    # Local safety ceilings; the provider's actual project/model limits may differ.
    "gemini_quota_enabled": True,
    "gemini_max_concurrent_requests": 1,
    "gemini_requests_per_minute": 4,
    "gemini_requests_per_day": 18,
    "gemini_tokens_per_minute": 225000,
    "ad_verification_enabled": True,
    "ad_verification_min_confidence": 0.90,
    "ad_verification_context_seconds": 30.0,
    "detection_prompt": DEFAULT_DETECTION_PROMPT,
    # AI-distilled guidance from manual corrections, applied to every feed.
    # Owned by the distiller (review-before-apply), per-feed learned hints live
    # on the feeds table.
    "global_learned_hints": "",
    # processing
    "poll_interval_minutes": 30,
    "max_concurrent_episodes": 1,
    "max_episode_retries": 3,
    "keep_originals": False,
    "keep_originals_days": 7,
    "delete_after_delivery": False,
    "delivery_grace_minutes": 60,
    "min_confidence": 0.6,
    "min_duration_s": 8.0,
    "merge_gap_s": 7.0,
    "snap_tolerance_s": 15.0,
    # word-level boundary refinement
    "refine_window_s": 2.0,  # max distance a cut boundary may move
    "refine_min_gap_s": 0.15,  # min inter-word silence to qualify as a cut point
    # audio cues: non-speech (silence/music) regions used to inform detection
    "cue_provider": "silence",  # off | silence (built-in ffmpeg) | remote (inaSpeechSegmenter-style)
    "cue_remote_base_url": "",
    "cue_remote_timeout_s": 300,
    "cue_silence_noise_db": -35.0,  # silencedetect noise floor
    "cue_min_silence_s": 1.0,  # silencedetect minimum duration
    "cue_prompt_annotations": True,  # interleave cue lines into the detection prompt
    "cue_min_prompt_duration_s": 2.0,  # hide shorter cues from the prompt
    "cue_bridge_max_gap_s": 12.0,  # merge ads across cue-covered gaps up to this (0 = off)
    "cue_edge_max_extension_s": 20.0,  # extend edge ads across stings up to this (0 = off)
    "max_kept_episodes": 0,  # per feed, 0 = unlimited
    "max_kept_days": 0,  # days since processing, 0 = unlimited
    # audio output
    "mp3_quality": 4,  # libmp3lame VBR -q:a
    # logging: applied at runtime, no restart. HUSHCAST_LOG_LEVEL overrides.
    "log_level": "INFO",
    # serving
    "feed_token": "",  # generated at first boot
    # notifications: Apprise URLs (Discord, Slack, ntfy, email, generic webhook, ...)
    "notification_urls": [],
    "notification_events": {
        "episode_retries_exhausted": True,
        "feed_poll_failing": True,
    },
    "email_notifications_enabled": False,
    "smtp_host": "",
    "smtp_port": 587,
    "smtp_security": "starttls",
    "smtp_username": "",
    "smtp_from_address": "",
    "smtp_to_address": "",
    "email_alert_events": {
        "feed_failure": True, "processing_failed": True,
        "whisper_unavailable": True, "gemini_failed": True,
        "delivery_cleanup_failed": True, "system_warning": True,
        "recovery": True,
    },
}

SECRET_KEYS = {"transcription_api_key", "llm_api_key"}
LLM_CORE_FIELDS = frozenset({"model", "messages", "temperature", "max_tokens", "response_format"})


def validate_llm_extra_params(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("llm_extra_params must be a JSON object")
    protected = LLM_CORE_FIELDS.intersection(value)
    if protected:
        raise ValueError(f"llm_extra_params cannot override core fields: {', '.join(sorted(protected))}")
    return value


def validate_ad_verification_settings(values: dict[str, Any]) -> None:
    if "ad_verification_enabled" in values and type(values["ad_verification_enabled"]) is not bool:
        raise ValueError("ad_verification_enabled must be a boolean")
    for key, maximum in (("ad_verification_min_confidence", 1.0), ("ad_verification_context_seconds", 120.0)):
        if key not in values:
            continue
        value = values[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= maximum:
            raise ValueError(f"{key} must be a number between 0 and {maximum:g}")


def validate_whole_episode_settings(values: dict[str, Any]) -> None:
    if "ad_detection_mode" in values and values["ad_detection_mode"] not in {"legacy", "whole_episode"}:
        raise ValueError("ad_detection_mode must be legacy or whole_episode")
    if "whole_episode_llm_extra_params" in values:
        extra = validate_llm_extra_params(values["whole_episode_llm_extra_params"])
        if any(any(secret in key.lower() for secret in ("api_key", "token", "secret", "password", "authorization")) for key in extra):
            raise ValueError("whole-episode extra params cannot contain secrets")
    for key in ("whole_episode_llm_timeout_s", "whole_episode_llm_max_response_tokens"):
        if key in values:
            value = values[key]
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{key} must be positive")
    if "whole_episode_llm_api_key_file" in values and not isinstance(values["whole_episode_llm_api_key_file"], str):
        raise ValueError("whole_episode_llm_api_key_file must be a path")


def validate_delivery_settings(values: dict[str, Any]) -> None:
    if "delete_after_delivery" in values and type(values["delete_after_delivery"]) is not bool:
        raise ValueError("delete_after_delivery must be a boolean")
    if "delivery_grace_minutes" in values:
        minutes = values["delivery_grace_minutes"]
        if type(minutes) is not int or not 1 <= minutes <= 10080:
            raise ValueError("delivery_grace_minutes must be an integer from 1 to 10080")


def validate_gemini_quota_settings(values: dict[str, Any]) -> None:
    if "gemini_quota_enabled" in values and type(values["gemini_quota_enabled"]) is not bool:
        raise ValueError("gemini_quota_enabled must be a boolean")
    bounds = {
        "gemini_max_concurrent_requests": (1, 16),
        "gemini_requests_per_minute": (1, 10000),
        "gemini_requests_per_day": (1, 100000),
        "gemini_tokens_per_minute": (1, 10000000),
    }
    for key, (low, high) in bounds.items():
        if key in values and (type(values[key]) is not int or not low <= values[key] <= high):
            raise ValueError(f"{key} must be an integer from {low} to {high}")


def validate_email_settings(values: dict[str, Any]) -> None:
    if "email_notifications_enabled" in values and type(values["email_notifications_enabled"]) is not bool:
        raise ValueError("email_notifications_enabled must be a boolean")
    if "smtp_security" in values and values["smtp_security"] not in {"starttls", "tls", "none"}:
        raise ValueError("smtp_security must be starttls, tls, or none")
    if "smtp_port" in values and (type(values["smtp_port"]) is not int or not 1 <= values["smtp_port"] <= 65535):
        raise ValueError("smtp_port must be between 1 and 65535")
    for key in ("smtp_host", "smtp_username", "smtp_from_address", "smtp_to_address"):
        if key in values and (not isinstance(values[key], str) or len(values[key]) > 250 or "\n" in values[key] or "\r" in values[key]):
            raise ValueError(f"invalid {key}")
    if "email_alert_events" in values:
        events = values["email_alert_events"]
        if not isinstance(events, dict) or any(k not in DEFAULTS["email_alert_events"] or type(v) is not bool for k, v in events.items()):
            raise ValueError("invalid email_alert_events")

# Blank means "use the default", not "use an empty value". Deliberately narrow:
# feed_token and the hint fields all treat empty as a real, meaningful value.
RESET_ON_EMPTY = frozenset({"detection_prompt"})

_cache: dict[str, Any] | None = None


def _resets_to_default(key: str, value: Any) -> bool:
    return key in RESET_ON_EMPTY and isinstance(value, str) and not value.strip()


def merge_settings(stored: dict[str, Any]) -> dict[str, Any]:
    """Effective settings: DEFAULTS overlaid with stored values."""
    merged = dict(DEFAULTS)
    for key, value in stored.items():
        if key not in DEFAULTS or _resets_to_default(key, value):
            continue
        merged[key] = value
    return merged


def invalidate_cache() -> None:
    global _cache
    _cache = None


async def get_all(session: AsyncSession) -> dict[str, Any]:
    """Effective settings: DEFAULTS overlaid with stored values."""
    global _cache
    if _cache is None:
        stored = {s.key: json.loads(s.value) for s in (await session.execute(select(Setting))).scalars()}
        _cache = merge_settings(stored)
    return dict(_cache)


async def set_many(session: AsyncSession, values: dict[str, Any]) -> None:
    if "notification_urls" in values:
        urls = values["notification_urls"]
        if not isinstance(urls, list) or any(not isinstance(u, str) for u in urls):
            raise ValueError("notification_urls must be a list of URLs")
        previous = (await get_all(session))["notification_urls"]
        values = dict(values)
        values["notification_urls"] = restore_notification_urls(urls, previous)
    if "llm_extra_params" in values:
        validate_llm_extra_params(values["llm_extra_params"])
    validate_ad_verification_settings(values)
    validate_whole_episode_settings(values)
    validate_delivery_settings(values)
    validate_gemini_quota_settings(values)
    validate_email_settings(values)
    for key, value in values.items():
        if key not in DEFAULTS:
            raise KeyError(f"unknown setting: {key}")
        if key in SECRET_KEYS and value == MASK:
            continue  # unchanged mask -> keep stored value
        if _resets_to_default(key, value):
            row = await session.get(Setting, key)
            if row is not None:
                await session.delete(row)  # fall back to DEFAULTS instead of storing blank
            continue
        row = await session.get(Setting, key)
        encoded = json.dumps(value)
        if row is None:
            session.add(Setting(key=key, value=encoded, is_secret=key in SECRET_KEYS))
        else:
            row.value = encoded
    await session.commit()
    invalidate_cache()


def masked(settings: dict[str, Any]) -> dict[str, Any]:
    out = dict(settings)
    for key in SECRET_KEYS:
        if out.get(key):
            out[key] = MASK
    out["notification_urls"] = [f"{APPRISE_MASK} #{i + 1}" for i, _ in enumerate(settings.get("notification_urls", []))]
    return out


async def ensure_feed_token(session: AsyncSession) -> str:
    settings = await get_all(session)
    if not settings["feed_token"]:
        await set_many(session, {"feed_token": secrets.token_hex(16)})
        settings = await get_all(session)
    return settings["feed_token"]
