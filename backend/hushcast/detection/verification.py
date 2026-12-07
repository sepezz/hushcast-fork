"""Conservative, independent second pass for possible commercial ads."""
from __future__ import annotations

import json
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..transcription.base import Transcript
from . import prompts
from .llm import LLMClient
from .segments import AdSegment, clamp, filter_thresholds, merge, snap_to_boundaries

log = logging.getLogger(__name__)

VERIFICATION_SCHEMA: dict[str, Any] = {
    "name": "commercial_ad_verification",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "is_commercial_ad": {"type": "boolean"},
            "confidence": {"type": "number"},
            "start_line_id": {"type": ["string", "null"]},
            "end_line_id": {"type": ["string", "null"]},
            "reason": {"type": "string"},
        },
        "required": ["is_commercial_ad", "confidence", "start_line_id", "end_line_id", "reason"],
        "additionalProperties": False,
    },
}

VERIFIER_PROMPT = """\
Independently classify the focused time window of this podcast transcript.
The focus is a location to inspect, not a prior judgment. Decide only whether
the spoken material there is genuinely paid/commercial advertising or paid
sponsorship. Use the nearby transcript to identify the natural commercial
boundaries. When uncertain, answer false.

Count third-party commercials, host-read paid sponsorships, commercial calls
to action, sponsor URLs and promo codes, and legal, eligibility, or disclaimer
text belonging to an advert. Include adjacent closing lines such as a URL,
"find out more", an offer, a promo code, or terms when they belong to the
commercial. Stop before programme content resumes.

Do not count editorial discussion, jokes, recommendations, reviews, trivia,
listener interaction, or giveaways/jokes without a commercial relationship.
Do not count ordinary mentions of brands, products, sites, prices, or buying
and selling when these are the subject of discussion. A podcast's own website,
social media, email/contact information, and normal intro/outro housekeeping
are not commercial advertising. An explicit sale of merchandise or membership
may count only when the focused material is clearly a transactional pitch.

Each transcript line has a local ID. If the focused material is commercial,
select the ID of the FIRST line belonging to the commercial as start_line_id
and the ID of the LAST line belonging to it as end_line_id. Read the lines
immediately after the focus too. Include an adjacent commercial CTA, URL,
promo code, disclaimer, terms, eligibility text, offer, or "find out more"
line when it belongs to the advert. Do not select the first line where normal
programme content resumes. You may contract an over-wide focus or extend an
under-wide focus within the supplied lines. The selected lines must overlap
the focus. Return line IDs exactly as shown. Never invent IDs or generate
numeric timestamps. If the focused material is not commercial, return null
for both IDs. Return only the required JSON object.
"""


@dataclass(frozen=True)
class VerificationDecision:
    candidate: AdSegment
    verified: AdSegment | None
    confidence: float | None
    reason: str
    start_line_id: str | None = None
    end_line_id: str | None = None


def _overlap_ratio(left: AdSegment, right: AdSegment) -> float:
    intersection = max(0.0, min(left.end, right.end) - max(left.start, right.start))
    union = max(left.end, right.end) - min(left.start, right.start)
    return intersection / union if union > 0 else 0.0


def deduplicate_candidates(candidates: list[AdSegment]) -> list[AdSegment]:
    """Collapse near-identical chunk-overlap detections, not adjacent spots."""
    groups: list[tuple[AdSegment, AdSegment]] = []  # anchor, combined
    for candidate in sorted(candidates, key=lambda item: (item.start, item.end)):
        for index, (anchor, combined) in enumerate(groups):
            if _overlap_ratio(anchor, candidate) >= 0.8:
                merged = merge([combined, candidate], gap_s=0.0)[0]
                groups[index] = (anchor, merged)
                break
        else:
            groups.append((candidate, candidate))
    return [combined for _anchor, combined in groups]


def prepare_candidates(
    raw: list[AdSegment], transcript: Transcript, *, duration: float,
    snap_tolerance_s: float, min_confidence: float, min_duration_s: float,
) -> list[AdSegment]:
    """Apply the existing safety filters before spending calls on candidates."""
    candidates = clamp(raw, duration)
    candidates = snap_to_boundaries(candidates, prompts.boundaries(transcript), snap_tolerance_s)
    candidates = filter_thresholds(candidates, min_confidence, min_duration_s)
    return deduplicate_candidates(candidates)


def build_verifier_messages(
    transcript: Transcript, candidate: AdSegment, *, context_seconds: float,
    podcast_title: str, episode_title: str, detection_hints: str | None,
    learned_hints: str | None, global_learned_hints: str | None,
) -> tuple[list[dict[str, str]], dict[str, tuple[int, float, float]]]:
    start = max(0.0, candidate.start - context_seconds)
    end = candidate.end + context_seconds
    lines = [line for line in transcript.segments if line.end >= start and line.start <= end]
    line_map = {
        f"L{index:03d}": (index, line.start, line.end)
        for index, line in enumerate(lines, start=1)
    }
    rendered_lines = [
        f"L{index:03d} [{line.start:.3f}-{line.end:.3f}]"
        f"{' ' + line.speaker + ':' if line.speaker else ''} {line.text}"
        for index, line in enumerate(lines, start=1)
    ]
    parts = [
        f'Podcast: "{podcast_title}"',
        f'Episode: "{episode_title}"',
        f"Focus time window: {candidate.start:.1f}s to {candidate.end:.1f}s.",
    ]
    if global_learned_hints:
        parts.append("Guidance learned across podcasts:\n" + global_learned_hints)
    if detection_hints:
        parts.append("Podcast-specific guidance:\n" + detection_hints)
    if learned_hints:
        parts.append("Guidance learned for this podcast:\n" + learned_hints)
    if global_learned_hints and (detection_hints or learned_hints):
        parts.append("Podcast-specific guidance wins on conflicts. Guidance does not change the commercial-only rule.")
    parts.append("Transcript lines with local IDs:\n" + "\n".join(rendered_lines))
    return [
        {"role": "system", "content": VERIFIER_PROMPT},
        {"role": "user", "content": "\n\n".join(parts)},
    ], line_map


def parse_verification(
    content: str, candidate: AdSegment, line_map: dict[str, tuple[int, float, float]]
) -> tuple[bool, float, str | None, str | None, float | None, float | None, str]:
    """Map exact local line IDs to source times without JSON repair or coercion."""
    value = json.loads(content)
    if not isinstance(value, dict) or set(value) != {
        "is_commercial_ad", "confidence", "start_line_id", "end_line_id", "reason"
    }:
        raise ValueError("verifier response has incorrect fields")
    commercial = value["is_commercial_ad"]
    confidence = value["confidence"]
    reason = value["reason"]
    if type(commercial) is not bool or type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("verifier response has invalid decision or confidence")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("verifier response has no reason")
    start_id, end_id = value["start_line_id"], value["end_line_id"]
    if not commercial:
        if start_id is not None or end_id is not None:
            raise ValueError("negative verifier response must use null line IDs")
        return False, float(confidence), None, None, None, None, reason[:1000]
    if type(start_id) is not str or type(end_id) is not str:
        raise ValueError("positive verifier response must have line IDs")
    if start_id not in line_map or end_id not in line_map:
        raise ValueError("verifier line ID is not in the supplied context")
    start_index, start, _ = line_map[start_id]
    end_index, _, end = line_map[end_id]
    if start_index > end_index:
        raise ValueError("verifier line IDs are reversed")
    if end <= start or start >= candidate.end or end <= candidate.start:
        raise ValueError("verifier range is invalid or does not overlap the focus")
    return True, float(confidence), start_id, end_id, start, end, reason[:1000]


async def verify_candidates(
    llm: LLMClient, candidates: list[AdSegment], transcript: Transcript, *,
    podcast_title: str, episode_title: str,
    detection_hints: str | None, learned_hints: str | None,
    global_learned_hints: str | None, context_seconds: float,
    min_confidence: float, log_lines: list[str] | None = None,
    recorder: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> tuple[list[AdSegment], list[VerificationDecision]]:
    accepted: list[AdSegment] = []
    decisions: list[VerificationDecision] = []
    for candidate in candidates:  # deliberately sequential: one model request at a time
        messages, line_map = build_verifier_messages(
            transcript, candidate, context_seconds=context_seconds,
            podcast_title=podcast_title, episode_title=episode_title,
            detection_hints=detection_hints, learned_hints=learned_hints,
            global_learned_hints=global_learned_hints,
        )
        fallback = False

        async def record(call: dict[str, Any], focus: AdSegment = candidate) -> None:
            nonlocal fallback
            fallback = bool(call.get("events"))
            if recorder is not None:
                await recorder({
                    **call, "stage": "candidate verification",
                    "candidate_start": focus.start, "candidate_end": focus.end,
                })

        try:
            response = await llm.chat(messages, schema=VERIFICATION_SCHEMA, recorder=record)
            if fallback:
                raise ValueError("provider rejected verifier JSON Schema")
            if response.finish_reason != "stop":
                raise ValueError(f"verifier finish reason is {response.finish_reason!r}")
            commercial, confidence, start_id, end_id, start, end, reason = parse_verification(
                response.content, candidate, line_map
            )
            if not commercial:
                decision = VerificationDecision(candidate, None, confidence, reason)
            elif confidence < min_confidence:
                decision = VerificationDecision(
                    candidate, None, confidence, f"low confidence: {reason}", start_id, end_id
                )
            else:
                assert start is not None and end is not None
                verified = AdSegment(start, end, candidate.category, confidence, reason)
                accepted.append(verified)
                decision = VerificationDecision(candidate, verified, confidence, reason, start_id, end_id)
        except Exception as exc:
            decision = VerificationDecision(candidate, None, None, f"verification failed: {type(exc).__name__}: {exc}")
        decisions.append(decision)
        outcome = (
            f"accepted {decision.verified.start:.3f}-{decision.verified.end:.3f}"
            if decision.verified else "rejected"
        )
        note = (
            f"verification candidate {candidate.start:.1f}-{candidate.end:.1f} "
            f"(initial confidence {candidate.confidence:.2f}): {outcome}, "
            f"selected lines {decision.start_line_id or 'null'}-{decision.end_line_id or 'null'}, "
            f"verification confidence {decision.confidence}, {decision.reason}"
        )
        log.info("%s", note)
        if log_lines is not None:
            log_lines.append(note)
    return accepted, decisions
