"""Conservative candidate verification and final cut safety."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from hushcast.api.episodes import _call_events
from hushcast.detection import llm, verification
from hushcast.detection.segments import AdSegment
from hushcast.pipeline.steps.detect import finalize_segments
from hushcast.settings_store import DEFAULTS, validate_ad_verification_settings
from hushcast.transcription.base import Transcript, TranscriptSegment


def transcript(*lines):
    return Transcript(
        language="en", duration=max(end for _start, end, _text in lines),
        segments=[TranscriptSegment(text=text, start=start, end=end) for start, end, text in lines],
    )


def candidate(start=10, end=30, confidence=0.95, reason="untrusted first-pass reason"):
    return AdSegment(start, end, "sponsor", confidence, reason)


class FakeLLM:
    def __init__(self, answer=None, *, error=None, finish_reason="stop"):
        self.answer = answer
        self.error = error
        self.finish_reason = finish_reason
        self.messages = []
        self.schemas = []
        self.active = 0
        self.max_active = 0

    async def chat(self, messages, *, schema, recorder):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0)
            self.messages.append(messages)
            self.schemas.append(schema)
            if self.error:
                raise self.error
            content = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
            if recorder:
                await recorder({"events": [], "response": content})
            return llm.ChatResult(content, self.finish_reason)
        finally:
            self.active -= 1


async def verify(model, candidates, episode, *, minimum=0.9, context=30, recorder=None):
    return await verification.verify_candidates(
        model, candidates, episode, podcast_title="The Kitchen Table",
        episode_title="A Conversation About Food",
        detection_hints="The hosts sometimes discuss products as editorial subjects.",
        learned_hints="The closing contact details are programme housekeeping.",
        global_learned_hints="Do not confuse topical mentions with ads.",
        context_seconds=context, min_confidence=minimum, recorder=recorder,
    )


def answer(commercial, start_id=None, end_id=None, confidence=0.97, reason="clear decision"):
    return {
        "is_commercial_ad": commercial, "confidence": confidence,
        "start_line_id": start_id, "end_line_id": end_id, "reason": reason,
    }


@pytest.mark.parametrize("text,reason", [
    ("A vintage restaurant guide sells for twenty pounds on a marketplace.", "editorial price discussion"),
    ("Write to our email address and follow our social pages for episode updates.", "programme housekeeping"),
    ("As a joke, I will send you a DVD of that animated film.", "joke without a commercial relationship"),
])
async def test_editorial_candidates_rejected(text, reason):
    episode = transcript((0, 10, "Ordinary conversation."), (10, 30, text), (30, 40, "More discussion."))
    model = FakeLLM(answer(False, confidence=0.98, reason=reason))
    accepted, decisions = await verify(model, [candidate()], episode)
    assert accepted == []
    assert decisions[0].verified is None
    assert text in model.messages[0][1]["content"]
    assert "untrusted first-pass reason" not in str(model.messages)
    assert "The Kitchen Table" in model.messages[0][1]["content"]
    assert "programme housekeeping" in model.messages[0][1]["content"]
    assert model.schemas[0] == verification.VERIFICATION_SCHEMA


async def test_genuine_commercial_accepted_and_recorded():
    episode = transcript((0, 10, "The programme begins."), (10, 30, "Our sponsor offers a paid subscription."),
                         (30, 40, "Back to the story."))
    model = FakeLLM(answer(True, "L002", "L002", reason="paid sponsor message"))
    calls = []

    async def recorder(call):
        calls.append(call)

    accepted, decisions = await verify(model, [candidate()], episode, recorder=recorder)
    assert accepted == [AdSegment(10, 30, "sponsor", 0.97, "paid sponsor message")]
    assert decisions[0].confidence == 0.97
    assert (decisions[0].start_line_id, decisions[0].end_line_id) == ("L002", "L002")
    assert calls[0]["stage"] == "candidate verification"
    assert (calls[0]["candidate_start"], calls[0]["candidate_end"]) == (10, 30)


async def test_underwide_candidate_extends_to_adjacent_commercial_cta():
    episode = transcript((30.474, 56.569, "Paid sponsor message."),
                         (57.309, 59.010, "Find out more at example.com."),
                         (60.973, 70.681, "Back to the programme."))
    model = FakeLLM(answer(True, "L001", "L002", reason="commercial CTA is adjacent"))
    accepted, decisions = await verify(model, [candidate(30.5, 57.3)], episode)
    assert [(item.start, item.end) for item in accepted] == [(30.474, 59.010)]
    assert decisions[0].end_line_id == "L002"
    assert "L002 [57.309-59.010]" in model.messages[0][1]["content"]
    assert "Find out more at example.com" in model.messages[0][1]["content"]
    assert "L003 [60.973-70.681]" in model.messages[0][1]["content"]
    final = finalize_segments([], episode, DEFAULTS, duration=70.681, verified=accepted)
    assert [(item.start, item.end) for item in final] == [(30.474, 59.010)]


async def test_overwide_candidate_contracts_away_editorial_content():
    episode = transcript((0, 10, "Editorial introduction."), (10, 30, "Paid sponsor message."),
                         (30, 50, "Editorial conversation resumes."))
    accepted, _ = await verify(FakeLLM(answer(True, "L002", "L002")), [candidate(0, 50)], episode)
    assert [(item.start, item.end) for item in accepted] == [(10, 30)]


@pytest.mark.parametrize("response,finish_reason", [
    (answer(True, "L002", "L002", confidence=0.89), "stop"),
    ('{"is_commercial_ad": true,', "stop"),
    (answer(True, "L999", "L002"), "stop"),
    (answer(True, "L002", "L999"), "stop"),
    (answer(True, "L003", "L002"), "stop"),
    (answer(True, None, "L002"), "stop"),
    (answer(True, "L002", None), "stop"),
    (answer(True, "L002", "L002"), "length"),
    (answer(False, "L002", "L002"), "stop"),
    ({"is_commercial_ad": True, "confidence": 0.97, "start": 10, "end": 30,
      "reason": "old timestamp contract"}, "stop"),
])
async def test_uncertain_malformed_invalid_or_truncated_response_rejected(response, finish_reason):
    episode = transcript((0, 10, "Before."), (10, 30, "Possible commercial."), (30, 40, "After."))
    accepted, decisions = await verify(
        FakeLLM(response, finish_reason=finish_reason), [candidate()], episode
    )
    assert accepted == []
    assert decisions[0].verified is None


async def test_timeout_rejects_candidate_instead_of_accepting_pass_one():
    episode = transcript((0, 10, "Before."), (10, 30, "Possible commercial."), (30, 40, "After."))
    accepted, decisions = await verify(FakeLLM(error=httpx.ReadTimeout("timed out")), [candidate()], episode)
    assert accepted == []
    assert "timed out" in decisions[0].reason


def test_line_ids_map_to_exact_source_timestamps():
    episode = transcript((0.123, 10.456, "First line."), (12.789, 30.012, "Second line."))
    messages, line_map = verification.build_verifier_messages(
        episode, candidate(0, 30), context_seconds=30,
        podcast_title="A show", episode_title="An episode",
        detection_hints=None, learned_hints=None, global_learned_hints=None,
    )
    assert "L001 [0.123-10.456] First line." in messages[1]["content"]
    assert "L002 [12.789-30.012] Second line." in messages[1]["content"]
    assert verification.parse_verification(
        json.dumps(answer(True, "L001", "L002")), candidate(0, 30), line_map
    )[4:6] == (0.123, 30.012)


def test_unknown_reversed_null_or_outside_context_line_ids_fail_closed():
    episode = transcript((0, 10, "Before."), (10, 30, "Possible commercial."),
                         (30, 40, "After."), (100, 110, "Outside context."))
    _messages, line_map = verification.build_verifier_messages(
        episode, candidate(10, 30), context_seconds=10,
        podcast_title="A show", episode_title="An episode",
        detection_hints=None, learned_hints=None, global_learned_hints=None,
    )
    assert "L004" not in line_map
    for start_id, end_id in (("L999", "L002"), ("L002", "L999"),
                             ("L003", "L002"), (None, "L002"), ("L002", None)):
        with pytest.raises(ValueError):
            verification.parse_verification(
                json.dumps(answer(True, start_id, end_id)), candidate(10, 30), line_map
            )


def test_duplicate_overlap_candidates_are_verified_once_without_merging_adjacent_spots():
    raw = [candidate(0, 56), candidate(0, 59), candidate(65, 80), candidate(79, 93)]
    deduped = verification.deduplicate_candidates(raw)
    assert [(item.start, item.end) for item in deduped] == [(0, 59), (65, 80), (79, 93)]


async def test_verification_requests_are_sequential():
    episode = transcript((0, 10, "Before."), (10, 30, "First candidate."),
                         (30, 40, "Between."), (40, 60, "Second candidate."))
    model = FakeLLM(answer(False))
    await verify(model, [candidate(10, 30), candidate(40, 60)], episode)
    assert model.max_active == 1
    assert len(model.messages) == 2


async def test_llm_extra_params_are_sent_on_verifier_request(monkeypatch):
    seen = []

    def handle(request):
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(answer(True, "L002", "L002"))}, "finish_reason": "stop"}],
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs
    ))
    settings = {**DEFAULTS, "llm_base_url": "http://example.test/v1", "llm_model": "local-model",
                "llm_extra_params": {"reasoning_effort": "none"}}
    episode = transcript((0, 10, "Before."), (10, 30, "Paid sponsor message."), (30, 40, "After."))
    accepted, _ = await verify(llm.LLMClient(settings), [candidate()], episode)
    assert len(accepted) == 1
    assert seen[0]["reasoning_effort"] == "none"
    assert seen[0]["response_format"]["json_schema"] == verification.VERIFICATION_SCHEMA


def test_verified_finalization_does_not_add_unverified_audio():
    episode = transcript((0, 10, "Ad one."), (10, 14, "Programme content."),
                         (14, 24, "Ad two."), (24, 100, "More content."))
    verified = [candidate(0, 10), candidate(14, 24)]
    final = finalize_segments([], episode, DEFAULTS, duration=100, verified=verified)
    assert [(item.start, item.end) for item in final] == [(0, 10), (14, 24)]


def test_verification_disabled_preserves_existing_postprocessing():
    episode = transcript((0, 10, "Ad one."), (10, 14, "Short gap."),
                         (14, 24, "Ad two."), (24, 100, "More content."))
    raw = [candidate(0, 10), candidate(14, 24)]
    legacy = finalize_segments(raw, episode, DEFAULTS, duration=100)
    assert [(item.start, item.end) for item in legacy] == [(0, 24)]


def test_verification_defaults_and_setting_bounds():
    assert DEFAULTS["ad_verification_enabled"] is True
    assert DEFAULTS["ad_verification_min_confidence"] == 0.90
    assert DEFAULTS["ad_verification_context_seconds"] == 30.0
    for values in (
        {"ad_verification_enabled": "true"},
        {"ad_verification_min_confidence": -0.1},
        {"ad_verification_min_confidence": 1.1},
        {"ad_verification_context_seconds": 121},
    ):
        with pytest.raises(ValueError):
            validate_ad_verification_settings(values)


def test_call_phase_metadata_keeps_old_calls_readable():
    assert _call_events(SimpleNamespace(events_json=None)) == ("candidate detection", None, [])
    stored = SimpleNamespace(events_json=json.dumps([
        "stage: candidate verification", "candidate range: 1.6-56.0", "provider rejected response_format",
    ]))
    assert _call_events(stored) == (
        "candidate verification", "1.6-56.0", ["provider rejected response_format"]
    )
