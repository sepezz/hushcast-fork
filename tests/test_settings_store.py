"""Merging stored settings over DEFAULTS."""
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hushcast.models import Setting
from hushcast.settings_store import (
    DEFAULT_DETECTION_PROMPT,
    DEFAULTS,
    get_all,
    invalidate_cache,
    merge_settings,
    set_many,
    validate_delivery_settings,
    validate_llm_extra_params,
)


def test_empty_stored_returns_defaults():
    assert merge_settings({}) == DEFAULTS
    assert merge_settings({})["llm_extra_params"] == {}
    assert merge_settings({})["delete_after_delivery"] is False
    assert merge_settings({})["delivery_grace_minutes"] == 60


@pytest.mark.parametrize("value", [None, 0, -1, 10081, 1.5, "60", True])
def test_delivery_grace_rejects_invalid_values(value):
    with pytest.raises(ValueError, match="delivery_grace_minutes"):
        validate_delivery_settings({"delivery_grace_minutes": value})


@pytest.mark.parametrize("value", [None, 1, "true"])
def test_delivery_switch_requires_boolean(value):
    with pytest.raises(ValueError, match="delete_after_delivery"):
        validate_delivery_settings({"delete_after_delivery": value})


def test_llm_extra_params_merge_from_stored_settings():
    assert merge_settings({"llm_extra_params": {"reasoning_effort": "none"}})[
        "llm_extra_params"
    ] == {"reasoning_effort": "none"}


@pytest.mark.parametrize("key", ["model", "messages", "temperature", "max_tokens", "response_format"])
def test_llm_extra_params_reject_core_fields(key):
    with pytest.raises(ValueError, match=f"cannot override core fields: {key}"):
        validate_llm_extra_params({key: "changed"})


@pytest.mark.parametrize("value", [None, [], "{}"])
def test_llm_extra_params_requires_object(value):
    with pytest.raises(ValueError, match="must be a JSON object"):
        validate_llm_extra_params(value)


async def test_llm_extra_params_persist_through_settings_store():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Setting.__table__.create)
        async with sessions() as session:
            await set_many(session, {"llm_extra_params": {"reasoning_effort": "none"}})
        invalidate_cache()
        async with sessions() as session:
            assert (await get_all(session))["llm_extra_params"] == {"reasoning_effort": "none"}
            with pytest.raises(ValueError, match="cannot override core fields: model"):
                await set_many(session, {"llm_model": "safe", "llm_extra_params": {"model": "unsafe"}})
            assert (await get_all(session))["llm_model"] == DEFAULTS["llm_model"]
    finally:
        invalidate_cache()
        await engine.dispose()


def test_stored_value_overrides_default():
    merged = merge_settings({"detection_prompt": "my own prompt", "mp3_quality": 2})
    assert merged["detection_prompt"] == "my own prompt"
    assert merged["mp3_quality"] == 2


def test_blank_detection_prompt_resets_to_default():
    for blank in ("", "   ", "\n\t "):
        assert merge_settings({"detection_prompt": blank})["detection_prompt"] == DEFAULT_DETECTION_PROMPT


def test_blank_is_preserved_for_other_keys():
    # only detection_prompt opts into reset-on-empty, empty is meaningful elsewhere
    assert merge_settings({"feed_token": ""})["feed_token"] == ""
    assert merge_settings({"global_learned_hints": ""})["global_learned_hints"] == ""


def test_unknown_stored_keys_are_dropped():
    merged = merge_settings({"nope": 1, "mp3_quality": 7})
    assert "nope" not in merged
    assert merged["mp3_quality"] == 7
