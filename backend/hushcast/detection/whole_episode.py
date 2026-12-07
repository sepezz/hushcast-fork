"""Whole-transcript advertising inventory with exact line-ID boundaries.

The prompt and structured schema are the successful offline benchmark request.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..settings_store import validate_llm_extra_params
from ..transcription.base import Transcript
from . import gemini_quota, prompts
from .llm import CallRecorder
from .segments import AdSegment


class WholeEpisodeDetectionError(RuntimeError):
    """A failed inventory must stop cutting and remain manually retryable."""

    def __init__(self, message: str, *, reason_code: str = "other_terminal"):
        super().__init__(message)
        self.reason_code = reason_code


WHOLE_EPISODE_PROMPT = "You are analysing the COMPLETE transcript of one podcast episode. Identify every transcript span that should be removed as advertising, and only special KEEP spans that might be mistaken for advertising.\n\nREMOVE: third-party commercial advertisements; paid third-party sponsorship; sales pitches for the CURRENT show's own paid premium subscriptions, memberships, Patreon, bonus episodes or paid tiers (kind premium_promo); separately inserted trailers or promos for OTHER shows or podcasts; staged dialogue or sketches whose semantic purpose is selling or promoting something; and the commercial CTA, URL, legal terms, disclaimer and sign-off belonging to those spots. A commercial can sound like normal conversation. Include its setup before the product is revealed. Return distinct adjacent adverts as separate REMOVE ranges.\n\nKEEP: genuine editorial programme; station/network idents; branding for the CURRENT show; the CURRENT show's own game, prize, competition or merchandise; its own website, contact and social details; its own free app/network housekeeping; and programme transitions. Promotion of a DIFFERENT show is REMOVE even if it shares a network. Paid premium or membership sales pitches are REMOVE even for the current show. Include the offer, benefits and signup instructions, then stop when editorial content resumes. Infer the offer from context even when transcription misspells its brand or membership name. A passing mention of membership during genuine discussion is not itself a sales pitch. Station/network identification is KEEP. A company, product, price or website mentioned during genuine editorial discussion is not automatically an advert.\n\nThe current podcast and episode titles are supplied separately. Use them to distinguish the current show from other shows. For each REMOVE range, select the FIRST transcript line belonging to the spot and the LAST line including its CTA, legal text and sign-off. Stop before programme content resumes. Use ONLY supplied line IDs, never numeric timestamps. Do not invent IDs. Return protected_keep for special KEEP material plausibly confused with ads; do not enumerate every ordinary programme line. REMOVE and protected_keep ranges must not overlap. Give each reason as one short factual phrase of at most 12 words. Return only compact strict JSON in the requested schema, with no introduction, Markdown, commentary or explanation outside the JSON. Return only removal ranges and the exceptional protected KEEP ranges, not a summary of the episode."

WHOLE_EPISODE_PROMPT += (
    "\n\nA timed [Untranscribed audio] entry represents audio that exists but could not be recognized. "
    "It is not silence and is not automatically advertising. Include it in REMOVE only when "
    "the surrounding context clearly places it within an identified commercial break. "
    "Preserve it when context is editorial or uncertain."
)

INVENTORY_SCHEMA = {'name': 'whole_episode_ad_inventory', 'strict': True, 'schema': {'type': 'object', 'properties': {'remove': {'type': 'array', 'items': {'type': 'object', 'properties': {'start_line_id': {'type': 'string'}, 'end_line_id': {'type': 'string'}, 'kind': {'type': 'string', 'enum': ['third_party_ad', 'sponsorship', 'other_show_promo', 'premium_promo']}, 'reason': {'type': 'string'}, 'confidence': {'type': 'number'}}, 'required': ['start_line_id', 'end_line_id', 'kind', 'reason', 'confidence'], 'additionalProperties': False}}, 'protected_keep': {'type': 'array', 'items': {'type': 'object', 'properties': {'start_line_id': {'type': 'string'}, 'end_line_id': {'type': 'string'}, 'kind': {'type': 'string', 'enum': ['station_ident', 'current_show_promo', 'housekeeping', 'programme_transition']}, 'reason': {'type': 'string'}}, 'required': ['start_line_id', 'end_line_id', 'kind', 'reason'], 'additionalProperties': False}}}, 'required': ['remove', 'protected_keep'], 'additionalProperties': False}}

REMOVE_KINDS = frozenset({"third_party_ad", "sponsorship", "other_show_promo", "premium_promo"})
KEEP_KINDS = frozenset({"station_ident", "current_show_promo", "housekeeping", "programme_transition"})
TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})
RETRY_DELAYS = (10, 30)


@dataclass(frozen=True)
class MappedSpan:
    start_line_id: str
    end_line_id: str
    start: float
    end: float
    kind: str
    reason: str
    confidence: float | None = None


def line_id(index: int) -> str:
    return f"L{index:04d}"


def build_request(transcript: Transcript, podcast_title: str, episode_title: str,
                  settings: dict[str, Any], *, detection_hints: str | None = None,
                  learned_hints: str | None = None) -> dict[str, Any]:
    if not transcript.segments:
        raise WholeEpisodeDetectionError("whole-episode transcript is empty")
    lines = [
        f"{line_id(i)} [{line.start:.3f}-{line.end:.3f}] {line.text.strip()}"
        for i, line in enumerate(transcript.segments, 1)
    ]
    user = (
        f"Current podcast: {json.dumps(podcast_title, ensure_ascii=False)}\n"
        f"Current episode: {json.dumps(episode_title, ensure_ascii=False)}\n"
        f"Complete transcript ({len(lines)} lines):\n" + "\n".join(lines)
    )
    global_hints = settings.get("global_learned_hints")
    if global_hints:
        user += "\n\nGuidance learned from corrections across all podcasts:\n" + global_hints
    if detection_hints:
        user += "\n\nPodcast-specific guidance from the user:\n" + detection_hints
    if learned_hints:
        user += "\n\nGuidance learned from corrections of this podcast:\n" + learned_hints
    if global_hints and (detection_hints or learned_hints):
        user += "\n\nIf podcast-specific guidance conflicts with global guidance, the podcast-specific guidance wins."
    extra = validate_llm_extra_params(settings["whole_episode_llm_extra_params"])
    if any(any(secret in key.lower() for secret in ("api_key", "token", "secret", "password", "authorization"))
           for key in extra):
        raise WholeEpisodeDetectionError("secret-like fields are not allowed in whole-episode extra params")
    body = {
        "model": settings["whole_episode_llm_model"],
        "temperature": 0,
        "max_tokens": int(settings["whole_episode_llm_max_response_tokens"]),
        "response_format": {"type": "json_schema", "json_schema": INVENTORY_SCHEMA},
        "messages": [
            {"role": "system", "content": WHOLE_EPISODE_PROMPT},
            {"role": "user", "content": user},
        ],
    }
    body.update(extra)
    return body


def _strict_object(value: Any, keys: set[str], context: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise WholeEpisodeDetectionError(f"invalid {context} structure")
    return value


def parse_inventory(content: str, finish_reason: str | None, transcript: Transcript,
                    *, min_confidence: float = 0.90) -> tuple[list[MappedSpan], list[MappedSpan], list[MappedSpan]]:
    if finish_reason != "stop":
        raise WholeEpisodeDetectionError(f"whole-episode response did not finish cleanly: {finish_reason}", reason_code="malformed_response")
    try:
        result = json.loads(content)
    except (TypeError, ValueError) as exc:
        raise WholeEpisodeDetectionError("malformed whole-episode JSON", reason_code="malformed_response") from exc
    result = _strict_object(result, {"remove", "protected_keep"}, "inventory")
    if type(result["remove"]) is not list or type(result["protected_keep"]) is not list:
        raise WholeEpisodeDetectionError("inventory ranges must be arrays")
    id_to_index = {line_id(i): i - 1 for i in range(1, len(transcript.segments) + 1)}

    def map_list(items: list, *, remove: bool) -> list[MappedSpan]:
        mapped = []
        last_end = -1
        for item in items:
            required = {"start_line_id", "end_line_id", "kind", "reason"}
            if remove:
                required.add("confidence")
            item = _strict_object(item, required, "range")
            start_id, end_id = item["start_line_id"], item["end_line_id"]
            if type(start_id) is not str or type(end_id) is not str or start_id not in id_to_index or end_id not in id_to_index:
                raise WholeEpisodeDetectionError("unknown or malformed transcript line ID")
            start_index, end_index = id_to_index[start_id], id_to_index[end_id]
            if start_index > end_index or start_index <= last_end:
                raise WholeEpisodeDetectionError("reversed, duplicated or overlapping line range")
            last_end = end_index
            kind = item["kind"]
            if type(kind) is not str or kind not in (REMOVE_KINDS if remove else KEEP_KINDS):
                raise WholeEpisodeDetectionError("invalid inventory kind")
            reason = item["reason"]
            if type(reason) is not str:
                raise WholeEpisodeDetectionError("invalid inventory reason")
            confidence = item.get("confidence") if remove else None
            if remove and (type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1):
                raise WholeEpisodeDetectionError("invalid REMOVE confidence")
            start, end = transcript.segments[start_index].start, transcript.segments[end_index].end
            if not math.isfinite(start) or not math.isfinite(end) or start >= end:
                raise WholeEpisodeDetectionError("invalid source transcript timestamps")
            mapped.append(MappedSpan(start_id, end_id, start, end, kind, reason, float(confidence) if remove else None))
        return mapped

    removes = map_list(result["remove"], remove=True)
    keeps = map_list(result["protected_keep"], remove=False)
    for removal in removes:
        rs, re = id_to_index[removal.start_line_id], id_to_index[removal.end_line_id]
        for keep in keeps:
            ks, ke = id_to_index[keep.start_line_id], id_to_index[keep.end_line_id]
            if rs <= ke and ks <= re:
                raise WholeEpisodeDetectionError("REMOVE overlaps protected KEEP")
    accepted = [span for span in removes if span.confidence >= min_confidence]
    rejected = [span for span in removes if span.confidence < min_confidence]
    return accepted, keeps, rejected


def as_cut_segments(spans: list[MappedSpan], media_duration: float) -> tuple[list[AdSegment], list[MappedSpan]]:
    """Bound validated line spans to physical media without moving internal edges."""
    if not math.isfinite(media_duration) or media_duration <= 0:
        raise WholeEpisodeDetectionError("source media duration is unavailable or invalid")
    cuts: list[AdSegment] = []
    rejected: list[MappedSpan] = []
    for span in spans:
        start = max(0.0, span.start)
        end = min(span.end, media_duration)
        if end <= start:
            rejected.append(span)
            continue
        cuts.append(AdSegment(start=start, end=end, category=span.kind,
                              confidence=span.confidence, reason=span.reason))
    return cuts, rejected


async def detect_whole_episode(transcript: Transcript, podcast_title: str, episode_title: str,
                               settings: dict[str, Any], *, recorder: CallRecorder | None = None,
                               log_lines: list[str] | None = None,
                               episode_id: int | None = None,
                               detection_hints: str | None = None,
                               learned_hints: str | None = None,
                               progress: Callable[[str, int], Awaitable[None]] | None = None,
                               sleep=asyncio.sleep) -> tuple[list[MappedSpan], list[MappedSpan], list[MappedSpan]]:
    if progress is not None:
        await progress("preparing", 1)
    body = build_request(transcript, podcast_title, episode_title, settings,
                         detection_hints=detection_hints, learned_hints=learned_hints)
    estimated_input = prompts.estimate_tokens(json.dumps(body, ensure_ascii=False))
    estimated_total = estimated_input + int(body["max_tokens"])
    if settings.get("gemini_quota_enabled", False) and estimated_total > int(settings["gemini_tokens_per_minute"]):
        raise WholeEpisodeDetectionError(
            f"whole-episode request estimate ({estimated_input} input + {body['max_tokens']} response tokens) "
            "exceeds Gemini TPM safety limit; episode needs review", reason_code="tpm_oversize"
        )
    base_url = str(settings["whole_episode_llm_base_url"]).rstrip("/")
    if not base_url.startswith("https://"):
        raise WholeEpisodeDetectionError("whole-episode provider requires an HTTPS base URL", reason_code="configuration")
    url = f"{base_url}/chat/completions"
    key_file = Path(str(settings["whole_episode_llm_api_key_file"]))
    try:
        key = key_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise WholeEpisodeDetectionError("whole-episode API key file is missing or unreadable", reason_code="configuration") from exc
    if not key:
        raise WholeEpisodeDetectionError("whole-episode API key file is empty", reason_code="configuration")
    timeout = float(settings["whole_episode_llm_timeout_s"])
    if not math.isfinite(timeout) or timeout <= 0:
        raise WholeEpisodeDetectionError("whole-episode timeout must be positive")
    headers = {"Authorization": f"Bearer {key}"}
    for attempt in range(1, 4):
        started = time.monotonic()
        status = None
        response_text = ""
        payload = None
        usage = {}
        finish_reason = None
        transport_error = None
        completion_error = None
        provider_hold: tuple[Any, str] | None = None
        if progress is not None:
            await progress("waiting_quota", attempt)

        async def trace(event: str, _info: dict, current_attempt: int = attempt) -> None:
            if progress is not None and event.endswith("send_request_body.complete"):
                await progress("waiting", current_attempt)

        async with gemini_quota.limiter.attempt(settings, episode_id, estimated_total) as quota_attempt_id:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=min(30.0, timeout))) as client:
                    if progress is not None:
                        await progress("sending", attempt)
                    response = await client.post(url, json=body, headers=headers,
                                                 **({"extensions": {"trace": trace}} if progress is not None else {}))
                if progress is not None and response.status_code == 200:
                    await progress("checking", attempt)
                status = response.status_code
                if status == 429 and settings.get("gemini_quota_enabled", False):
                    provider_hold = gemini_quota.provider_429(response)
                if status == 200:
                    response_text = response.text
                    try:
                        payload = response.json()
                        choice = payload["choices"][0]
                        content = choice["message"]["content"]
                        finish_reason = choice["finish_reason"]
                        usage = payload.get("usage") or {}
                        if type(content) is not str or type(usage) is not dict:
                            raise ValueError("invalid completion shape")
                    except (ValueError, KeyError, IndexError, TypeError):
                        completion_error = "malformed whole-episode completion envelope"
            except httpx.TransportError as exc:
                transport_error = type(exc).__name__
            await gemini_quota.complete_attempt(
                quota_attempt_id, status_code=status,
                actual_tokens=usage.get("total_tokens") if isinstance(usage.get("total_tokens"), int) else None,
                outcome=transport_error or (completion_error or f"HTTP {status}"),
                hold_until=provider_hold[0] if provider_hold else None,
                hold_reason=provider_hold[1] if provider_hold else None,
            )
        elapsed = time.monotonic() - started
        retry = attempt < 3 and (transport_error is not None or status in TRANSIENT_STATUS) and not provider_hold
        delay = RETRY_DELAYS[attempt - 1] if retry else None
        events = ["stage: whole_episode_detection", f"attempt: {attempt}/3",
                  f"status: {status if status is not None else transport_error}",
                  f"retry_delay_s: {delay if delay is not None else 0}",
                  f"transcript_lines: {len(transcript.segments)}",
                  f"request_chars: {sum(len(m['content']) for m in body['messages'])}",
                  f"total_tokens: {usage.get('total_tokens', 'unknown')}"]
        if recorder is not None:
            try:
                await recorder({
                    "stage": "whole_episode_detection", "url": url, "model": body["model"],
                    "messages": body["messages"], "params": {k: v for k, v in body.items() if k != "messages"},
                    "response": response_text if status == 200 else "",
                    "response_json": payload if status == 200 else None,
                    "events": events, "status_code": status, "finish_reason": finish_reason,
                    "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
                    "elapsed_s": round(elapsed, 2),
                })
            except Exception as exc:
                raise WholeEpisodeDetectionError("failed to record whole-episode provider call") from exc
        if log_lines is not None:
            log_lines.append(f"whole-episode attempt {attempt}/3: {status or transport_error}, {elapsed:.1f}s"
                             + (f", retry in {delay}s" if retry else ""))
        if provider_hold:
            raise gemini_quota.QuotaDeferred(*provider_hold)
        if retry:
            if progress is not None:
                await progress("retrying", attempt)
            await sleep(delay)
            continue
        if completion_error:
            raise WholeEpisodeDetectionError(completion_error, reason_code="malformed_response")
        if status != 200:
            reason = "auth" if status in (401, 403) else "provider_transient_exhausted" if status in TRANSIENT_STATUS or transport_error else "other_terminal"
            raise WholeEpisodeDetectionError(f"whole-episode provider failed after {attempt} attempt(s): HTTP {status or 'transport error'}", reason_code=reason)
        try:
            return parse_inventory(content, finish_reason, transcript,
                                   min_confidence=float(settings["ad_verification_min_confidence"]))
        except WholeEpisodeDetectionError as exc:
            if exc.reason_code == "other_terminal":
                raise WholeEpisodeDetectionError(str(exc), reason_code="invalid_inventory") from exc
            raise
    raise AssertionError("unreachable")
