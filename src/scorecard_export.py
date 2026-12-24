"""Pure allowlist projection for Employee 1-on-1 Printable Scorecards (`D-014i`).

Strict layer contract (`docs/ROADMAP.md` §"Module contracts"):
- Pure Python only: ZERO `streamlit`, ZERO `sqlalchemy`/DB imports, ZERO side effects.
- Builds ONLY permitted fields of `EmployeePrintScorecardDTO` from a Manager-loaded
  `DriverScorecardProjection` and anonymized hub averages.
- Scrubs employee-facing free text against other employees' known names/aliases/IDs
  and sensitive/secret patterns before crossing the employee-facing boundary.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from datetime import UTC, date, datetime

from src.performance_engine import (
    SPEEDING_BRIDGE_LABEL,
    SPEEDING_EXACT_LABEL,
    SPEEDING_UNAVAILABLE_LABEL,
    is_duty_record_incomplete,
    match_exceptions_to_shift,
)
from src.performance_models import (
    DriverScorecardProjection,
    EmployeePrintAttendanceDTO,
    EmployeePrintHubAveragesDTO,
    EmployeePrintObjectiveDTO,
    EmployeePrintProductivityDTO,
    EmployeePrintSafetyDTO,
    EmployeePrintScorecardDTO,
    EmployeePrintShiftFactDTO,
    EmployeePrintSignOffDTO,
    HubOverviewProjection,
    PerformanceExceptionCategory,
    PerformanceExceptionDTO,
    SamsaraShiftRecordDTO,
    SpeedingProvenance,
)

REDACTED_OTHER_EMPLOYEE_TEXT: str = "[Redacted — references another employee]"
REDACTED_UNSAFE_CONTENT_TEXT: str = "[Redacted — sensitive content withheld]"
DEFAULT_REVIEWER_LABEL: str = "Dispatch Manager"

_MIN_IDENTIFIER_LEN: int = 2
_EPOCH_UTC: datetime = datetime(1970, 1, 1, tzinfo=UTC)

# Employee-safe category labels ONLY — never leak raw `custom_reason` or `notes`.
_SAFE_EXCEPTION_CATEGORY_LABELS: dict[PerformanceExceptionCategory, str] = {
    PerformanceExceptionCategory.TARDINESS: "Tardiness",
    PerformanceExceptionCategory.ABSENCE: "Absence",
    PerformanceExceptionCategory.LATE_CANCELLATION: "Late Cancellation",
    PerformanceExceptionCategory.EARLY_DEPARTURE: "Early Departure",
    PerformanceExceptionCategory.INCOMPLETE_SHIFT: "Incomplete Shift",
    PerformanceExceptionCategory.VEHICLE_FAILURE: "Vehicle Issue",
    PerformanceExceptionCategory.WEATHER_INTERRUPTION: "Weather Interruption",
    PerformanceExceptionCategory.MANDATORY_MEETING: "Mandatory Meeting",
    PerformanceExceptionCategory.TRAINING: "Training",
    PerformanceExceptionCategory.MANAGEMENT_DIRECTED: "Management-Directed Adjustment",
    PerformanceExceptionCategory.SAFETY_FATIGUE_RETURN: "Safety / Fatigue Return",
    PerformanceExceptionCategory.OTHER: "Schedule Adjustment",
}

_UNSAFE_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Email addresses (could expose another driver's or manager's email)
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    # Database / service connection URLs with schemes
    re.compile(
        r"\b(?:postgres(?:ql)?|mysql|sqlite(?:\+\w+)?|mongodb(?:\+srv)?|redis|amqp)://\S+",
        re.IGNORECASE,
    ),
    # Secret environment variable identifiers
    re.compile(
        r"\b(?:DATABASE_URL|LOCAL_DEV_DATABASE_URL|MANAGER_PIN|GEMINI_API_KEY|"
        r"SMTP_PASSWORD|APP_ACCESS_PASSCODE)\b",
        re.IGNORECASE,
    ),
    # API keys, bearer tokens, and PEM private key markers
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{10,}\b", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


def format_employee_speeding_provenance(provenance: SpeedingProvenance) -> str:
    """Maps `SpeedingProvenance` to an employee-safe label (zero internal batch IDs)."""
    if not isinstance(provenance, SpeedingProvenance):
        raise TypeError(
            f"provenance must be SpeedingProvenance, got {type(provenance).__name__}"
        )
    if provenance is SpeedingProvenance.EXACT_SHIFT:
        return SPEEDING_EXACT_LABEL
    if provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE:
        return SPEEDING_BRIDGE_LABEL
    return SPEEDING_UNAVAILABLE_LABEL


def _split_name_parts(identifier: str) -> tuple[str, ...]:
    """Extracts distinctive alphanumeric name parts (len >= 3) from a multi-word name.

    Namespaced keys containing `:` (e.g. `scheduler:jordan`, `archived:1`) are matched
    as exact full tokens only so generic prefixes like `scheduler` or `archived` never
    cause false-positive redactions.
    """
    cleaned = identifier.strip()
    if ":" in cleaned:
        return ()
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", cleaned) if p]
    if len(parts) < 2:
        return ()
    return tuple(p for p in parts if len(p) >= 3)


def _token_to_regex(token: str) -> str:
    """Escapes `token`, matching arbitrary whitespace runs inside multi-word names."""
    segments = [re.escape(seg) for seg in token.split()]
    return r"\s+".join(segments)


def _compile_other_employee_pattern(
    other_employee_identifiers: Collection[str],
    selected_employee_identifiers: Collection[str],
) -> re.Pattern[str] | None:
    excluded: set[str] = set()
    for tok in selected_employee_identifiers:
        if isinstance(tok, str) and tok.strip():
            clean_sel = tok.strip()
            excluded.add(clean_sel.lower())
            for part in _split_name_parts(clean_sel):
                excluded.add(part.lower())

    cleaned_tokens: set[str] = set()
    for raw in other_employee_identifiers:
        if not isinstance(raw, str):
            continue
        tok = raw.strip()
        if len(tok) < _MIN_IDENTIFIER_LEN:
            continue
        if tok.lower() not in excluded:
            cleaned_tokens.add(tok)
        for part in _split_name_parts(tok):
            if part.lower() not in excluded:
                cleaned_tokens.add(part)

    if not cleaned_tokens:
        return None

    ordered = sorted(cleaned_tokens, key=lambda item: (-len(item), item.lower()))
    alternation = "|".join(_token_to_regex(tok) for tok in ordered)
    return re.compile(
        rf"(?<![A-Za-z0-9])(?:{alternation})(?![A-Za-z0-9])", re.IGNORECASE
    )


def scrub_employee_free_text(
    text: str,
    *,
    other_employee_identifiers: Collection[str] = (),
    selected_employee_identifiers: Collection[str] = (),
) -> str:
    """Withholds employee-facing free text if it references another employee or secret."""
    if not isinstance(text, str):
        raise TypeError(f"text must be str, got {type(text).__name__}")
    cleaned = text.strip()
    if not cleaned:
        return ""

    other_pattern = _compile_other_employee_pattern(
        other_employee_identifiers, selected_employee_identifiers
    )
    if other_pattern is not None and other_pattern.search(cleaned) is not None:
        return REDACTED_OTHER_EMPLOYEE_TEXT

    for pattern in _UNSAFE_SECRET_PATTERNS:
        if pattern.search(cleaned) is not None:
            return REDACTED_UNSAFE_CONTENT_TEXT

    return cleaned


def _build_shift_status_label(
    shift: SamsaraShiftRecordDTO,
    exceptions: tuple[PerformanceExceptionDTO, ...],
    *,
    other_employee_identifiers: Collection[str],
    selected_employee_identifiers: Collection[str],
) -> str:
    parts: list[str] = []
    if is_duty_record_incomplete(shift):
        parts.append("Duty log incomplete")

    for exc in match_exceptions_to_shift(shift, exceptions):
        base_label = _SAFE_EXCEPTION_CATEGORY_LABELS.get(
            exc.category, "Schedule Adjustment"
        )
        suffix = "Excused" if exc.is_excused else "Unexcused"
        label = f"{base_label} ({suffix})"
        if label not in parts:
            parts.append(label)

    if not parts:
        return ""
    return scrub_employee_free_text(
        "; ".join(parts),
        other_employee_identifiers=other_employee_identifiers,
        selected_employee_identifiers=selected_employee_identifiers,
    )


def _shift_chronological_sort_key(
    shift: SamsaraShiftRecordDTO,
) -> tuple[date, datetime, datetime, int]:
    return (
        shift.shift_date,
        shift.on_duty_start_utc or _EPOCH_UTC,
        shift.first_drive_departure_utc or _EPOCH_UTC,
        shift.driving_seconds,
    )


def build_employee_print_dto(
    scorecard: DriverScorecardProjection,
    *,
    hub_overview: HubOverviewProjection | None = None,
    hub_averages: EmployeePrintHubAveragesDTO | None = None,
    other_employee_identifiers: Iterable[str] = (),
    review_date: date | None = None,
    reviewer_label: str = DEFAULT_REVIEWER_LABEL,
    include_employee_signature_line: bool = True,
    include_manager_signature_line: bool = True,
) -> EmployeePrintScorecardDTO:
    """Projects a Manager scorecard into the restricted `EmployeePrintScorecardDTO`.

    Allowlist-only: structurally excludes `manager_notes`, raw exception reasons/notes,
    other employees' identities, internal ranks, reliability tiers, weekly bounds,
    hard floors, and internal database/batch IDs.
    """
    if not isinstance(scorecard, DriverScorecardProjection):
        raise TypeError(
            "scorecard must be DriverScorecardProjection, "
            f"got {type(scorecard).__name__}"
        )
    if hub_overview is not None and not isinstance(hub_overview, HubOverviewProjection):
        raise TypeError(
            "hub_overview must be HubOverviewProjection or None, "
            f"got {type(hub_overview).__name__}"
        )
    if hub_averages is not None and not isinstance(
        hub_averages, EmployeePrintHubAveragesDTO
    ):
        raise TypeError(
            "hub_averages must be EmployeePrintHubAveragesDTO or None, "
            f"got {type(hub_averages).__name__}"
        )

    selected_ids: tuple[str, ...] = tuple(
        tok
        for tok in (
            scorecard.driver_identity.display_label,
            scorecard.driver_identity.scheduler_driver_name,
            scorecard.driver_identity.external_samsara_id,
        )
        if tok
    )
    other_ids = tuple(other_employee_identifiers)

    att = scorecard.attendance
    print_attendance = EmployeePrintAttendanceDTO(
        scheduled_shifts=att.total_scheduled_shifts,
        unexcused_absences=att.unexcused_absences,
        excused_absences=att.excused_absences,
        unexcused_tardies=att.unexcused_tardies,
        excused_tardies=att.excused_tardies,
        on_time_pct=att.on_time_pct,
        total_minutes_late=att.total_minutes_late,
        avg_minutes_late=att.avg_minutes_late,
    )

    prod = scorecard.productivity
    print_productivity = EmployeePrintProductivityDTO(
        total_shifts=prod.total_shifts,
        raw_avg_driving_seconds=prod.raw_avg_driving_seconds,
        adjusted_avg_driving_seconds=prod.adjusted_avg_driving_seconds,
        avg_on_duty_seconds=prod.avg_on_duty_seconds,
        duty_eligible_n=prod.duty_eligible_n,
        avg_break_seconds=prod.avg_break_seconds,
        shifts_gte_target=prod.shifts_gte_target,
        driving_target_minutes=prod.driving_target_minutes,
        shifts_lt_6h=prod.shifts_lt_6h,
        avg_departure_delay_minutes=prod.departure_delay.avg_delay_minutes,
        departure_delay_n=prod.departure_delay.qualifying_n,
    )

    safety = scorecard.safety
    print_safety = EmployeePrintSafetyDTO(
        total_speeding_seconds=safety.total_speeding_seconds,
        pooled_speeding_pct=safety.pooled_speeding_pct,
        provenance_label=format_employee_speeding_provenance(safety.provenance),
    )

    in_window_shifts = sorted(
        (s for s in scorecard.shifts if scorecard.window.contains(s.shift_date)),
        key=_shift_chronological_sort_key,
    )
    print_shift_facts = tuple(
        EmployeePrintShiftFactDTO(
            shift_date=shift.shift_date,
            driving_seconds=shift.driving_seconds,
            on_duty_seconds=shift.on_duty_seconds,
            break_seconds=shift.break_seconds,
            speeding_seconds=shift.speeding_seconds,
            duty_record_incomplete=is_duty_record_incomplete(shift),
            status_label=_build_shift_status_label(
                shift,
                scorecard.exceptions,
                other_employee_identifiers=other_ids,
                selected_employee_identifiers=selected_ids,
            ),
        )
        for shift in in_window_shifts
    )

    ordered_coaching = sorted(
        scorecard.coaching_records,
        key=lambda rec: (
            rec.coaching_date,
            rec.follow_up_date or date.max,
            rec.status.value,
        ),
    )
    print_objectives = tuple(
        EmployeePrintObjectiveDTO(
            coaching_date=rec.coaching_date,
            agreed_objectives=scrub_employee_free_text(
                rec.agreed_objectives,
                other_employee_identifiers=other_ids,
                selected_employee_identifiers=selected_ids,
            ),
            status=rec.status,
            follow_up_date=rec.follow_up_date,
        )
        for rec in ordered_coaching
    )

    if hub_averages is not None:
        print_hub_averages = hub_averages
    elif hub_overview is not None:
        print_hub_averages = EmployeePrintHubAveragesDTO(
            hub_avg_driving_seconds=hub_overview.hub_avg_driving_seconds,
            hub_avg_on_duty_seconds=hub_overview.hub_avg_on_duty_seconds,
            hub_avg_break_seconds=hub_overview.hub_avg_break_seconds,
            hub_pooled_speeding_pct=hub_overview.hub_pooled_speeding_pct,
        )
    else:
        print_hub_averages = EmployeePrintHubAveragesDTO()

    scrubbed_reviewer = scrub_employee_free_text(
        reviewer_label,
        other_employee_identifiers=other_ids,
        selected_employee_identifiers=selected_ids,
    )
    if not scrubbed_reviewer or scrubbed_reviewer in (
        REDACTED_OTHER_EMPLOYEE_TEXT,
        REDACTED_UNSAFE_CONTENT_TEXT,
    ):
        scrubbed_reviewer = DEFAULT_REVIEWER_LABEL

    print_sign_off = EmployeePrintSignOffDTO(
        review_date=(
            review_date if review_date is not None else scorecard.window.end_date
        ),
        reviewer_label=scrubbed_reviewer,
        include_employee_signature_line=include_employee_signature_line,
        include_manager_signature_line=include_manager_signature_line,
    )

    return EmployeePrintScorecardDTO(
        employee_name=scorecard.driver_identity.display_label,
        window=scorecard.window,
        attendance=print_attendance,
        productivity=print_productivity,
        safety=print_safety,
        shift_facts=print_shift_facts,
        agreed_objectives=print_objectives,
        hub_averages=print_hub_averages,
        sign_off=print_sign_off,
    )


__all__ = [
    "DEFAULT_REVIEWER_LABEL",
    "REDACTED_OTHER_EMPLOYEE_TEXT",
    "REDACTED_UNSAFE_CONTENT_TEXT",
    "build_employee_print_dto",
    "format_employee_speeding_provenance",
    "scrub_employee_free_text",
]
