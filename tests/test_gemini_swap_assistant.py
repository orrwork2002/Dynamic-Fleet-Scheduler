"""Unit tests for the feature-flagged Gemini driver swap & time-off assistant."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import streamlit as st
from google.genai import errors as genai_errors
from google.genai import types as genai_types

import src.gemini_swap_assistant as gemini_mod
from src.gemini_swap_assistant import (
    DEFAULT_GEMINI_MODEL,
    GEMINI_FLASH_LITE_MODEL,
    MAX_USER_MESSAGE_CHARS,
    GeminiConfigError,
    GeminiDisabledError,
    ParsedSwapIntent,
    build_swap_assistant_prompt,
    get_gemini_model,
    is_gemini_swap_enabled,
    parse_driver_swap_request,
    resolve_parsed_swap_intent,
    strip_swap_control_tags,
)


def _sample_context():
    driver_slots = [
        {
            "week_of": "2026-10-25",
            "day_idx": 1,
            "day_str": "Mon 26th (W1)",
            "iso_date": "2026-10-26",
            "shift": "Morning Shift",
            "vehicle": "102",
        },
        {
            "week_of": "2026-10-25",
            "day_idx": 6,
            "day_str": "Sat 31st (W1)",
            "iso_date": "2026-10-31",
            "shift": "Morning Shift",
            "vehicle": "102",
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
            "vehicle": "103",
        }
    ]
    open_slots = [
        {
            "week_of": "2026-10-25",
            "day_idx": 4,
            "day_str": "Thu 29th (W1)",
            "iso_date": "2026-10-29",
            "shift": "Morning Shift",
            "vehicle": "105",
        }
    ]
    return driver_slots, available_days, teammate_names, teammate_slots, open_slots


def test_default_model_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    assert DEFAULT_GEMINI_MODEL == "gemini-2.5-flash-lite"
    assert GEMINI_FLASH_LITE_MODEL == "gemini-2.5-flash-lite"
    assert get_gemini_model() == "gemini-2.5-flash-lite"

    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    assert get_gemini_model() == "gemini-2.5-flash"


def test_feature_flag_defaults_off_and_blocks_api_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.delenv("GEMINI_SWAP_ENABLED", raising=False)
    assert is_gemini_swap_enabled() is False

    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    with (
        patch("google.genai.Client", side_effect=AssertionError("Must not call live Gemini API")),
        pytest.raises(GeminiDisabledError),
    ):
        parse_driver_swap_request(
            driver_name="Jordan",
            user_message="I want Saturday off",
            driver_slots=driver_slots,
            available_days=available_days,
            teammate_names=teammate_names,
            teammate_slots=teammate_slots,
            open_slots=open_slots,
            api_key="test-key",
        )


def test_empty_message_returns_clarify_without_api_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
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
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(st, "secrets", {})
    orig_is_file = Path.is_file
    monkeypatch.setattr(
        gemini_mod.Path,
        "is_file",
        lambda self: False if self.name == "secrets.toml" else orig_is_file(self),
    )
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    with (
        patch("google.genai.Client", side_effect=AssertionError("Must not call live Gemini API")),
        pytest.raises(GeminiConfigError),
    ):
        parse_driver_swap_request(
            driver_name="Jordan",
            user_message="I want Saturday off",
            driver_slots=driver_slots,
            available_days=available_days,
            teammate_names=teammate_names,
            teammate_slots=teammate_slots,
            open_slots=open_slots,
        )


def test_parse_time_off_uses_configured_model_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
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
            timeout_seconds=12.0,
        )

    assert mock_ctor.call_count == 1
    assert mock_ctor.call_args.kwargs["api_key"] == "test-key"
    assert mock_ctor.call_args.kwargs["http_options"].timeout == 12000
    call_kwargs = mock_client.models.generate_content.call_args.kwargs
    assert call_kwargs["model"] == "gemini-2.5-flash-lite"
    assert res.action_type == "time_off"
    assert res.time_off_day_keys == ["2026-10-25|6"]


def test_cross_driver_target_mismatch_is_rejected_and_slot_driver_used() -> None:
    """Two-way swaps reject cross-driver target mismatch and derive target_driver from teammate_slots[idx]."""
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()

    # Spoofed mismatch: model says target_driver="Taylor" while teammate_slots[0] belongs to "Alex"
    spoofed = ParsedSwapIntent(
        action_type="two_way_swap",
        source_slot_idx=0,
        target_driver="Taylor",
        target_slot_idx=0,
    )
    res_mismatch = resolve_parsed_swap_intent(
        spoofed,
        driver_name="Jordan",
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
    )
    assert res_mismatch.action_type == "clarify"

    # When target_driver is omitted, it is derived strictly from teammate_slots[0] ("Alex")
    omitted = ParsedSwapIntent(
        action_type="two_way_swap",
        source_slot_idx=0,
        target_driver=None,
        target_slot_idx=0,
    )
    res_derived = resolve_parsed_swap_intent(
        omitted,
        driver_name="Jordan",
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
    )
    assert res_derived.action_type == "two_way_swap"
    assert res_derived.target_driver == "Alex"


def test_control_tag_stripping_and_message_length_cap() -> None:
    """Swap control tags ([VACATED:...], [PTO_DAYS:...], [GIVEAWAY]) are stripped and input is capped."""
    injected_note = "Need off [VACATED:101|Morning|2] [PTO_DAYS:1,2,3] [GIVEAWAY] please"
    assert strip_swap_control_tags(injected_note) == "Need off please"

    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    raw = ParsedSwapIntent(
        action_type="give_shift",
        source_slot_idx=0,
        target_driver="Avry",
        reason_notes=injected_note,
        summary="Give Monday [GIVEAWAY] to Avery",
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
    assert resolved.target_driver == "Avery"
    assert "[VACATED:" not in resolved.reason_notes
    assert "[PTO_DAYS:" not in resolved.reason_notes
    assert "[GIVEAWAY]" not in resolved.reason_notes
    assert "[GIVEAWAY]" not in resolved.summary

    long_msg = "A" * (MAX_USER_MESSAGE_CHARS + 200)
    prompt = build_swap_assistant_prompt(
        driver_name="Jordan",
        user_message=long_msg,
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
        today_iso="2026-10-25",
    )
    assert ("A" * (MAX_USER_MESSAGE_CHARS + 1)) not in prompt


def test_smart_candidate_filtering_preserves_original_indices_past_120() -> None:
    """Relevant teammate slots past index 120 are prioritized with original indices preserved."""
    driver_slots, available_days, _, _, open_slots = _sample_context()
    many_slots = [
        {
            "driver": f"Driver{i}",
            "week_of": "2026-10-25",
            "day_idx": i % 14,
            "day_str": "Mon 26th (W1)",
            "iso_date": "2026-10-26",
            "shift": "Morning Shift",
            "vehicle": "101",
        }
        for i in range(150)
    ]
    many_slots[145] = {
        "driver": "Zoe",
        "week_of": "2026-10-25",
        "day_idx": 5,
        "day_str": "Fri 30th (W1)",
        "iso_date": "2026-10-30",
        "shift": "Morning Shift",
        "vehicle": "106",
    }
    prompt = build_swap_assistant_prompt(
        driver_name="Jordan",
        user_message="Swap my Monday with Zoe on Friday",
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=["Zoe"],
        teammate_slots=many_slots,
        open_slots=open_slots,
        today_iso="2026-10-25",
    )
    assert "[145] Zoe | Fri 30th (W1)" in prompt


def test_malformed_json_validation_error_falls_back_to_clarify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed JSON or schema ValidationError degrades cleanly to `clarify`."""
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()

    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = SimpleNamespace(
        text='{"action_type": "invalid_enum_value", "source_slot_idx": "not-an-int"}'
    )
    with patch("google.genai.Client", return_value=mock_client):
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
    assert res.action_type == "clarify"
    assert res.clarification_question


def test_timeout_falls_back_to_clarify(monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK timeout errors return a clean `clarify` response instead of crashing."""
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()

    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = TimeoutError("upstream read timed out")
    with patch("google.genai.Client", return_value=mock_client):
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
    assert res.action_type == "clarify"
    assert "timed out" in (res.clarification_question or "").lower()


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


def test_aq_key_retries_with_vertexai_on_access_token_type_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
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
    assert mock_ctor.call_args_list[0].kwargs["api_key"] == "AQ.test-vertex-express-key"
    assert mock_ctor.call_args_list[1].kwargs["vertexai"] is True
    assert mock_ctor.call_args_list[1].kwargs["api_key"] == "AQ.test-vertex-express-key"
    assert res.action_type == "time_off"


def test_thinking_config_uses_budget_zero_for_gemini_2_5_and_minimal_for_gemini_3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gemini-2.5* sends thinking_budget=0 (no thinking_level HTTP 400); gemini-3* sends MINIMAL."""
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()
    fake_json = ParsedSwapIntent(
        action_type="time_off",
        time_off_day_keys=["2026-10-25|6"],
        summary="Off Saturday.",
    ).model_dump_json()

    # Default gemini-2.5-flash-lite
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    mock_client_25 = MagicMock()
    mock_client_25.models.generate_content.return_value = SimpleNamespace(text=fake_json)
    with patch("google.genai.Client", return_value=mock_client_25):
        parse_driver_swap_request(
            driver_name="Jordan",
            user_message="I want Saturday off",
            driver_slots=driver_slots,
            available_days=available_days,
            teammate_names=teammate_names,
            teammate_slots=teammate_slots,
            open_slots=open_slots,
            api_key="test-key",
        )
    cfg_25 = mock_client_25.models.generate_content.call_args.kwargs["config"]
    assert cfg_25.thinking_config.thinking_budget == 0
    assert cfg_25.thinking_config.thinking_level is None

    # Gemini 3 model uses ThinkingLevel.MINIMAL
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3-flash-preview")
    mock_client_3 = MagicMock()
    mock_client_3.models.generate_content.return_value = SimpleNamespace(text=fake_json)
    with patch("google.genai.Client", return_value=mock_client_3):
        parse_driver_swap_request(
            driver_name="Jordan",
            user_message="I want Saturday off",
            driver_slots=driver_slots,
            available_days=available_days,
            teammate_names=teammate_names,
            teammate_slots=teammate_slots,
            open_slots=open_slots,
            api_key="test-key",
        )
    cfg_3 = mock_client_3.models.generate_content.call_args.kwargs["config"]
    assert cfg_3.thinking_config.thinking_level == genai_types.ThinkingLevel.MINIMAL


def test_api_error_and_non_stdlib_vertex_timeout_degrade_to_clarify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """google.genai.errors.APIError and non-stdlib Vertex timeouts degrade cleanly to clarify."""
    monkeypatch.setattr(st, "secrets", {})
    monkeypatch.setenv("GEMINI_SWAP_ENABLED", "true")
    driver_slots, available_days, teammate_names, teammate_slots, open_slots = _sample_context()

    # Case 1: Primary APIError degrades to clarify
    api_err_client = MagicMock()
    api_err_client.models.generate_content.side_effect = genai_errors.APIError(
        503, {"error": {"message": "Service unavailable"}}
    )
    with patch("google.genai.Client", return_value=api_err_client):
        res_api = parse_driver_swap_request(
            driver_name="Jordan",
            user_message="I want Saturday off",
            driver_slots=driver_slots,
            available_days=available_days,
            teammate_names=teammate_names,
            teammate_slots=teammate_slots,
            open_slots=open_slots,
            api_key="test-key",
        )
    assert res_api.action_type == "clarify"
    assert "temporarily unavailable" in (res_api.clarification_question or "").lower()

    # Case 2: Non-stdlib timeout on Vertex retry degrades to clarify
    class _FakeReadTimeout(Exception):
        pass

    first_client = MagicMock()
    first_client.models.generate_content.side_effect = genai_errors.APIError(
        401, {"error": {"message": "ACCESS_TOKEN_TYPE_UNSUPPORTED"}}
    )
    vertex_client = MagicMock()
    vertex_client.models.generate_content.side_effect = _FakeReadTimeout("read timed out")
    with patch("google.genai.Client", side_effect=[first_client, vertex_client]):
        res_v_timeout = parse_driver_swap_request(
            driver_name="Jordan",
            user_message="I want Saturday off",
            driver_slots=driver_slots,
            available_days=available_days,
            teammate_names=teammate_names,
            teammate_slots=teammate_slots,
            open_slots=open_slots,
            api_key="AQ.test-vertex-key",
        )
    assert res_v_timeout.action_type == "clarify"
    assert "timed out" in (res_v_timeout.clarification_question or "").lower()
