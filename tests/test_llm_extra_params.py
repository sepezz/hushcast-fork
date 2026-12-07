"""Chat completion extra parameters, fallback requests, and call recording."""
import json

import httpx
import pytest

from hushcast.detection import llm
from hushcast.settings_store import DEFAULTS


def settings(extra_params=None):
    return {
        **DEFAULTS,
        "llm_base_url": "http://example.test/v1",
        "llm_model": "test-model",
        "llm_temperature": 0,
        "llm_max_tokens": 1024,
        "llm_extra_params": extra_params if extra_params is not None else {},
    }


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("extra_params", [{}, {"reasoning_effort": "none"}])
async def test_chat_extra_params_and_fallback(monkeypatch, fallback, extra_params):
    requests = []
    recorded = []

    def handle(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        requests.append(body)
        if fallback and "response_format" in body:
            return httpx.Response(400, text="response_format unsupported")
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"segments": []}'}, "finish_reason": "stop"}],
            "usage": {},
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs
    ))

    async def record(call):
        recorded.append(call)

    schema = llm.SEGMENTS_SCHEMA
    messages = [{"role": "system", "content": "Find ads"}]
    result = await llm.LLMClient(settings(extra_params)).chat(messages, schema=schema, recorder=record)
    assert result.content == '{"segments": []}'
    assert len(requests) == (3 if fallback else 1)
    for body in requests:
        assert body["model"] == "test-model"
        assert body["messages"] == messages
        assert body["temperature"] == 0
        assert body["max_tokens"] == 1024
        assert {k: v for k, v in body.items() if k not in {
            "model", "messages", "temperature", "max_tokens", "response_format"
        }} == extra_params
    assert requests[0]["response_format"] == {"type": "json_schema", "json_schema": schema}
    if fallback:
        assert requests[1]["response_format"] == {"type": "json_object"}
        assert "response_format" not in requests[2]
    assert len(recorded) == 1
    for key, value in extra_params.items():
        assert recorded[0]["params"][key] == value
    assert recorded[0]["params"]["model"] == "test-model"


def test_core_fields_rejected_when_client_is_constructed():
    with pytest.raises(ValueError, match="cannot override core fields: model"):
        llm.LLMClient(settings({"model": "other-model"}))


async def test_sensitive_extra_param_redacted_from_recording(monkeypatch):
    recorded = []

    def handle(request):
        assert json.loads(request.content)["access_token"] == "secret-value"
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs
    ))

    async def record(call):
        recorded.append(call)

    await llm.LLMClient(settings({"access_token": "secret-value"})).chat(
        [{"role": "user", "content": "test"}], recorder=record
    )
    assert recorded[0]["params"]["access_token"] == "[redacted]"
