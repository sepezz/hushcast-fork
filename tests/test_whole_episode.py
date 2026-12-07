"""Offline replay with redacted episode text and preserved line/timing decisions."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from hushcast.detection.whole_episode import (
    INVENTORY_SCHEMA,
    WHOLE_EPISODE_PROMPT,
    MappedSpan,
    WholeEpisodeDetectionError,
    as_cut_segments,
    build_request,
    detect_whole_episode,
    parse_inventory,
)
from hushcast.settings_store import DEFAULTS
from hushcast.transcription.base import Transcript, TranscriptSegment

FIXTURES = Path(__file__).parent / "fixtures" / "whole_episode"


def fixture(name: str, suffix: str):
    return json.loads((FIXTURES / f"{name}_{suffix}.json").read_text())


def transcript(name: str) -> Transcript:
    return Transcript.from_json_dict(fixture(name, "transcript"))


def sample_transcript() -> Transcript:
    return Transcript(None, 9, [
        TranscriptSegment("advert", 0.5, 2.0),
        TranscriptSegment("station ident", 2.3, 3.0),
        TranscriptSegment("own show prize", 3.1, 4.0),
        TranscriptSegment("other show trailer", 4.5, 5.0),
        TranscriptSegment("staged dialogue commercial", 5.0, 6.0),
        TranscriptSegment("programme", 6.2, 7.0),
    ])


def item(first, last=None, kind="third_party_ad", confidence=0.98):
    return {"start_line_id": first, "end_line_id": last or first, "kind": kind,
            "reason": "test", "confidence": confidence}


def keep(first, last=None, kind="station_ident"):
    return {"start_line_id": first, "end_line_id": last or first, "kind": kind, "reason": "test"}


def parse(removes, keeps=(), transcript_value=None, finish="stop"):
    value = {"remove": removes, "protected_keep": keeps}
    return parse_inventory(json.dumps(value), finish, transcript_value or sample_transcript())


@pytest.mark.parametrize("name,podcast,episode", [
    ("mystery", "James O'Brien's Mystery Hour", "Who's filtering these callers?"),
    ("lunchbox", "Lunchbox Envy", "83: ⭐ Why Some Chefs Hate Getting Michelin Stars"),
])
def test_golden_request_and_response_replay(name, podcast, episode):
    tr = transcript(name)
    benchmark = fixture(name, "sanitized_request")["body"]
    # Preserve benchmark input and parameters while applying the current removal policy.
    expected = {**benchmark, "messages": [dict(m) for m in benchmark["messages"]]}
    expected["messages"][0]["content"] = WHOLE_EPISODE_PROMPT
    expected["max_tokens"] = DEFAULTS["whole_episode_llm_max_response_tokens"]
    expected["response_format"] = {"type": "json_schema", "json_schema": INVENTORY_SCHEMA}
    assert build_request(tr, podcast, episode, DEFAULTS) == expected
    assert len(benchmark["messages"]) == 2
    assert len(benchmark["messages"][1]["content"].splitlines()) == len(tr.segments) + 3
    assert benchmark["messages"][1]["content"].splitlines()[3].startswith("L0001 [")
    raw = fixture(name, "raw_gemini_response")["choices"][0]
    selected, protected, rejected = parse_inventory(raw["message"]["content"], raw["finish_reason"], tr)
    assert not rejected
    expected = fixture(name, "timestamp_mapping")
    for actual, stored in ((selected, expected["remove"]), (protected, expected["protected_keep"])):
        assert [(x.start_line_id, x.end_line_id, x.kind, x.start)
                for x in actual] == [(x["start_line_id"], x["end_line_id"], x["kind"], x["start_s"])
                                  for x in stored]
        for mapped, reference in zip(actual, stored, strict=True):
            if name == "mystery" and mapped.end_line_id == "L1100":
                # The benchmark capped the final line to audio duration. The
                # production contract uses the exact source transcript end.
                assert mapped.end == tr.segments[-1].end == 3286.775
                assert reference["end_s"] == 3286.752438
            else:
                assert mapped.end == reference["end_s"]
    if name == "mystery":
        cuts, out_of_media = as_cut_segments(selected, 3286.752438)
        assert not out_of_media and len(cuts) == len(selected)
        assert [(cut.start, cut.end) for cut in cuts[:-1]] == [(s.start, s.end) for s in selected[:-1]]
        assert cuts[-1].start == 3266.677
        assert cuts[-1].end == 3286.752438
        assert len(selected) == 11
        # Ten known commercial blocks, with the last Haribo spot and its legal tail split.
        expected_blocks = [(1, 11), (226, 243), (573, 602), (874, 902), (1083, 1100)]
        chosen = {int(x.start_line_id[1:]) + i for x in selected
                  for i in range(int(x.end_line_id[1:]) - int(x.start_line_id[1:]) + 1)}
        commercial = {line for a, b in expected_blocks for line in range(a, b + 1)}
        durations = {i: line.end - line.start for i, line in enumerate(tr.segments, 1)}
        assert sum(durations[i] for i in chosen - commercial) == 0  # false-positive speech seconds
        assert sum(durations[i] for i in commercial - chosen) == 0  # false-negative speech seconds
        assert all(i not in chosen for i in range(12, 14))  # ident
        assert all(i not in chosen for i in range(129, 138))  # own game, checked also by set equality
    else:
        cuts, out_of_media = as_cut_segments(selected, 2890.76)
        assert not out_of_media
        assert [(cut.start, cut.end) for cut in cuts] == [(s.start, s.end) for s in selected]
        assert [(x.start, x.end) for x in selected] == [(1.603, 30.013), (30.474, 59.010)]
        chosen = {i for x in selected for i in range(int(x.start_line_id[1:]), int(x.end_line_id[1:]) + 1)}
        commercial = set(range(1, 14))
        durations = {i: line.end - line.start for i, line in enumerate(tr.segments, 1)}
        assert sum(durations[i] for i in chosen - commercial) == 0
        assert sum(durations[i] for i in commercial - chosen) == 0
        assert any(int(x.start_line_id[1:]) <= 13 <= int(x.end_line_id[1:]) for x in selected)
        assert all(i not in chosen for i in range(14, len(tr.segments) + 1))


def test_multiple_ad_kinds_and_exact_boundaries():
    tr = sample_transcript()
    removes = [item("L0001"), item("L0004", kind="other_show_promo"),
               item("L0005", kind="sponsorship")]
    selected, protected, rejected = parse(removes, [keep("L0002"), keep("L0003", kind="current_show_promo")], tr)
    assert not rejected
    assert [(x.start, x.end) for x in selected] == [(0.5, 2), (4.5, 5), (5, 6)]
    assert [(x.start, x.end) for x in protected] == [(2.3, 3), (3.1, 4)]
    cuts, out_of_media = as_cut_segments(selected, 9.0)
    assert not out_of_media
    assert [x.category for x in cuts] == ["third_party_ad", "other_show_promo", "sponsorship"]
    assert selected[1].end == selected[2].start  # separate ranges, no invented merge


def test_physical_media_clamp_only_changes_out_of_bounds_edges():
    spans = [
        MappedSpan("L0001", "L0001", 10.25, 20.75, "third_party_ad", "internal", 0.99),
        MappedSpan("L0002", "L0002", 30.0, 40.0, "third_party_ad", "internal", 0.99),
        MappedSpan("L0003", "L0003", 3266.677, 3286.775, "third_party_ad", "final", 1.0),
    ]
    cuts, rejected = as_cut_segments(spans, 3286.752438)
    assert not rejected
    assert [(c.start, c.end) for c in cuts] == [
        (10.25, 20.75), (30.0, 40.0), (3266.677, 3286.752438),
    ]
    assert spans[-1].end == 3286.775  # mapped diagnostic value is unchanged
    assert len(cuts) == len(spans)  # no bridging or merging


def test_negative_start_clamps_to_zero():
    span = MappedSpan("L0001", "L0001", -0.25, 3.0, "third_party_ad", "start", 0.99)
    cuts, rejected = as_cut_segments([span], 10.0)
    assert not rejected
    assert [(c.start, c.end) for c in cuts] == [(0.0, 3.0)]


@pytest.mark.parametrize("start,end", [(10.0, 11.0), (11.0, 12.0), (-2.0, -1.0)])
def test_range_outside_media_is_rejected(start, end):
    span = MappedSpan("L0001", "L0001", start, end, "third_party_ad", "outside", 0.99)
    cuts, rejected = as_cut_segments([span], 10.0)
    assert cuts == []
    assert rejected == [span]


def test_media_clamp_preserves_untranscribed_gap_and_separate_ads():
    selected, _, _ = parse([item("L0001"), item("L0002")])
    cuts, rejected = as_cut_segments(selected, 9.0)
    assert not rejected
    assert [(cut.start, cut.end) for cut in cuts] == [(0.5, 2.0), (2.3, 3.0)]


def test_adjacent_ads_with_untranscribed_gap_stay_separate():
    selected, _, _ = parse([item("L0001"), item("L0002")])
    assert [(x.start, x.end) for x in selected] == [(0.5, 2.0), (2.3, 3.0)]


def test_programme_transition_protected():
    selected, protected, _ = parse([item("L0005")], [keep("L0006", kind="programme_transition")])
    assert selected[0].end == 6.0
    assert protected[0].start == 6.2


@pytest.mark.parametrize("remove,keeps", [
    ([item("L9999")], []),
    ([item("L0002", "L0001")], []),
    ([item("L0001", "L0002")], [keep("L0002")]),
    ([item("L0001"), item("L0001")], []),
    ([item("L0002"), item("L0001")], []),
])
def test_invalid_ranges_fail_closed(remove, keeps):
    with pytest.raises(WholeEpisodeDetectionError):
        parse(remove, keeps)


def test_low_confidence_is_rejected_without_cut():
    selected, protected, rejected = parse([item("L0001", confidence=.89)], [keep("L0002")])
    assert selected == [] and len(rejected) == 1 and len(protected) == 1


@pytest.mark.parametrize("content,finish", [
    ('{"remove":', "stop"),
    ('{"remove":[],"protected_keep":[]}', "length"),
    ('{"remove":[],"protected_keep":[],"extra":1}', "stop"),
])
def test_malformed_truncated_or_non_strict_content_fails(content, finish):
    with pytest.raises(WholeEpisodeDetectionError):
        parse_inventory(content, finish, sample_transcript())


class FakeClient:
    def __init__(self, outcomes, requests):
        self.outcomes = outcomes
        self.requests = requests

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def post(self, url, json, headers, extensions=None):
        if extensions:
            await extensions["trace"]("http11.send_request_body.complete", {})
        self.requests.append((url, json, headers))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == 200:
            content = json_module.dumps({"remove": [item("L0001")], "protected_keep": []})
            payload = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130}}
        elif outcome == "malformed":
            payload = {"choices": [{"message": {"content": "bad"}, "finish_reason": "stop"}]}
        else:
            payload = {"error": "temporary"}
        return httpx.Response(outcome if isinstance(outcome, int) else 200, json=payload)


json_module = json


@pytest.mark.parametrize("outcomes,expected_attempts,expected_delays,success", [
    ([200], 1, [], True),
    ([503, 200], 2, [10], True),
    ([503, 504, 200], 3, [10, 30], True),
    ([503, 502, 500], 3, [10, 30], False),
    ([429, 200], 2, [10], True),
    ([400], 1, [], False),
    (["malformed"], 1, [], False),
    ([httpx.ConnectError("offline"), 200], 2, [10], True),
    ([httpx.ReadTimeout("slow"), 200], 2, [10], True),
])
async def test_retry_budget_and_no_secret_logging(monkeypatch, tmp_path, outcomes, expected_attempts, expected_delays, success):
    secret = "test-secret-do-not-log"
    key_file = tmp_path / "key"
    key_file.write_text(secret)
    settings = dict(DEFAULTS, whole_episode_llm_api_key_file=str(key_file), gemini_quota_enabled=False)
    requests, calls, delays, logs = [], [], [], []
    # One client instance is constructed per attempt, so share the outcome queue.
    remaining = list(outcomes)
    monkeypatch.setattr("hushcast.detection.whole_episode.httpx.AsyncClient",
                        lambda **_: FakeClient(remaining, requests))

    @asynccontextmanager
    async def no_quota(_settings, _episode_id, _estimated_tokens):
        yield 1

    async def no_record(*_args, **_kwargs):
        pass

    from hushcast.detection import gemini_quota

    monkeypatch.setattr(gemini_quota.limiter, "attempt", no_quota)
    monkeypatch.setattr(gemini_quota, "complete_attempt", no_record)

    async def record(call):
        calls.append(call)

    async def sleep(seconds):
        delays.append(seconds)

    if success:
        selected, _, _ = await detect_whole_episode(sample_transcript(), "Show", "Episode", settings,
                                                     recorder=record, log_lines=logs, sleep=sleep)
        assert len(selected) == 1
    else:
        with pytest.raises(WholeEpisodeDetectionError):
            await detect_whole_episode(sample_transcript(), "Show", "Episode", settings,
                                       recorder=record, log_lines=logs, sleep=sleep)
    assert len(requests) == expected_attempts
    assert len(calls) == expected_attempts
    assert delays == expected_delays
    assert secret not in repr(calls) + repr(logs)
    assert all(r[2]["Authorization"] == f"Bearer {secret}" for r in requests)
    assert [c["status_code"] for c in calls] == [o if isinstance(o, int) else (200 if o == "malformed" else None) for o in outcomes[:expected_attempts]]


@pytest.mark.parametrize("file_state", ["missing", "empty"])
async def test_missing_api_key_fails_before_request(monkeypatch, tmp_path, file_state):
    path = tmp_path / "key"
    if file_state == "empty":
        path.write_text("")
    settings = dict(DEFAULTS, whole_episode_llm_api_key_file=str(path))
    with pytest.raises(WholeEpisodeDetectionError):
        await detect_whole_episode(sample_transcript(), "Show", "Episode", settings)


def test_settings_are_separate_and_validated():
    from hushcast.settings_store import merge_settings, validate_whole_episode_settings

    merged = merge_settings({"ad_detection_mode": "whole_episode"})
    assert merged["llm_extra_params"] == {}  # legacy provider stays independent
    assert merged["whole_episode_llm_extra_params"] == {"reasoning_effort": "medium"}
    assert merged["whole_episode_llm_max_response_tokens"] == 32768
    for bad in ({"ad_detection_mode": "unknown"},
                {"whole_episode_llm_extra_params": {"model": "override"}},
                {"whole_episode_llm_extra_params": {"api_key": "unsafe"}},
                {"whole_episode_llm_timeout_s": 0}):
        with pytest.raises(ValueError):
            validate_whole_episode_settings(bad)


async def test_unreadable_key_file_fails_safely(monkeypatch, tmp_path):
    key_file = tmp_path / "key"
    key_file.write_text("secret")
    settings = dict(DEFAULTS, whole_episode_llm_api_key_file=str(key_file))
    original = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == key_file:
            raise PermissionError("denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(WholeEpisodeDetectionError, match="unreadable"):
        await detect_whole_episode(sample_transcript(), "Show", "Episode", settings)


async def test_mode_dispatch_bypasses_local_detector_and_cues(monkeypatch):
    from types import SimpleNamespace

    from hushcast.detection import whole_episode
    from hushcast.pipeline.steps import detect as detect_step

    stored = []

    class Result:
        def scalars(self):
            return self

        def all(self):
            return []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def execute(self, *_):
            return Result()

        def add(self, row):
            stored.append(row)

        async def commit(self):
            pass

    monkeypatch.setattr(detect_step, "session_factory", lambda: Session)
    monkeypatch.setattr(detect_step, "load_transcript", lambda _: sample_transcript())
    monkeypatch.setattr(detect_step, "load_cues", lambda _: pytest.fail("cues loaded in whole mode"))
    monkeypatch.setattr(detect_step.llm_mod, "detect_ads", lambda *_a, **_k: pytest.fail("Pass 1 called"))

    async def inventory(*_args, **_kwargs):
        selected, protected, rejected = parse([item("L0001")], [keep("L0002")])
        return selected, protected, rejected

    monkeypatch.setattr(whole_episode, "detect_whole_episode", inventory)
    ctx = SimpleNamespace(episode_id=1, settings=dict(DEFAULTS, ad_detection_mode="whole_episode"),
                          duration_s=1.5, log=[], metrics={}, podcast_title="Show", episode_title="Episode")
    await detect_step.run(ctx)
    assert len(stored) == 1
    assert stored[0].start_s == 0.5 and stored[0].end_s == 1.5
    assert stored[0].category == "third_party_ad"
    assert "protected KEEP" in "\n".join(ctx.log)
    assert "media clamp" in "\n".join(ctx.log)


async def test_whole_mode_requires_original_media_duration_before_inference(monkeypatch):
    from types import SimpleNamespace

    from hushcast.pipeline.steps import detect as detect_step

    class Result:
        def scalars(self):
            return self

        def all(self):
            return []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def execute(self, *_):
            return Result()

    monkeypatch.setattr(detect_step, "session_factory", lambda: Session)
    monkeypatch.setattr(detect_step, "load_transcript", lambda _: sample_transcript())
    monkeypatch.setattr(detect_step.whole_episode, "detect_whole_episode",
                        lambda *_a, **_kw: pytest.fail("inference called without media duration"))
    ctx = SimpleNamespace(episode_id=1, settings=dict(DEFAULTS, ad_detection_mode="whole_episode"),
                          duration_s=None, log=[])
    with pytest.raises(WholeEpisodeDetectionError, match="source media duration"):
        await detect_step.run(ctx)


async def test_existing_segments_are_not_reused_in_whole_mode(monkeypatch):
    from types import SimpleNamespace

    from hushcast.pipeline.steps import detect as detect_step

    class Result:
        def scalars(self):
            return self

        def all(self):
            return [object()]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def execute(self, *_):
            return Result()

    monkeypatch.setattr(detect_step, "session_factory", lambda: Session)
    ctx = SimpleNamespace(episode_id=1, settings=dict(DEFAULTS, ad_detection_mode="whole_episode"), log=[])
    with pytest.raises(WholeEpisodeDetectionError, match="stored detection segments"):
        await detect_step.run(ctx)


async def test_worker_does_not_multiply_provider_retry_budget(monkeypatch):
    from types import SimpleNamespace

    from hushcast.models import Episode, Job
    from hushcast.pipeline import worker as worker_module

    episode = Episode(id=1, status="transcribing", retry_count=0, last_failed_step=None)
    jobs = {}
    calls = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, model, ident):
            return episode if model is Episode else jobs.get(ident)

        def add(self, row):
            if isinstance(row, Job):
                row.id = 1
                jobs[1] = row

        async def commit(self):
            pass

    monkeypatch.setattr(worker_module, "session_factory", lambda: Session)
    async def record_alert(*_, **__):
        return None

    monkeypatch.setattr(worker_module, "observe", record_alert)
    ctx = SimpleNamespace(episode_id=1, episode_title="Episode", podcast_title="Show",
                          settings=dict(DEFAULTS), log=[], metrics={})

    async def failed_detection(_):
        calls.append(1)
        raise WholeEpisodeDetectionError("three provider attempts exhausted")

    okay = await worker_module.Worker()._run_step(ctx, "detect", "detecting", failed_detection)
    assert not okay
    assert len(calls) == 1  # the outer three-step retry loop did not rerun detection
    assert episode.retry_count == DEFAULTS["max_episode_retries"]  # scheduler cannot requeue automatically
    assert episode.status == "failed"


async def test_default_legacy_dispatch_uses_existing_detector(monkeypatch):
    from types import SimpleNamespace

    from hushcast.pipeline.steps import detect as detect_step

    called = []

    class Result:
        def scalars(self):
            return self

        def all(self):
            return []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def execute(self, *_):
            return Result()

        async def commit(self):
            pass

    async def legacy(*_args, **_kwargs):
        called.append("legacy")
        return []

    monkeypatch.setattr(detect_step, "session_factory", lambda: Session)
    monkeypatch.setattr(detect_step, "load_transcript", lambda _: sample_transcript())
    monkeypatch.setattr(detect_step, "load_cues", lambda _: None)
    monkeypatch.setattr(detect_step.llm_mod, "LLMClient", lambda _: object())
    monkeypatch.setattr(detect_step.llm_mod, "detect_ads", legacy)
    ctx = SimpleNamespace(episode_id=1, settings=dict(DEFAULTS, ad_verification_enabled=False),
                          duration_s=None, log=[], metrics={}, podcast_title="Show", episode_title="Episode",
                          detection_hints=None, learned_hints=None)
    await detect_step.run(ctx)
    assert called == ["legacy"]


@pytest.mark.parametrize("outcomes,expected", [
    ([200], [("preparing", 1), ("waiting_quota", 1), ("sending", 1), ("waiting", 1), ("checking", 1)]),
    ([503, 200], [("preparing", 1), ("waiting_quota", 1), ("sending", 1), ("waiting", 1),
                  ("retrying", 1), ("waiting_quota", 2), ("sending", 2), ("waiting", 2), ("checking", 2)]),
])
async def test_live_detection_progress(monkeypatch, tmp_path, outcomes, expected):
    from hushcast.detection import gemini_quota

    key_file = tmp_path / "key"
    key_file.write_text("test-key")
    settings = dict(DEFAULTS, whole_episode_llm_api_key_file=str(key_file), gemini_quota_enabled=False)
    remaining, events = list(outcomes), []

    async def report(stage, attempt):
        events.append((stage, attempt))

    @asynccontextmanager
    async def no_quota(*_args):
        yield 1

    async def noop(*_args, **_kwargs):
        pass

    monkeypatch.setattr(gemini_quota.limiter, "attempt", no_quota)
    monkeypatch.setattr(gemini_quota, "complete_attempt", noop)
    monkeypatch.setattr("hushcast.detection.whole_episode.httpx.AsyncClient",
                        lambda **_: FakeClient(remaining, []))
    await detect_whole_episode(sample_transcript(), "Show", "Episode", settings, progress=report, sleep=noop)
    assert events == expected


def test_premium_promotion_cut_and_podcast_guidance():
    tr = Transcript(None, 30, [
        TranscriptSegment("Before we begin, become a Vanguard Easter and get an extra episode every Thursday.", 0, 8),
        TranscriptSegment("Join our Patreon to sign up. Now on to the film review.", 8, 12),
        TranscriptSegment("The film opens with a memorable sequence.", 12, 30),
    ])
    hint = "Vanguard Easter is a transcription of Vanguardista, the show's paid membership."
    request = build_request(tr, "Kermode & Mayo's Take", "Review", DEFAULTS, detection_hints=hint)
    assert hint in request["messages"][1]["content"]
    assert "premium_promo" in request["messages"][0]["content"]
    selected, _, rejected = parse([item("L0001", kind="premium_promo")], transcript_value=tr)
    cuts, outside = as_cut_segments(selected, 30)
    assert not rejected and not outside
    assert [(cut.start, cut.end, cut.category) for cut in cuts] == [(0, 8, "premium_promo")]


def test_completion_budget_and_concise_results_policy():
    request = build_request(sample_transcript(), "Show", "Episode", DEFAULTS)
    assert request["max_tokens"] == 32768
    assert "at most 12 words" in request["messages"][0]["content"]
    assert "no introduction, Markdown, commentary" in request["messages"][0]["content"]
