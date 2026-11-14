"""Gemini 3.5 Flash-Lite natural-language assistant for driver swap and time-off requests."""

from __future__ import annotations

from datetime import date
import os
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field
import streamlit as st

from src.models import OPEN_SHIFTS_KEY, normalize_driver_name

# Strictly locked to Flash-Lite to minimize token cost and preserve higher-tier usage limits.
GEMINI_FLASH_LITE_MODEL: str = "gemini-3.5-flash-lite"


class GeminiConfigError(RuntimeError):
    """Raised when no Gemini API key is configured in environment or Streamlit secrets."""


class ParsedSwapIntent(BaseModel):
    """Structured output schema returned by Gemini 3.5 Flash-Lite."""

    action_type: Literal[
        "time_off",
        "give_shift",
        "two_way_swap",
        "claim_open_shift",
        "clarify",
    ] = Field(
        description=(
            "The classified request type: "
            "'time_off' to take day(s) off / drop a scheduled shift; "
            "'give_shift' to give a scheduled shift 1-way to a teammate; "
            "'two_way_swap' to trade one of the driver's shifts with a teammate's shift; "
            "'claim_open_shift' to pick up an open/empty van shift; "
            "'clarify' if the request is ambiguous or missing required details."
        )
    )
    time_off_day_keys: List[str] = Field(
        default_factory=list,
        description="List of exact day keys (e.g. '2026-10-25|6') from the Available Days list when action_type is 'time_off'.",
    )
    source_slot_idx: Optional[int] = Field(
        default=None,
        description="0-based index into the requesting driver's scheduled slots list when giving away or trading a shift.",
    )
    target_driver: Optional[str] = Field(
        default=None,
        description="Exact teammate name from the Valid Teammates list for 'give_shift' or 'two_way_swap'.",
    )
    target_slot_idx: Optional[int] = Field(
        default=None,
        description=(
            "0-based index into the Target Slots list (teammate shifts for 'two_way_swap', "
            "or open shifts for 'claim_open_shift')."
        ),
    )
    reason_notes: str = Field(
        default="",
        description="Brief dispatch note or reason extracted from the driver's message.",
    )
    summary: str = Field(
        default="",
        description="Short 1-sentence human-readable summary of the proposed request.",
    )
    clarification_question: Optional[str] = Field(
        default=None,
        description="Question to ask the driver when action_type is 'clarify'.",
    )


from pathlib import Path
import tomllib


def _extract_key_from_mapping(mapping: Any) -> Optional[str]:
    """Extracts GEMINI_API_KEY / GOOGLE_API_KEY from a flat or sectioned secrets mapping."""
    if not hasattr(mapping, "__getitem__"):
        return None
    for secret_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "gemini_api_key", "google_api_key"):
        try:
            if secret_name in mapping:
                val = str(mapping[secret_name]).strip()
                if val:
                    return val
        except Exception:
            pass
    try:
        keys = list(mapping.keys()) if hasattr(mapping, "keys") else []
    except Exception:
        keys = []
    for section_name in keys:
        try:
            sub = mapping[section_name]
            if hasattr(sub, "keys"):
                nested = _extract_key_from_mapping(sub)
                if nested:
                    return nested
        except Exception:
            pass
    return None


def get_gemini_api_key() -> Optional[str]:
    """Resolves GEMINI_API_KEY (or GOOGLE_API_KEY) from env vars, st.secrets, or .streamlit/secrets.toml."""
    env_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if env_key:
        return env_key
    try:
        found = _extract_key_from_mapping(st.secrets)
        if found:
            return found
    except Exception:
        pass
    repo_root = Path(__file__).resolve().parent.parent
    for candidate_path in (
        repo_root / ".streamlit" / "secrets.toml",
        repo_root / "streamlit" / "secrets.toml",
        repo_root / "secrets.toml",
    ):
        try:
            if candidate_path.is_file():
                with candidate_path.open("rb") as f:
                    data = tomllib.load(f)
                found = _extract_key_from_mapping(data)
                if found:
                    return found
        except Exception:
            pass
    return None


def build_swap_assistant_prompt(
    *,
    driver_name: str,
    user_message: str,
    driver_slots: List[Dict[str, Any]],
    available_days: List[Dict[str, Any]],
    teammate_names: List[str],
    teammate_slots: List[Dict[str, Any]],
    open_slots: List[Dict[str, Any]],
    today_iso: Optional[str] = None,
) -> str:
    """Builds a compact, grounded prompt containing the driver's schedule and valid targets."""
    today_str = today_iso or date.today().isoformat()

    lines: List[str] = [
        f"Today's date: {today_str}",
        f"Requesting driver: {driver_name}",
        f"Driver's message: {user_message.strip()!r}",
        "",
        "Valid Teammates:",
        ", ".join(teammate_names) if teammate_names else "(none)",
        "",
        f"{driver_name}'s Scheduled Shifts (use index for source_slot_idx):",
    ]
    if driver_slots:
        for idx, sl in enumerate(driver_slots):
            lines.append(
                f"  [{idx}] {sl.get('day_str')} ({sl.get('iso_date')}) | {sl.get('shift')} | Van {sl.get('vehicle')}"
            )
    else:
        lines.append("  (no scheduled shifts)")

    lines.append("")
    lines.append("Available Days for Time-Off / PTO (use exact key for time_off_day_keys):")
    if available_days:
        for d_item in available_days:
            status_tag = "ON SHIFT" if d_item.get("on_shift") else "OFF"
            lines.append(
                f"  key={d_item['key']} | {d_item['day_str']} ({d_item['iso_date']}) | {status_tag}"
            )
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("Open Shifts Available to Claim (use index for target_slot_idx if action_type='claim_open_shift'):")
    if open_slots:
        for idx, sl in enumerate(open_slots[:40]):
            lines.append(
                f"  [{idx}] {sl.get('day_str')} ({sl.get('iso_date')}) | {sl.get('shift')} | Van {sl.get('vehicle')}"
            )
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("Teammate Scheduled Shifts (use index for target_slot_idx if action_type='two_way_swap'):")
    if teammate_slots:
        for idx, sl in enumerate(teammate_slots[:120]):
            lines.append(
                f"  [{idx}] {sl.get('driver')} | {sl.get('day_str')} ({sl.get('iso_date')}) | {sl.get('shift')} | Van {sl.get('vehicle')}"
            )
    else:
        lines.append("  (none)")

    return "\n".join(lines)


def resolve_parsed_swap_intent(
    parsed: ParsedSwapIntent,
    *,
    driver_name: str,
    driver_slots: List[Dict[str, Any]],
    available_days: List[Dict[str, Any]],
    teammate_names: List[str],
    teammate_slots: List[Dict[str, Any]],
    open_slots: List[Dict[str, Any]],
) -> ParsedSwapIntent:
    """Validates and normalizes Gemini's structured output against actual schedule records."""
    valid_day_keys = {str(d["key"]) for d in available_days}
    teammate_lookup = {name.lower(): name for name in teammate_names}

    norm_target_driver: Optional[str] = None
    if parsed.target_driver:
        candidate = normalize_driver_name(parsed.target_driver)
        if candidate.lower() in teammate_lookup:
            norm_target_driver = teammate_lookup[candidate.lower()]
        elif parsed.target_driver.strip().lower() in teammate_lookup:
            norm_target_driver = teammate_lookup[parsed.target_driver.strip().lower()]

    if parsed.action_type == "time_off":
        valid_keys = [k for k in parsed.time_off_day_keys if k in valid_day_keys]
        if not valid_keys:
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question=(
                    "Which specific date(s) in the published schedule would you like off?"
                ),
            )
        return parsed.model_copy(update={"time_off_day_keys": valid_keys, "target_driver": None})

    if parsed.action_type == "give_shift":
        if parsed.source_slot_idx is None or not (0 <= parsed.source_slot_idx < len(driver_slots)):
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question=(
                    f"Which of your scheduled shifts would you like to give away, {driver_name}?"
                ),
            )
        if not norm_target_driver:
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question="Which teammate would you like to give that shift to?",
            )
        return parsed.model_copy(update={"target_driver": norm_target_driver, "target_slot_idx": None})

    if parsed.action_type == "two_way_swap":
        if parsed.source_slot_idx is None or not (0 <= parsed.source_slot_idx < len(driver_slots)):
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question="Which of your scheduled shifts would you like to trade?",
            )
        if parsed.target_slot_idx is None or not (0 <= parsed.target_slot_idx < len(teammate_slots)):
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question=(
                    "Which teammate's shift would you like to trade for? "
                    "Please mention the teammate and day."
                ),
            )
        chosen_t_slot = teammate_slots[parsed.target_slot_idx]
        t_driver = norm_target_driver or str(chosen_t_slot.get("driver", ""))
        if t_driver.lower() not in teammate_lookup:
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question="Could you clarify which teammate you want to trade shifts with?",
            )
        return parsed.model_copy(update={"target_driver": teammate_lookup[t_driver.lower()]})

    if parsed.action_type == "claim_open_shift":
        if parsed.target_slot_idx is None or not (0 <= parsed.target_slot_idx < len(open_slots)):
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question="Which open shift would you like to claim?",
            )
        return parsed.model_copy(update={"target_driver": OPEN_SHIFTS_KEY, "source_slot_idx": None})

    return parsed


_SYSTEM_INSTRUCTION = """You are a fleet scheduling assistant for Seattle Hub drivers.
Your job is to parse a driver's natural-language swap or time-off request into a structured action.

Rules:
1. Only use indices and keys that explicitly appear in the provided schedule lists.
2. If the driver asks for a day off (e.g. "I want Saturday off", "I need Friday and Saturday off", "PTO next Monday"):
   - Set action_type = "time_off" and populate time_off_day_keys with matching keys from Available Days.
   - If the day name matches multiple dates (e.g., Week 1 Saturday AND Week 2 Saturday) and the message doesn't specify which one, set action_type = "clarify" and ask which date they mean.
3. If the driver asks to give a shift to a teammate (e.g. "give my shift on Monday to Alex"):
   - Set action_type = "give_shift", source_slot_idx to their matching scheduled shift, and target_driver to the exact teammate name.
   - If multiple shifts match (e.g., two Mondays), set action_type = "clarify" and ask which date.
4. If the driver asks to trade/swap shifts with a teammate (e.g. "swap my Monday with Alex's Wednesday"):
   - Set action_type = "two_way_swap", source_slot_idx, target_driver, and target_slot_idx.
5. If the driver asks to pick up or claim an open shift:
   - Set action_type = "claim_open_shift" and target_slot_idx from Open Shifts.
6. Never invent dates, vans, or driver names. Ask a concise clarifying question whenever unsure.
"""


def parse_driver_swap_request(
    *,
    driver_name: str,
    user_message: str,
    driver_slots: List[Dict[str, Any]],
    available_days: List[Dict[str, Any]],
    teammate_names: List[str],
    teammate_slots: List[Dict[str, Any]],
    open_slots: List[Dict[str, Any]],
    today_iso: Optional[str] = None,
    api_key: Optional[str] = None,
) -> ParsedSwapIntent:
    """Calls Gemini 3.5 Flash-Lite to parse a driver's natural-language swap/time-off request."""
    if not user_message or not user_message.strip():
        return ParsedSwapIntent(
            action_type="clarify",
            clarification_question="Please enter what you'd like to do (e.g. 'I want Saturday off').",
        )

    resolved_key = (api_key or get_gemini_api_key() or "").strip()
    if not resolved_key:
        raise GeminiConfigError(
            "GEMINI_API_KEY is not configured. Set GEMINI_API_KEY in your environment or .streamlit/secrets.toml."
        )

    from google import genai
    from google.genai import types

    prompt = build_swap_assistant_prompt(
        driver_name=driver_name,
        user_message=user_message,
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
        today_iso=today_iso,
    )

    config = types.GenerateContentConfig(
        system_instruction=_SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=ParsedSwapIntent,
        thinking_config=types.ThinkingConfig(thinking_level="minimal"),
    )

    client = genai.Client(api_key=resolved_key)
    try:
        response = client.models.generate_content(
            model=GEMINI_FLASH_LITE_MODEL,
            contents=prompt,
            config=config,
        )
    except Exception as first_exc:
        if resolved_key.startswith("AQ.") and "ACCESS_TOKEN_TYPE_UNSUPPORTED" in str(first_exc):
            vertex_client = genai.Client(vertexai=True, api_key=resolved_key)
            response = vertex_client.models.generate_content(
                model=GEMINI_FLASH_LITE_MODEL,
                contents=prompt,
                config=config,
            )
        else:
            raise

    raw_text = (response.text or "").strip()
    if not raw_text:
        return ParsedSwapIntent(
            action_type="clarify",
            clarification_question="I couldn't parse that request. Could you rephrase with the day and teammate name?",
        )

    parsed = ParsedSwapIntent.model_validate_json(raw_text)
    return resolve_parsed_swap_intent(
        parsed,
        driver_name=driver_name,
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
    )
