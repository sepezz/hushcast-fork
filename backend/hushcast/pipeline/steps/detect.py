"""LLM ad detection + post-processing, persists Segment rows."""
from __future__ import annotations

import json
import math
import time

from sqlalchemy import delete, select

from ...db import session_factory
from ...detection import llm as llm_mod
from ...detection import prompts, refine, verification, whole_episode
from ...detection import segments as seg
from ...models import Job, LlmCall, Segment
from ..context import EpisodeContext
from .cues import load_cues
from .transcribe import load_transcript


def finalize_segments(raw, transcript, settings, *, duration, cues=None, verified=None):
    """Apply the legacy finish when disabled, or preserve verified boundaries."""
    if verified is not None:
        return seg.postprocess(
            verified, duration=duration,
            boundaries=sorted({time for line in transcript.segments for time in (line.start, line.end)}),
            snap_tolerance_s=0.0,
            min_confidence=float(settings["min_confidence"]),
            min_duration_s=float(settings["min_duration_s"]),
            merge_gap_s=0.0,
        )
    refine_gaps = refine.word_gaps(refine.collect_words(transcript), duration) or None
    return seg.postprocess(
        raw, duration=duration, boundaries=prompts.boundaries(transcript),
        snap_tolerance_s=float(settings["snap_tolerance_s"]),
        min_confidence=float(settings["min_confidence"]),
        min_duration_s=float(settings["min_duration_s"]),
        merge_gap_s=float(settings["merge_gap_s"]),
        cue_intervals=[(c.start, c.end) for c in cues] if cues else None,
        bridge_max_gap_s=float(settings["cue_bridge_max_gap_s"]),
        edge_max_extension_s=float(settings["cue_edge_max_extension_s"]),
        refine_gaps=refine_gaps,
        refine_window_s=float(settings["refine_window_s"]),
        refine_min_gap_s=float(settings["refine_min_gap_s"]),
    )


async def run(ctx: EpisodeContext) -> None:
    factory = session_factory()
    async with factory() as session:
        existing = (
            await session.execute(select(Segment).where(Segment.episode_id == ctx.episode_id))
        ).scalars().all()
    if existing:
        if ctx.settings.get("ad_detection_mode", "legacy") == "whole_episode":
            raise whole_episode.WholeEpisodeDetectionError(
                "stored detection segments already exist; refusing to reuse them in whole-episode mode"
            )
        ctx.log.append(f"detect skipped: {len(existing)} segment(s) already stored")
        return

    transcript = load_transcript(ctx)
    if transcript is None:
        raise RuntimeError("no transcript on disk, cannot detect")
    if ctx.settings.get("ad_detection_mode", "legacy") == "whole_episode":
        # Download probes the source file with ffprobe and carries that physical
        # duration in the context. Never substitute the transcript's last word.
        if ctx.duration_s is None or not math.isfinite(ctx.duration_s) or ctx.duration_s <= 0:
            raise whole_episode.WholeEpisodeDetectionError("source media duration is unavailable or invalid")
    else:
        ctx.duration_s = ctx.duration_s or transcript.duration

    async def record_call(call: dict) -> None:
        if call.get("stage") == "whole_episode_detection":
            ctx.metrics["whole_episode_http_attempts"] = ctx.metrics.get("whole_episode_http_attempts", 0) + 1
            if call["status_code"] == 200:
                ctx.metrics["whole_episode_completions"] = ctx.metrics.get("whole_episode_completions", 0) + 1
            for metric, field in (("whole_episode_input_tokens", "prompt_tokens"),
                                  ("whole_episode_output_tokens", "completion_tokens")):
                ctx.metrics[metric] = ctx.metrics.get(metric, 0) + (call.get(field) or 0)
        events = [f"stage: {call.get('stage', 'candidate detection')}"]
        if call.get("stage") == "whole_episode_detection" and call.get("status_code") == 200:
            try:
                selected, protected, rejected = whole_episode.parse_inventory(
                    call["response"], call["finish_reason"], transcript,
                    min_confidence=float(ctx.settings["ad_verification_min_confidence"]),
                )
                for label, spans in (("remove", selected), ("protected_keep", protected),
                                     ("rejected_low_confidence", rejected)):
                    for span in spans:
                        events.append(
                            f"{label}: {span.start_line_id}-{span.end_line_id} "
                            f"{span.start:.3f}-{span.end:.3f}s {span.kind} "
                            f"confidence={span.confidence} reason={span.reason[:300]}"
                        )
            except whole_episode.WholeEpisodeDetectionError as exc:
                events.append(f"inventory validation failed: {exc}")
        if "candidate_start" in call:
            events.append(f"candidate range: {call['candidate_start']:.1f}-{call['candidate_end']:.1f}")
        events.extend(call["events"])
        async with factory() as session:
            session.add(
                LlmCall(
                    episode_id=ctx.episode_id,
                    url=call["url"],
                    model=call["model"],
                    request_json=json.dumps(call["messages"]),
                    response_text=call["response"],
                    params_json=json.dumps(call["params"]),
                    response_json=json.dumps(call["response_json"]) if call["response_json"] is not None else None,
                    events_json=json.dumps(events),
                    status_code=call["status_code"],
                    finish_reason=call["finish_reason"],
                    prompt_tokens=call["prompt_tokens"],
                    completion_tokens=call["completion_tokens"],
                    elapsed_s=call["elapsed_s"],
                )
            )
            await session.commit()

    if ctx.settings.get("ad_detection_mode", "legacy") == "whole_episode":
        started = time.monotonic()

        async def report_progress(stage: str, attempt: int) -> None:
            ctx.metrics["detection_progress"] = {"stage": stage, "attempt": attempt}
            if getattr(ctx, "progress_job_id", None) is not None:
                async with factory() as session:
                    job = await session.get(Job, ctx.progress_job_id)
                    if job is not None and job.status == "running":
                        job.metrics_json = json.dumps(ctx.metrics)
                        await session.commit()

        selected, protected, rejected = await whole_episode.detect_whole_episode(
            transcript, ctx.podcast_title, ctx.episode_title, ctx.settings,
            recorder=record_call, log_lines=ctx.log, episode_id=ctx.episode_id, progress=report_progress,
            detection_hints=getattr(ctx, "detection_hints", None),
            learned_hints=getattr(ctx, "learned_hints", None),
        )
        final, out_of_media = whole_episode.as_cut_segments(selected, ctx.duration_s)
        for span in out_of_media:
            ctx.log.append(
                f"rejected out-of-media REMOVE: {span.start_line_id}-{span.end_line_id} "
                f"{span.start:.3f}-{span.end:.3f}s"
            )
        for span, cut in zip((s for s in selected if s not in out_of_media), final, strict=True):
            if cut.start != span.start or cut.end != span.end:
                ctx.log.append(
                    f"media clamp: {span.start_line_id}-{span.end_line_id} "
                    f"mapped {span.start:.6f}-{span.end:.6f}s -> "
                    f"cut {cut.start:.6f}-{cut.end:.6f}s"
                )
        # No snapping, merging, cue extension or local candidate generation.
        async with factory() as session:
            for s in final:
                session.add(Segment(
                    episode_id=ctx.episode_id, start_s=s.start, end_s=s.end,
                    category=s.category, confidence=s.confidence, reason=s.reason,
                ))
            await session.commit()
        for label, spans in (("REMOVE", selected), ("protected KEEP", protected), ("rejected low-confidence REMOVE", rejected)):
            for span in spans:
                ctx.log.append(
                    f"{label}: {span.start_line_id}-{span.end_line_id} "
                    f"{span.start:.3f}-{span.end:.3f}s {span.kind} "
                    f"confidence={span.confidence} reason={span.reason[:300]}"
                )
        ctx.metrics["detect_seconds"] = round(time.monotonic() - started, 1)
        ctx.metrics["segments_raw"] = len(selected) + len(rejected)
        ctx.metrics["segments_final"] = len(final)
        ctx.metrics["ad_seconds_detected"] = round(sum(s.duration for s in final), 1)
        ctx.metrics["whole_episode_protected"] = len(protected)
        ctx.metrics["whole_episode_rejected"] = len(rejected)
        ctx.metrics["whole_episode_out_of_media_rejected"] = len(out_of_media)
        ctx.log.append(f"whole-episode detection: {len(final)} REMOVE, {len(protected)} protected KEEP, {len(rejected)} low-confidence rejected")
        return

    cues = load_cues(ctx)
    if cues:
        ctx.log.append(f"loaded {len(cues)} audio cue(s)")
    prompt_cues = cues if (cues and bool(ctx.settings["cue_prompt_annotations"])) else None

    client = llm_mod.LLMClient(ctx.settings)
    started = time.monotonic()
    raw = await llm_mod.detect_ads(
        client,
        transcript,
        system_prompt=ctx.settings["detection_prompt"],
        podcast_title=ctx.podcast_title,
        episode_title=ctx.episode_title,
        detection_hints=ctx.detection_hints,
        learned_hints=ctx.learned_hints,
        global_learned_hints=ctx.settings["global_learned_hints"] or None,
        context_budget_tokens=int(ctx.settings["llm_context_budget_tokens"]),
        cues=prompt_cues,
        cue_min_prompt_duration_s=float(ctx.settings["cue_min_prompt_duration_s"]),
        log_lines=ctx.log,
        recorder=record_call,
    )
    elapsed = time.monotonic() - started

    # Post-process against the real audio duration (ffprobe, via download), not
    # transcript.duration: the latter ends at the last word, so when speech runs
    # to the end of the episode the tail gap refinement needs at the edge would
    # never exist and an outro ad's cut gets dragged inward (word_gaps docstring).
    duration = ctx.duration_s or transcript.duration

    if ctx.settings["ad_verification_enabled"]:
        candidates = verification.prepare_candidates(
            raw, transcript, duration=duration,
            snap_tolerance_s=float(ctx.settings["snap_tolerance_s"]),
            min_confidence=float(ctx.settings["min_confidence"]),
            min_duration_s=float(ctx.settings["min_duration_s"]),
        )
        ctx.log.append(f"verification: {len(raw)} raw segment(s) -> {len(candidates)} candidate(s)")
        verified, decisions = await verification.verify_candidates(
            client, candidates, transcript,
            podcast_title=ctx.podcast_title, episode_title=ctx.episode_title,
            detection_hints=ctx.detection_hints, learned_hints=ctx.learned_hints,
            global_learned_hints=ctx.settings["global_learned_hints"] or None,
            context_seconds=float(ctx.settings["ad_verification_context_seconds"]),
            min_confidence=float(ctx.settings["ad_verification_min_confidence"]),
            log_lines=ctx.log, recorder=record_call,
        )
        ctx.metrics["verification_candidates"] = len(candidates)
        ctx.metrics["verification_accepted"] = len(verified)
        ctx.metrics["verification_rejected"] = len(decisions) - len(verified)
        # Gap merging, cue extension, and word refinement are disabled for
        # verified ranges because they could add audio never approved.
        final = finalize_segments(raw, transcript, ctx.settings, duration=duration, cues=cues, verified=verified)
    else:
        final = finalize_segments(raw, transcript, ctx.settings, duration=duration, cues=cues)

    async with factory() as session:
        await session.execute(delete(Segment).where(Segment.episode_id == ctx.episode_id))
        for s in final:
            session.add(
                Segment(
                    episode_id=ctx.episode_id,
                    start_s=s.start,
                    end_s=s.end,
                    category=s.category,
                    confidence=s.confidence,
                    reason=s.reason,
                )
            )
        await session.commit()

    removed = sum(s.duration for s in final)
    ctx.metrics["detect_seconds"] = round(elapsed, 1)
    ctx.metrics["segments_raw"] = len(raw)
    ctx.metrics["segments_final"] = len(final)
    ctx.metrics["ad_seconds_detected"] = round(removed, 1)
    ctx.log.append(
        f"detection: {len(raw)} raw -> {len(final)} final segment(s), "
        f"{removed:.0f}s flagged, LLM time {elapsed:.0f}s"
    )
