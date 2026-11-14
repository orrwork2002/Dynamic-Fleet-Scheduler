"""Unit tests for the Gemini 3.5 Flash-Lite driver swap & time-off assistant."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.gemini_swap_assistant import (
    GEMINI_FLASH_LITE_MODEL,
    GeminiConfigError,
    ParsedSwapIntent,
    build_swap_assistant_prompt,
    parse_driver_swap_request,
    resolve_parsed_swap_intent,
)


def _sample_context():
    driver_slots = [
        {
            "week_of": "2026-10-25",
            "day_idx": 1,
            "day_str": "Mon 26th (W1)",
            "iso_date": "2026-10-26",
            "shift": "Morning Shift",
            "vehicle": "731",
        },
        {
            "week_of": "2026-10-25",
            "day_idx": 6,
            "day_str": "Sat 31st (W1)",
            "iso_date": "2026-10-31",
            "shift": "Morning Shift",
            "vehicle": "731",
        },
    ]
    available_days = [
        {
            "key": "2026-10-25|1",
            "week_of": "2026-10-25",
            "day_idx": 1,
            "day_str": "Mon 26th (W1)",
            "iso_date": "2026-10-26",
            "on_shift": True,
        },
        {
            "key": "2026-10-25|6",
            "week_of": "2026-10-25",
            "day_idx": 6,
            "day_str": "Sat 31st (W1)",
            "iso_date": "2026-10-31",
            "on_shift": True,
        },
    ]
    teammate_names = ["Alex", "Taylor", "Avery"]
    teammate_slots = [
        {
            "driver": "Alex",
            "week_of": "2026-10-25",
            "day_idx": 3,
            "day_str": "Wed 28th (W1)",
            "iso_date": "2026-10-28",
            "shift": "Morning Shift",
            "vehicle": "745",
        }
    ]
    open_slots = [
        {
            "week_of": "2026-10-25",
            "day_idx": 4,
            "day_str": "Thu 29th (W1)",
            "iso_date": "2026-10-29",
            "shift": "Morning Shift",
            "vehicle": "758",
        }
    ]
    return driver_slots, available_days, teammate_names, teammate_slots, open_slots


def test_model_constant_is_locked_to_flash_lite() -> None:
    assert GEMINI_FLASH_LITE_MODEL == "gemini-3.5-flash-lite"


def test_empty_message_returns_clarify_without_api_call() -> None:
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    res = parse_driver_swap_request(
        driver_name="Jordan",
        user_message="   ",
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
        api_key="fake-key",
    )
    assert res.action_type == "clarify"
    assert res.clarification_question


def test_missing_api_key_raises_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    with pytest.raises(GeminiConfigError):
        parse_driver_swap_request(
            driver_name="Jordan",
            user_message="I want Saturday off",
            driver_slots=driver_slots,
            available_days=available_days,
            teammate_names=teammate_names,
            teammate_slots=teammate_slots,
            open_slots=open_slots,
        )


def test_parse_time_off_uses_flash_lite_and_minimal_thinking() -> None:
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    fake_json = ParsedSwapIntent(
        action_type="time_off",
        time_off_day_keys=["2026-10-25|6"],
        reason_notes="Requested Saturday off",
        summary="Requesting Sat 31st (W1) off.",
    ).model_dump_json()

    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = SimpleNamespace(text=fake_json)

    with patch("google.genai.Client", return_value=mock_client) as mock_ctor:
        res = parse_driver_swap_request(
            driver_name="Jordan",
            user_message="I want Saturday off",
            driver_slots=driver_slots,
            available_days=available_days,
            teammate_names=teammate_names,
            teammate_slots=teammate_slots,
            open_slots=open_slots,
            api_key="test-key",
        )

    mock_ctor.assert_called_once_with(api_key="test-key")
    call_kwargs = mock_client.models.generate_content.call_args.kwargs
    assert call_kwargs["model"] == "gemini-3.5-flash-lite"
    assert call_kwargs["config"].thinking_config.thinking_level.lower() == "minimal"
    assert res.action_type == "time_off"
    assert res.time_off_day_keys == ["2026-10-25|6"]


def test_parse_give_shift_normalizes_teammate_alias() -> None:
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    raw = ParsedSwapIntent(
        action_type="give_shift",
        source_slot_idx=0,
        target_driver="Avry",  # alias for Avery
        summary="Give Monday shift to Avery.",
    )
    resolved = resolve_parsed_swap_intent(
        raw,
        driver_name="Jordan",
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
    )
    assert resolved.action_type == "give_shift"
    assert resolved.source_slot_idx == 0
    assert resolved.target_driver == "Avery"


def test_invalid_slot_index_downgrades_to_clarify() -> None:
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    raw = ParsedSwapIntent(
        action_type="give_shift",
        source_slot_idx=99,
        target_driver="Alex",
    )
    resolved = resolve_parsed_swap_intent(
        raw,
        driver_name="Jordan",
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
    )
    assert resolved.action_type == "clarify"
    assert resolved.clarification_question


def test_prompt_builder_includes_schedule_context() -> None:
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    prompt = build_swap_assistant_prompt(
        driver_name="Jordan",
        user_message="give my shift on monday to Alex",
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
        today_iso="2026-10-25",
    )
    assert "Jordan" in prompt
    assert "Mon 26th (W1)" in prompt
    assert "Van 731" in prompt
    assert "Alex" in prompt


def test_aq_key_retries_with_vertexai_on_access_token_type_unsupported() -> None:
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    fake_json = ParsedSwapIntent(
        action_type="time_off",
        time_off_day_keys=["2026-10-25|6"],
        summary="Requesting Sat 31st (W1) off.",
    ).model_dump_json()

    first_client = MagicMock()
    first_client.models.generate_content.side_effect = RuntimeError(
        "401 UNAUTHENTICATED: ACCESS_TOKEN_TYPE_UNSUPPORTED"
    )
    vertex_client = MagicMock()
    vertex_client.models.generate_content.return_value = SimpleNamespace(text=fake_json)

    with patch("google.genai.Client", side_effect=[first_client, vertex_client]) as mock_ctor:
        res = parse_driver_swap_request(
            driver_name="Jordan",
            user_message="I want Saturday off",
            driver_slots=driver_slots,
            available_days=available_days,
            teammate_names=teammate_names,
            teammate_slots=teammate_slots,
            open_slots=open_slots,
            api_key="AQ.test-vertex-express-key",
        )

    assert mock_ctor.call_count == 2
    assert mock_ctor.call_args_list[0].kwargs == {"api_key": "AQ.test-vertex-express-key"}
    assert mock_ctor.call_args_list[1].kwargs == {"vertexai": True, "api_key": "AQ.test-vertex-express-key"}
    assert res.action_type == "time_off"
