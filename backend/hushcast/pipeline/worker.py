"""In-process asyncio queue worker: runs pipeline steps for queued episodes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import traceback
from collections.abc import Awaitable, Callable

import httpx
from sqlalchemy import select

from .. import settings_store
from ..config import get_config
from ..db import session_factory
from ..detection.gemini_quota import QuotaDeferred, preflight
from ..detection.whole_episode import WholeEpisodeDetectionError
from ..episode_exclusions import matching_exclusion
from ..errors import RateLimitError, TranscriptionJobFailed
from ..models import Episode, Feed, Job, NotificationIncident, utcnow
from ..notification_outbox import observe, resolve, resolve_episode_failures, safe_text
from ..transcription.openai_compat import build_transcriber
from . import state
from .context import EpisodeContext
from .steps import cues, cut, detect, download, finalize, transcribe

log = logging.getLogger(__name__)

StepFn = Callable[[EpisodeContext], Awaitable[None]]

# (job step name, episode status while running, step fn)
FULL_PIPELINE: list[tuple[str, str, StepFn]] = [
    ("download", state.DOWNLOADING, download.run),
    ("transcribe", state.TRANSCRIBING, transcribe.run),
    # cues reuses TRANSCRIBING: _run_step skips the transition when the status
    # is unchanged (same trick finalize uses with CUTTING)
    ("cues", state.TRANSCRIBING, cues.run),
    ("detect", state.DETECTING, detect.run),
    ("cut", state.CUTTING, cut.run),
    ("finalize", state.CUTTING, finalize.run),
]
WHITELISTED_PIPELINE: list[tuple[str, str, StepFn]] = [
    ("download", state.DOWNLOADING, download.run),
    ("cut", state.CUTTING, cut.run),
    ("finalize", state.CUTTING, finalize.run),
]

TRANSIENT_ERRORS = (httpx.TransportError, httpx.TimeoutException, RateLimitError)
STEP_ATTEMPTS = 3
# Steps whose HTTP timeout is user-configurable: step -> (settings key, where in the UI)
STEP_TIMEOUT_SETTINGS = {
    "transcribe": ("transcription_timeout_s", "Settings → Transcription → Timeout"),
    "detect": ("llm_timeout_s", "Settings → Ad detection (LLM) → Timeout"),
    "cues": ("cue_remote_timeout_s", "Settings → Audio cues → Remote timeout"),
}


def _describe_error(exc: BaseException, step_name: str, settings: dict) -> str:
    """Human-readable error text (httpx timeout exceptions stringify to nothing)."""
    detail = str(exc).strip()
    if isinstance(exc, httpx.TimeoutException):
        msg = "the server did not respond in time"
        hint = STEP_TIMEOUT_SETTINGS.get(step_name)
        if hint:
            key, where = hint
            try:
                timeout_s = float(settings.get(key) or 0)
            except (TypeError, ValueError):
                timeout_s = 0.0
            if timeout_s:
                msg = f"no response from the server within {timeout_s:.0f}s"
            msg += f", consider raising the timeout under {where}"
        return f"timed out: {msg}"
    if isinstance(exc, httpx.ConnectError):
        return f"could not connect to the server ({detail or 'connection refused or unreachable'})"
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
# Cap how long we'll sit idle honoring a provider's Retry-After, so one slow
# provider response can't block the worker loop indefinitely.
MAX_RATE_LIMIT_WAIT_S = 120.0


class Worker:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        self.pending: set[int] = set()  # ids queued or running (dedup)
        self.active: dict[int, str] = {}  # episode_id -> current step
        self._tasks: list[asyncio.Task] = []
        self._stopping = False
        self._wake_lock = asyncio.Lock()

    async def start(self) -> None:
        # Support a full stop/start cycle (tests run several app lifespans in
        # one process): clear the stop flag and rebuild the queue, which binds
        # to the event loop that first uses it.
        self._stopping = False
        self.queue = asyncio.Queue()
        self.pending.clear()
        self.active.clear()
        async with session_factory()() as session:
            settings = await settings_store.get_all(session)
        concurrency = max(1, int(settings["max_concurrent_episodes"]))
        self._tasks = [asyncio.create_task(self._consumer(i)) for i in range(concurrency)]
        await self.resume()
        log.info("worker started with concurrency=%d", concurrency)

    async def stop(self) -> None:
        self._stopping = True
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    async def resume(self) -> None:
        """Re-queue episodes whose in-flight work was lost to a restart."""
        async with session_factory()() as session:
            # Jobs still marked running/pending were interrupted by the restart,
            # close them out so the audit log doesn't show phantom in-flight work.
            orphans = (
                await session.execute(
                    select(Job).where(Job.status.in_(("running", "pending")))
                )
            ).scalars().all()
            for job in orphans:
                job.status = "failed"
                job.error = "interrupted by server restart"
                job.finished_at = utcnow()
            if orphans:
                await session.commit()
                log.info("closed %d job(s) orphaned by restart", len(orphans))
        async with session_factory()() as session:
            rows = (
                await session.execute(
                    select(Episode).where(Episode.status.in_(state.RESUMABLE))
                    .order_by(Episode.created_at, Episode.id)
                )
            ).scalars().all()
            for ep in rows:
                if ep.status != state.QUEUED:
                    ep.status = state.QUEUED
            await session.commit()
        for ep in rows:
            self.enqueue(ep.id)
        if rows:
            log.info("resumed %d episode(s) after restart", len(rows))
        await self.wake_quota_waiters()

    async def wake_quota_waiters(self) -> int:
        """Move due quota waits into the existing deduplicated episode queue."""
        async with self._wake_lock:
            async with session_factory()() as session:
                rows = (
                    await session.execute(
                        select(Episode).where(
                            Episode.status == state.WAITING_QUOTA,
                            Episode.quota_ready_at <= utcnow(),
                        ).order_by(Episode.quota_ready_at, Episode.created_at, Episode.id)
                    )
                ).scalars().all()
                for episode in rows:
                    state.validate_transition(episode.status, state.QUEUED)
                    episode.status = state.QUEUED
                    episode.status_detail = None
                    episode.quota_ready_at = None
                if rows:
                    await session.commit()
            for episode in rows:
                self.enqueue(episode.id)
        if rows:
            log.info("Gemini quota available: requeued %d episode(s)", len(rows))
        return len(rows)

    async def _defer_for_quota(self, episode_id: int, wait: QuotaDeferred) -> None:
        async with session_factory()() as session:
            episode = await session.get(Episode, episode_id)
            if episode is None:
                return
            state.validate_transition(episode.status, state.WAITING_QUOTA)
            episode.status = state.WAITING_QUOTA
            episode.quota_ready_at = wait.ready_at
            episode.status_detail = f"Waiting for Gemini quota until {wait.ready_at.isoformat()} ({wait.reason})"
            await session.commit()
        log.info("episode %d waiting for Gemini quota until %s (%s)", episode_id,
                 wait.ready_at.isoformat(), wait.reason)

    def enqueue(self, episode_id: int) -> bool:
        if episode_id in self.pending:
            return False
        self.pending.add(episode_id)
        self.queue.put_nowait(episode_id)
        return True

    async def _consumer(self, n: int) -> None:
        while not self._stopping:
            episode_id = await self.queue.get()
            try:
                await self._process(episode_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("unhandled error processing episode %d", episode_id)
                try:
                    async with session_factory()() as session:
                        settings = await settings_store.get_all(session)
                        await observe(session, kind="system_warning", key=f"system:worker:{episode_id}",
                                      reason="worker_unhandled", open_after=1,
                                      subject="[Hushcast] Worker requires attention",
                                      body=f"Episode ID: {episode_id}. Processing stopped outside a normal job step. Review Hushcast logs.",
                                      settings=settings)
                        await session.commit()
                except Exception:
                    log.error("could not persist worker warning for episode %d", episode_id)
            finally:
                self.pending.discard(episode_id)
                self.active.pop(episode_id, None)
                self.queue.task_done()

    async def _process(self, episode_id: int) -> None:
        factory = session_factory()
        async with factory() as session:
            episode = await session.get(Episode, episode_id)
            if episode is None or episode.status != state.QUEUED:
                return
            feed = await session.get(Feed, episode.feed_id)
            if feed and matching_exclusion(episode.title, feed.excluded_title_phrases):
                state.validate_transition(episode.status, state.SKIPPED)
                episode.status = state.SKIPPED
                await session.commit()
                return
            settings = await settings_store.get_all(session)
            ctx = EpisodeContext(
                episode_id=episode.id,
                feed_id=episode.feed_id,
                episode_title=episode.title,
                podcast_title=feed.title if feed else "",
                guid=episode.guid,
                source_enclosure_url=episode.source_enclosure_url,
                whitelisted=bool(feed and feed.whitelisted),
                detection_hints=feed.detection_hints if feed else None,
                learned_hints=feed.learned_hints if feed else None,
                config=get_config(),
                settings=settings,
            )

        cut_only = episode.reprocess_from_step == "cut"
        pipeline = WHITELISTED_PIPELINE if ctx.whitelisted else FULL_PIPELINE
        if cut_only:
            # Keep this intent in SQLite so retries and restarts preserve manual corrections.
            # Download reuses a retained original or fetches it again when cleanup removed it.
            pipeline = [step for step in FULL_PIPELINE if step[0] in ("download", "cut", "finalize")]
        if not cut_only and not ctx.whitelisted and settings.get("ad_detection_mode") == "whole_episode":
            try:
                await preflight(settings)
            except QuotaDeferred as wait:
                await self._defer_for_quota(episode_id, wait)
                return
        for step_name, status, fn in pipeline:
            if step_name == "transcribe":
                endpoint = str(settings.get("transcription_base_url") or "")
                outage_key = "whisper:" + hashlib.sha256(endpoint.encode()).hexdigest()[:24]
                async with factory() as session:
                    outage = (await session.execute(select(NotificationIncident).where(
                        NotificationIncident.incident_key == outage_key,
                        NotificationIncident.status == "open",
                    ))).scalar_one_or_none()
                    if outage is not None:
                        episode = await session.get(Episode, episode_id)
                        state.validate_transition(episode.status, state.QUEUED)
                        episode.status = state.QUEUED
                        await session.commit()
                        asyncio.create_task(self._enqueue_later(episode_id, 300))
                        return
            self.active[episode_id] = step_name
            ok = await self._run_step(ctx, step_name, status, fn)
            if not ok:
                return
            # carry duration forward for later steps
            async with factory() as session:
                episode = await session.get(Episode, episode_id)
                if ctx.duration_s and episode and not episode.duration_s:
                    episode.duration_s = ctx.duration_s
                    await session.commit()

        async with factory() as session:
            episode = await session.get(Episode, episode_id)
            if episode is not None:
                state.validate_transition(episode.status, state.PROCESSED)
                episode.status = state.PROCESSED
                episode.status_detail = None
                episode.retry_count = 0
                episode.last_failed_step = None
                episode.reprocess_from_step = None
                await resolve_episode_failures(session, episode_id)
                await resolve(session, key=f"system:worker:{episode_id}",
                              subject="[Hushcast] Worker recovered",
                              body=f"Episode ID: {episode_id}. Processing completed successfully.",
                              settings=settings)
                await session.commit()
        log.info("episode %d processed", episode_id)

    async def _enqueue_later(self, episode_id: int, delay: int) -> None:
        await asyncio.sleep(delay)
        if not self._stopping:
            self.enqueue(episode_id)

    async def _run_step(
        self, ctx: EpisodeContext, step_name: str, status: str, fn: StepFn
    ) -> bool:
        factory = session_factory()
        async with factory() as session:
            episode = await session.get(Episode, ctx.episode_id)
            if episode is None:
                return False
            feed = await session.get(Feed, episode.feed_id)
            if feed and matching_exclusion(episode.title, feed.excluded_title_phrases):
                if episode.status != state.QUEUED:
                    state.validate_transition(episode.status, state.QUEUED)
                    episode.status = state.QUEUED
                state.validate_transition(episode.status, state.SKIPPED)
                episode.status = state.SKIPPED
                await session.commit()
                return False
            if episode.status != status:
                state.validate_transition(episode.status, status)
                episode.status = status
            job = Job(episode_id=ctx.episode_id, step=step_name, status="running", started_at=utcnow())
            session.add(job)
            await session.commit()
            job_id = job.id
            ctx.progress_job_id = job_id

        log_start = len(ctx.log)
        error: str | None = None
        whole_episode_terminal = False
        failure_code = "processing_error"
        whisper_connectivity = False
        quota_wait: QuotaDeferred | None = None
        for attempt in range(1, STEP_ATTEMPTS + 1):
            try:
                await fn(ctx)
                error = None
                break
            except QuotaDeferred as wait:
                quota_wait = wait
                ctx.log.append(f"waiting for Gemini quota until {wait.ready_at.isoformat()} ({wait.reason})")
                break
            except TRANSIENT_ERRORS as exc:
                whisper_connectivity = step_name == "transcribe" and isinstance(exc, (httpx.ConnectError, httpx.TimeoutException))
                failure_code = "service_unavailable" if whisper_connectivity else "transient_exhausted"
                error = _describe_error(exc, step_name, ctx.settings)
                ctx.log.append(f"attempt {attempt}/{STEP_ATTEMPTS} failed: {error}")
                if attempt == STEP_ATTEMPTS:
                    ctx.log.append(f"giving up on {step_name} after {STEP_ATTEMPTS} attempts")
                if attempt < STEP_ATTEMPTS:
                    delay = 5 * attempt
                    if isinstance(exc, RateLimitError) and exc.retry_after:
                        delay = min(max(delay, exc.retry_after), MAX_RATE_LIMIT_WAIT_S)
                        ctx.log.append(f"provider asked us to wait {exc.retry_after:.0f}s, sleeping {delay:.0f}s")
                    await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                whole_episode_terminal = isinstance(exc, WholeEpisodeDetectionError)
                failure_code = "transcription_failed" if isinstance(exc, TranscriptionJobFailed) else (
                    exc.reason_code if whole_episode_terminal else "processing_error"
                )
                error = _describe_error(exc, step_name, ctx.settings)
                ctx.log.append(f"step failed: {error}")
                log.debug("step %s traceback:\n%s", step_name, traceback.format_exc())
                break

        async with factory() as session:
            job = await session.get(Job, job_id)
            episode = await session.get(Episode, ctx.episode_id)
            job.finished_at = utcnow()
            job.log_text = "\n".join(ctx.log[log_start:])[:20000]
            job.metrics_json = json.dumps(ctx.metrics)
            if quota_wait is not None:
                job.status = "waiting"
                if episode is not None:
                    state.validate_transition(episode.status, state.WAITING_QUOTA)
                    episode.status = state.WAITING_QUOTA
                    episode.quota_ready_at = quota_wait.ready_at
                    episode.status_detail = f"Waiting for Gemini quota until {quota_wait.ready_at.isoformat()} ({quota_wait.reason})"
                log.info("episode %d waiting for Gemini quota until %s (%s)",
                         ctx.episode_id, quota_wait.ready_at.isoformat(), quota_wait.reason)
            elif error is None:
                job.status = "success"
                if step_name == "transcribe":
                    endpoint = str(ctx.settings.get("transcription_base_url") or "")
                    key = "whisper:" + hashlib.sha256(endpoint.encode()).hexdigest()[:24]
                    incident = (await session.execute(select(NotificationIncident).where(
                        NotificationIncident.incident_key == key,
                        NotificationIncident.status == "open",
                    ))).scalar_one_or_none()
                    if incident is not None:
                        if incident.safe_reason_code == "recovery_1":
                            await resolve(session, key=key, subject="[Hushcast] Service recovered: Whisper",
                                          body="Transcription service succeeded twice. Queued episodes will resume.", settings=ctx.settings)
                        else:
                            incident.safe_reason_code = "recovery_1"
            else:
                job.status = "failed"
                job.error = error[:2000]
                if episode is not None:
                    episode.status = state.FAILED
                    episode.status_detail = f"{step_name}: {error}"[:2000]
                    # Budget is per-step: a step failing again extends the streak,
                    # a different step failing starts a fresh one.
                    if episode.last_failed_step == step_name:
                        episode.retry_count += 1
                    else:
                        episode.last_failed_step = step_name
                        episode.retry_count = 1
                    # Notify exactly once, on the attempt that exhausts the budget
                    # (a manual retry resets retry_count to 0, so this can fire again
                    # on a later streak). Past this point requeue_failed() stops
                    # auto-retrying it, so it's stuck until a human looks.
                    # max(..., 1): retries=0 means "never auto-retry", so the
                    # first failure is already terminal.
                    max_retries = max(1, int(ctx.settings["max_episode_retries"]))
                    if whole_episode_terminal or failure_code == "transcription_failed":
                        # Saved-job failures and exhausted detection attempts are
                        # terminal. Require a manual retry rather than submitting
                        # the same work again through the scheduler.
                        episode.retry_count = max_retries
                    whisper_open = False
                    if whisper_connectivity:
                        endpoint = str(ctx.settings.get("transcription_base_url") or "")
                        key = "whisper:" + hashlib.sha256(endpoint.encode()).hexdigest()[:24]
                        prior = (await session.execute(select(NotificationIncident).where(
                            NotificationIncident.incident_key == key
                        ))).scalar_one_or_none()
                        confirmed = True
                        if prior is not None and prior.status == "pending" and prior.occurrence_count >= 2:
                            try:
                                await asyncio.wait_for(build_transcriber(ctx.settings).health_check(), timeout=35)
                                confirmed = False
                            except Exception:
                                pass
                        if confirmed:
                            incident = await observe(session, kind="whisper_unavailable", key=key,
                                                     reason="service_unavailable", open_after=3,
                                                     subject="[Hushcast] Whisper unavailable",
                                                     body="Transcription service connection or timeout failures. Hushcast will retry episodes.",
                                                     settings=ctx.settings)
                            whisper_open = incident.status == "open"
                        elif prior is not None:
                            prior.status = "resolved"
                            prior.resolved_at = utcnow()
                        if whisper_open:
                            state.validate_transition(episode.status, state.QUEUED)
                            episode.status = state.QUEUED
                            episode.status_detail = "Waiting for transcription service recovery"
                            episode.retry_count = 0
                            asyncio.create_task(self._enqueue_later(ctx.episode_id, 300))
                    if episode.retry_count == max_retries and not whisper_open:
                        kind = "gemini_failed" if whole_episode_terminal else "processing_failed"
                        details = f" Details: {safe_text(error, 400)}" if failure_code == "transcription_failed" else ""
                        failed_runs = ("Automatic retry stopped." if whole_episode_terminal or failure_code == 'transcription_failed'
                                       else f'Failed runs: {episode.retry_count}.')
                        await observe(session, kind=kind,
                                      key=f"episode:{ctx.episode_id}:job:{job_id}", reason=failure_code,
                                      subject="[Hushcast] Gemini processing failed" if whole_episode_terminal else "[Hushcast] Episode processing failed",
                                      body=f"Podcast: {safe_text(ctx.podcast_title)}. Episode: {safe_text(ctx.episode_title)}. Step: {step_name}. Reason: {failure_code}. {failed_runs} Manual retry required.{details}",
                                      settings=ctx.settings)
            await session.commit()
        return error is None and quota_wait is None


worker = Worker()
