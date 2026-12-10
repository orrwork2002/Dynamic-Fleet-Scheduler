"""Feature-flagged Gemini natural-language assistant for driver swap and time-off requests."""

from __future__ import annotations

import logging
import os
import re
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import streamlit as st
from pydantic import BaseModel, Field, ValidationError

from src.models import OPEN_SHIFTS_KEY, normalize_driver_name

logger = logging.getLogger(__name__)

# Default model (configurable via GEMINI_MODEL env var or st.secrets per D-004).
DEFAULT_GEMINI_MODEL: str = "gemini-2.5-flash-lite"
GEMINI_FLASH_LITE_MODEL: str = DEFAULT_GEMINI_MODEL

MAX_USER_MESSAGE_CHARS: int = 500
MAX_NOTE_CHARS: int = 300
MAX_CANDIDATE_TEAMMATE_SLOTS: int = 120
DEFAULT_GEMINI_TIMEOUT_SECONDS: float = 15.0

_PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
_SWAP_CONTROL_TAG_RE = re.compile(
    r"\[(?:VACATED|PTO_DAYS|GIVEAWAY|OPEN_PICKUP|SWAP_META)(?::[^\]]*)?\]",
    re.IGNORECASE,
)
_WEEKDAY_ALIASES: dict[str, tuple[str, ...]] = {
    "sun": ("sun", "sunday"),
    "mon": ("mon", "monday"),
    "tue": ("tue", "tues", "tuesday"),
    "wed": ("wed", "wednesday"),
    "thu": ("thu", "thur", "thurs", "thursday"),
    "fri": ("fri", "friday"),
    "sat": ("sat", "saturday"),
}


class GeminiConfigError(RuntimeError):
    """Raised when the Gemini assistant is disabled or missing an API key."""


class GeminiDisabledError(GeminiConfigError):
    """Raised when `GEMINI_SWAP_ENABLED` is false (default off per D-004)."""


class ParsedSwapIntent(BaseModel):
    """Structured output schema returned by the Gemini swap assistant."""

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
    time_off_day_keys: list[str] = Field(
        default_factory=list,
        description="List of exact day keys (e.g. '2026-10-25|6') from the Available Days list when action_type is 'time_off'.",
    )
    source_slot_idx: int | None = Field(
        default=None,
        description="0-based index into the requesting driver's scheduled slots list when giving away or trading a shift.",
    )
    target_driver: str | None = Field(
        default=None,
        description="Exact teammate name from the Valid Teammates list for 'give_shift' or 'two_way_swap'.",
    )
    target_slot_idx: int | None = Field(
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
    clarification_question: str | None = Field(
        default=None,
        description="Question to ask the driver when action_type is 'clarify'.",
    )


def _read_config_value(key: str) -> Any:
    """Reads a non-secret flag/config value from `st.secrets` first, then `os.getenv`."""
    try:
        if key in st.secrets:
            return st.secrets[key]
    except (KeyError, FileNotFoundError, AttributeError, RuntimeError) as exc:
        logger.debug("Streamlit secrets unavailable while reading %s: %s", key, exc)
    return os.getenv(key)


def is_gemini_swap_enabled() -> bool:
    """Returns True only when `GEMINI_SWAP_ENABLED` is explicitly truthy (default False)."""
    raw = _read_config_value("GEMINI_SWAP_ENABLED")
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true", "yes")


def get_gemini_model() -> str:
    """Returns the configured Gemini model name (`GEMINI_MODEL`, default `gemini-2.5-flash-lite`)."""
    raw = _read_config_value("GEMINI_MODEL")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    return DEFAULT_GEMINI_MODEL


def get_gemini_timeout_seconds() -> float:
    """Returns the configured Gemini SDK request timeout in seconds."""
    raw = _read_config_value("GEMINI_TIMEOUT_SECONDS")
    if raw is not None and str(raw).strip():
        try:
            parsed = float(str(raw).strip())
            if parsed > 0:
                return parsed
        except ValueError:
            logger.warning("Invalid GEMINI_TIMEOUT_SECONDS value %r; using default.", raw)
    return DEFAULT_GEMINI_TIMEOUT_SECONDS


def strip_swap_control_tags(text: str | None, *, max_chars: int = MAX_NOTE_CHARS) -> str:
    """Strips internal swap control tags (`[VACATED:...]`, `[PTO_DAYS:...]`, `[GIVEAWAY]`, etc.)."""
    if not text:
        return ""
    cleaned = _SWAP_CONTROL_TAG_RE.sub("", str(text))
    cleaned = re.sub(r"[\r\n\x00]+", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned[:max_chars]


def _sanitize_user_message(user_message: str) -> str:
    """Sanitizes and caps driver free-text messages before constructing a Gemini prompt."""
    return strip_swap_control_tags(user_message, max_chars=MAX_USER_MESSAGE_CHARS)


def _pacific_today_iso() -> str:
    return datetime.now(_PACIFIC_TZ).date().isoformat()


def _extract_key_from_mapping(mapping: Any) -> str | None:
    """Extracts GEMINI_API_KEY / GOOGLE_API_KEY from a flat or sectioned secrets mapping."""
    if not hasattr(mapping, "__getitem__"):
        return None
    for secret_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "gemini_api_key", "google_api_key"):
        try:
            if secret_name in mapping:
                val = str(mapping[secret_name]).strip()
                if val:
                    return val
        except (KeyError, TypeError, AttributeError, RuntimeError) as exc:
            logger.debug("Skipping secret lookup for %s: %s", secret_name, exc)
    try:
        keys = list(mapping.keys()) if hasattr(mapping, "keys") else []
    except (TypeError, AttributeError, RuntimeError) as exc:
        logger.debug("Could not enumerate secrets mapping keys: %s", exc)
        keys = []
    for section_name in keys:
        try:
            sub = mapping[section_name]
            if hasattr(sub, "keys"):
                nested = _extract_key_from_mapping(sub)
                if nested:
                    return nested
        except (KeyError, TypeError, AttributeError, RuntimeError) as exc:
            logger.debug("Skipping nested secrets section %s: %s", section_name, exc)
    return None


def get_gemini_api_key() -> str | None:
    """Resolves GEMINI_API_KEY (or GOOGLE_API_KEY) from env vars, st.secrets, or .streamlit/secrets.toml."""
    env_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if env_key:
        return env_key
    try:
        found = _extract_key_from_mapping(st.secrets)
        if found:
            return found
    except (KeyError, FileNotFoundError, AttributeError, RuntimeError) as exc:
        logger.debug("Streamlit secrets unavailable while resolving Gemini API key: %s", exc)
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
        except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
            logger.debug("Could not read %s for Gemini API key: %s", candidate_path, exc)
    return None


def _select_candidate_teammate_slots(
    teammate_slots: list[dict[str, Any]],
    user_message: str,
    *,
    max_slots: int = MAX_CANDIDATE_TEAMMATE_SLOTS,
) -> list[tuple[int, dict[str, Any]]]:
    """
    Selects up to `max_slots` teammate slots prioritized by relevance to `user_message`
    while preserving each slot's original 0-based index into `teammate_slots`.
    """
    if len(teammate_slots) <= max_slots:
        return list(enumerate(teammate_slots))

    msg_low = user_message.lower()
    msg_tokens = set(re.findall(r"[a-z0-9]+", msg_low))
    mentioned_weekdays: set[str] = set()
    for abbr, aliases in _WEEKDAY_ALIASES.items():
        if any(alias in msg_tokens for alias in aliases):
            mentioned_weekdays.add(abbr)

    scored: list[tuple[int, int, dict[str, Any]]] = []
    for orig_idx, sl in enumerate(teammate_slots):
        score = 0
        drv_str = str(sl.get("driver", "")).strip().lower()
        if drv_str:
            drv_first = drv_str.split()[0]
            if drv_str in msg_low or drv_first in msg_tokens:
                score += 4
        day_str_low = str(sl.get("day_str", "")).lower()
        iso_date = str(sl.get("iso_date", "")).lower()
        if iso_date and iso_date in msg_low:
            score += 3
        if any(day_str_low.startswith(wk) for wk in mentioned_weekdays):
            score += 2
        veh_str = str(sl.get("vehicle", "")).strip().lower()
        if veh_str and veh_str in msg_tokens:
            score += 1
        scored.append((score, orig_idx, sl))

    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = scored[:max_slots]
    chosen.sort(key=lambda item: item[1])
    return [(orig_idx, sl) for _, orig_idx, sl in chosen]


def build_swap_assistant_prompt(
    *,
    driver_name: str,
    user_message: str,
    driver_slots: list[dict[str, Any]],
    available_days: list[dict[str, Any]],
    teammate_names: list[str],
    teammate_slots: list[dict[str, Any]],
    open_slots: list[dict[str, Any]],
    today_iso: str | None = None,
) -> str:
    """Builds a compact, grounded prompt containing the driver's schedule and valid targets."""
    today_str = today_iso or _pacific_today_iso()
    safe_message = _sanitize_user_message(user_message)

    lines: list[str] = [
        f"Today's date: {today_str}",
        f"Requesting driver: {driver_name}",
        f"Driver's message: {safe_message!r}",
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
    selected_teammates = _select_candidate_teammate_slots(teammate_slots, safe_message)
    if selected_teammates:
        for orig_idx, sl in selected_teammates:
            lines.append(
                f"  [{orig_idx}] {sl.get('driver')} | {sl.get('day_str')} ({sl.get('iso_date')}) | {sl.get('shift')} | Van {sl.get('vehicle')}"
            )
    else:
        lines.append("  (none)")

    return "\n".join(lines)


def resolve_parsed_swap_intent(
    parsed: ParsedSwapIntent,
    *,
    driver_name: str,
    driver_slots: list[dict[str, Any]],
    available_days: list[dict[str, Any]],
    teammate_names: list[str],
    teammate_slots: list[dict[str, Any]],
    open_slots: list[dict[str, Any]],
) -> ParsedSwapIntent:
    """Validates and normalizes Gemini's structured output against actual schedule records."""
    valid_day_keys = {str(d["key"]) for d in available_days}
    teammate_lookup = {name.lower(): name for name in teammate_names}

    # Always strip swap control tags from any model-emitted free-text fields
    sanitized_notes = strip_swap_control_tags(parsed.reason_notes)
    sanitized_summary = strip_swap_control_tags(parsed.summary)
    sanitized_question = (
        strip_swap_control_tags(parsed.clarification_question)
        if parsed.clarification_question is not None
        else None
    )
    sanitized_parsed = parsed.model_copy(
        update={
            "reason_notes": sanitized_notes,
            "summary": sanitized_summary,
            "clarification_question": sanitized_question,
        }
    )

    norm_target_driver: str | None = None
    if sanitized_parsed.target_driver:
        candidate = normalize_driver_name(sanitized_parsed.target_driver)
        if candidate.lower() in teammate_lookup:
            norm_target_driver = teammate_lookup[candidate.lower()]
        elif sanitized_parsed.target_driver.strip().lower() in teammate_lookup:
            norm_target_driver = teammate_lookup[sanitized_parsed.target_driver.strip().lower()]

    if sanitized_parsed.action_type == "time_off":
        valid_keys = [k for k in sanitized_parsed.time_off_day_keys if k in valid_day_keys]
        if not valid_keys:
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question=(
                    "Which specific date(s) in the published schedule would you like off?"
                ),
            )
        return sanitized_parsed.model_copy(
            update={"time_off_day_keys": valid_keys, "target_driver": None}
        )

    if sanitized_parsed.action_type == "give_shift":
        if sanitized_parsed.source_slot_idx is None or not (
            0 <= sanitized_parsed.source_slot_idx < len(driver_slots)
        ):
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
        return sanitized_parsed.model_copy(
            update={"target_driver": norm_target_driver, "target_slot_idx": None}
        )

    if sanitized_parsed.action_type == "two_way_swap":
        if sanitized_parsed.source_slot_idx is None or not (
            0 <= sanitized_parsed.source_slot_idx < len(driver_slots)
        ):
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question="Which of your scheduled shifts would you like to trade?",
            )
        if sanitized_parsed.target_slot_idx is None or not (
            0 <= sanitized_parsed.target_slot_idx < len(teammate_slots)
        ):
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question=(
                    "Which teammate's shift would you like to trade for? "
                    "Please mention the teammate and day."
                ),
            )
        chosen_t_slot = teammate_slots[sanitized_parsed.target_slot_idx]
        raw_slot_driver = str(chosen_t_slot.get("driver", "")).strip()
        norm_slot_driver = normalize_driver_name(raw_slot_driver) if raw_slot_driver else ""
        slot_driver_canonical = teammate_lookup.get(norm_slot_driver.lower()) or teammate_lookup.get(
            raw_slot_driver.lower()
        )
        if not slot_driver_canonical:
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question="Could you clarify which teammate you want to trade shifts with?",
            )
        # Reject cross-driver mismatch between model's claimed target_driver and teammate_slots[idx]
        if sanitized_parsed.target_driver and (
            norm_target_driver is None or norm_target_driver != slot_driver_canonical
        ):
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question=(
                    "The teammate name didn't match that shift slot. "
                    "Could you confirm which teammate and date you want to trade with?"
                ),
            )
        return sanitized_parsed.model_copy(update={"target_driver": slot_driver_canonical})

    if sanitized_parsed.action_type == "claim_open_shift":
        if sanitized_parsed.target_slot_idx is None or not (
            0 <= sanitized_parsed.target_slot_idx < len(open_slots)
        ):
            return ParsedSwapIntent(
                action_type="clarify",
                clarification_question="Which open shift would you like to claim?",
            )
        return sanitized_parsed.model_copy(
            update={"target_driver": OPEN_SHIFTS_KEY, "source_slot_idx": None}
        )

    return sanitized_parsed


_SYSTEM_INSTRUCTION = """You are a fleet scheduling assistant for Fleet Hub drivers.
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


def _build_thinking_config(model_name: str, types_mod: Any) -> Any:
    """Returns model-appropriate ThinkingConfig (`thinking_budget=0` for 2.5, `MINIMAL` for 3)."""
    norm_model = model_name.strip().lower().removeprefix("models/")
    if norm_model.startswith("gemini-2.5"):
        return types_mod.ThinkingConfig(thinking_budget=0)
    if norm_model.startswith("gemini-3"):
        return types_mod.ThinkingConfig(thinking_level=types_mod.ThinkingLevel.MINIMAL)
    return None


def _is_timeout_exception(exc: BaseException) -> bool:
    """Detects stdlib, httpx, and gRPC/Vertex timeout exceptions."""
    if isinstance(exc, TimeoutError):
        return True
    exc_name = type(exc).__name__.lower()
    exc_msg = str(exc).lower()
    return (
        "timeout" in exc_name
        or "timed out" in exc_msg
        or "deadline exceeded" in exc_msg
        or "deadline_exceeded" in exc_msg
    )


def _clarify_timeout() -> ParsedSwapIntent:
    return ParsedSwapIntent(
        action_type="clarify",
        clarification_question=(
            "The AI assistant timed out. Please try again or submit your request using the manual form."
        ),
    )


def _clarify_api_unavailable() -> ParsedSwapIntent:
    return ParsedSwapIntent(
        action_type="clarify",
        clarification_question=(
            "The AI assistant is temporarily unavailable. "
            "Please try again or submit your request using the manual form."
        ),
    )


def parse_driver_swap_request(
    *,
    driver_name: str,
    user_message: str,
    driver_slots: list[dict[str, Any]],
    available_days: list[dict[str, Any]],
    teammate_names: list[str],
    teammate_slots: list[dict[str, Any]],
    open_slots: list[dict[str, Any]],
    today_iso: str | None = None,
    api_key: str | None = None,
    timeout_seconds: float | None = None,
) -> ParsedSwapIntent:
    """Calls the configured Gemini model to parse a driver's natural-language swap/time-off request."""
    if not is_gemini_swap_enabled():
        raise GeminiDisabledError(
            "AI Swap Assistant is currently disabled. Set GEMINI_SWAP_ENABLED=true to enable it."
        )

    safe_message = _sanitize_user_message(user_message)
    if not safe_message:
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
    from google.genai import errors as genai_errors
    from google.genai import types

    model_name = get_gemini_model()
    effective_timeout_s = (
        float(timeout_seconds)
        if timeout_seconds is not None and timeout_seconds > 0
        else get_gemini_timeout_seconds()
    )
    http_options = types.HttpOptions(timeout=max(1000, int(effective_timeout_s * 1000)))

    prompt = build_swap_assistant_prompt(
        driver_name=driver_name,
        user_message=safe_message,
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
        today_iso=today_iso,
    )

    thinking_cfg = _build_thinking_config(model_name, types)
    config = types.GenerateContentConfig(
        system_instruction=_SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=ParsedSwapIntent,
        thinking_config=thinking_cfg,
    )

    client = genai.Client(api_key=resolved_key, http_options=http_options)
    try:
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=config,
        )
    except Exception as first_exc:
        if _is_timeout_exception(first_exc):
            logger.warning(
                "Gemini swap assistant timed out after %.1fs (%s): %s",
                effective_timeout_s,
                type(first_exc).__name__,
                first_exc,
            )
            return _clarify_timeout()
        if resolved_key.startswith("AQ.") and "ACCESS_TOKEN_TYPE_UNSUPPORTED" in str(first_exc):
            vertex_client = genai.Client(
                vertexai=True, api_key=resolved_key, http_options=http_options
            )
            try:
                response = vertex_client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=config,
                )
            except Exception as v_exc:
                if _is_timeout_exception(v_exc):
                    logger.warning(
                        "Vertex Gemini request timed out (%s): %s", type(v_exc).__name__, v_exc
                    )
                    return _clarify_timeout()
                if isinstance(v_exc, genai_errors.APIError):
                    logger.warning("Vertex Gemini API error: %s", v_exc)
                    return _clarify_api_unavailable()
                raise
        elif isinstance(first_exc, genai_errors.APIError):
            logger.warning("Gemini API error: %s", first_exc)
            return _clarify_api_unavailable()
        else:
            raise

    raw_text = (response.text or "").strip()
    if not raw_text:
        return ParsedSwapIntent(
            action_type="clarify",
            clarification_question="I couldn't parse that request. Could you rephrase with the day and teammate name?",
        )

    try:
        parsed = ParsedSwapIntent.model_validate_json(raw_text)
    except ValidationError as exc:
        logger.warning("Gemini returned invalid ParsedSwapIntent JSON: %s", exc)
        return ParsedSwapIntent(
            action_type="clarify",
            clarification_question=(
                "I couldn't understand the AI response for that request. "
                "Please rephrase with the exact day and teammate name."
            ),
        )

    return resolve_parsed_swap_intent(
        parsed,
        driver_name=driver_name,
        driver_slots=driver_slots,
        available_days=available_days,
        teammate_names=teammate_names,
        teammate_slots=teammate_slots,
        open_slots=open_slots,
    )
