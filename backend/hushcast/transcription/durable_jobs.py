"""Consume local Whisper jobs without a deadline for audio processing."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx

from ..errors import TranscriptionJobFailed

POLL_SECONDS = 3


def save_ticket(path: Path, ticket: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(ticket))
    temp.replace(path)


async def transcribe_job(provider, audio: Path, data: dict, mime: str) -> dict | None:
    root = f"{provider.base_url}/audio/jobs"
    path = audio.with_name(audio.name + ".whisper-job.json")
    signature = {"url": provider.base_url, "model": provider.model, "params": data}
    try:
        ticket = json.loads(path.read_text())
        if ticket.get("signature") != signature:
            ticket = None
    except (OSError, ValueError):
        ticket = None

    async def report(stage: str, percent=None, **extra):
        callback = getattr(provider, "progress_callback", None)
        if callback:
            await callback({"stage": stage, "percent": percent, **extra})

    # These deadlines protect individual connections, not total processing time.
    timeout = httpx.Timeout(connect=10, read=30, write=300, pool=10)
    async with httpx.AsyncClient(timeout=timeout, headers=provider._headers()) as client:
        if ticket is None:
            capabilities = await client.get(root + "/capabilities")
            if capabilities.status_code in (404, 405):
                return None
            capabilities.raise_for_status()
            if not capabilities.json().get("durable_jobs"):
                return None
            ticket = {"id": str(uuid4()), "signature": signature, "accepted": False}
            save_ticket(path, ticket)
        job_id = ticket["id"]
        recovered_uploads = 0
        await report("connecting", job_id=job_id)
        while True:
            try:
                response = await client.get(root + f"/{job_id}")
                if response.status_code == 404 and not ticket["accepted"]:
                    await report("uploading", job_id=job_id)
                    with audio.open("rb") as file:
                        response = await client.post(root, data={
                            "job_id": job_id, "model": provider.model,
                            "word_timestamps": str(provider.word_timestamps).lower(),
                            **{key: str(data[key]) for key in ("language", "prompt") if key in data},
                        }, files={"file": (audio.name, file, mime)})
                if response.status_code == 404:
                    raise TranscriptionJobFailed(f"Whisper lost saved job {job_id}. Manual retry will create a new job.")
                if response.status_code >= 500:
                    await report("reconnecting", job_id=job_id, detail="Whisper is temporarily unavailable. Checking the saved job again.")
                    await asyncio.sleep(POLL_SECONDS)
                    continue
                if response.status_code not in (200, 202):
                    raise TranscriptionJobFailed(f"Whisper job request failed: HTTP {response.status_code}: {response.text[:1000]}")
                job = response.json()
                ticket["accepted"] = True
                save_ticket(path, ticket)
                await report(job["stage"], job.get("progress"), job_id=job_id)
                if job["status"] == "failed":
                    if job.get('failure_code') == 'input_missing' and job.get('retryable') and recovered_uploads < 2:
                        recovered_uploads += 1
                        await report('uploading', job_id=job_id, detail='Restoring the retained audio to the saved job.')
                        with audio.open('rb') as file:
                            restored = await client.post(root, data={
                                'job_id':job_id, 'model':provider.model,
                                'word_timestamps':str(provider.word_timestamps).lower(),
                                **{key:str(data[key]) for key in ('language','prompt') if key in data},
                            }, files={'file':(audio.name,file,mime)})
                        restored.raise_for_status()
                        continue
                    raise TranscriptionJobFailed(f"Whisper job {job_id} failed: {job.get('error') or 'Unknown error'}")
                if job["status"] == "completed":
                    result = await client.get(root + f"/{job_id}/result")
                    if result.status_code >= 500:
                        await report("reconnecting", job_id=job_id, detail="Transcript is complete. Waiting to retrieve the saved result.")
                        await asyncio.sleep(POLL_SECONDS)
                        continue
                    result.raise_for_status()
                    return result.json()
            except httpx.TransportError:
                await report("reconnecting", job_id=job_id, detail="Connection lost. Waiting to reconnect to the saved transcription job.")
            await asyncio.sleep(POLL_SECONDS)
