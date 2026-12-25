"""Pure allowlist projection for Employee 1-on-1 Printable Scorecards (`D-014i`).

Strict layer contract (`docs/ROADMAP.md` §"Module contracts"):
- Pure Python only: ZERO `streamlit`, ZERO `sqlalchemy`/DB imports, ZERO side effects.
- Builds ONLY permitted fields of `EmployeePrintScorecardDTO` from a Manager-loaded
  `DriverScorecardProjection` and anonymized hub averages.
- Scrubs employee-facing free text against other employees' known names/aliases/IDs
  and sensitive/secret patterns before crossing the employee-facing boundary.
"""

from __future__ import annotations

import html
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime

from src.performance_engine import (
    SPEEDING_BRIDGE_LABEL,
    SPEEDING_EXACT_LABEL,
    SPEEDING_UNAVAILABLE_LABEL,
    format_seconds_hm,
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
    # Database / service / remote / active-scheme URLs (including SQLAlchemy +driver schemes)
    re.compile(
        r"\b(?:(?:postgres(?:ql)?|mysql|sqlite|mongodb|redis|amqp)(?:\+[A-Za-z0-9_+-]+)?|"
        r"https?|ftp|wss?|file)://\S*",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:javascript|vbscript)\s*:", re.IGNORECASE),
    re.compile(
        r"\bdata\s*:(?:[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+|;base64|,)",
        re.IGNORECASE,
    ),
    re.compile(r"(?:^|[\s\"'(])//[^\s\"')]+"),
    # CSS remote import / url() fetch attempts
    re.compile(r"@import\b", re.IGNORECASE),
    re.compile(r"\burl\s*\(", re.IGNORECASE),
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


@dataclass(frozen=True)
class EmployeePrintDocument:
    """Self-contained printable HTML document shared by preview and download paths."""

    dto: EmployeePrintScorecardDTO
    html_bytes: bytes
    filename: str

    def __post_init__(self) -> None:
        if not isinstance(self.dto, EmployeePrintScorecardDTO):
            raise TypeError(
                f"dto must be EmployeePrintScorecardDTO, got {type(self.dto).__name__}"
            )
        if not isinstance(self.html_bytes, bytes) or not self.html_bytes:
            raise ValueError("html_bytes must be non-empty bytes")
        if not isinstance(self.filename, str) or not self.filename.strip():
            raise ValueError("filename must be a non-empty string")

    @property
    def html_text(self) -> str:
        """UTF-8 decoded HTML string corresponding identically to `html_bytes`."""
        return self.html_bytes.decode("utf-8")


_PRINT_CSS: str = """
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 24px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
  color: #1f2937;
  background: #ffffff;
  font-size: 14px;
  line-height: 1.45;
}
.page {
  max-width: 900px;
  margin: 0 auto;
}
header {
  border-bottom: 2px solid #1f2937;
  padding-bottom: 12px;
  margin-bottom: 20px;
}
header h1 {
  margin: 0 0 4px 0;
  font-size: 22px;
  color: #111827;
}
.meta {
  color: #4b5563;
  font-size: 13px;
}
section {
  margin-bottom: 20px;
  page-break-inside: avoid;
}
h2 {
  margin: 0 0 10px 0;
  font-size: 15px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: #111827;
  border-bottom: 1px solid #d1d5db;
  padding-bottom: 4px;
}
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
  gap: 10px;
}
.kpi-card {
  border: 1px solid #e5e7eb;
  border-radius: 6px;
  padding: 10px 12px;
  background: #f9fafb;
}
.kpi-label {
  font-size: 11px;
  text-transform: uppercase;
  color: #6b7280;
  margin-bottom: 4px;
}
.kpi-value {
  font-size: 18px;
  font-weight: 600;
  color: #111827;
}
.kpi-sub {
  font-size: 12px;
  color: #4b5563;
  margin-top: 2px;
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
th, td {
  border: 1px solid #d1d5db;
  padding: 6px 8px;
  text-align: left;
  vertical-align: top;
}
th {
  background: #f3f4f6;
  font-weight: 600;
  color: #111827;
}
.num { text-align: right; white-space: nowrap; }
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid #d1d5db;
  background: #f3f4f6;
  font-size: 12px;
  color: #1f2937;
}
.empty-note {
  color: #6b7280;
  font-style: italic;
  margin: 4px 0;
}
.signoff-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 24px;
  margin-top: 16px;
}
.sig-line {
  border-bottom: 1px solid #374151;
  height: 32px;
  margin-bottom: 4px;
}
.sig-caption {
  font-size: 12px;
  color: #4b5563;
}
@media print {
  body { padding: 0; font-size: 12px; }
  .page { max-width: none; }
  .kpi-card, th, .badge {
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }
  section { break-inside: avoid; }
  tr { break-inside: avoid; }
}
""".strip()


def _esc(value: str) -> str:
    """Escapes text/attributes strictly for HTML5 output (`quote=True`)."""
    return html.escape(value, quote=True)


def _safe_text(value: str, *, fallback: str = "") -> str:
    """Defense-in-depth scrub + HTML-escape for manually constructed DTOs."""
    scrubbed = scrub_employee_free_text(value)
    if not scrubbed:
        return _esc(fallback)
    return _esc(scrubbed)


def _fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "N/A"
    return format_seconds_hm(seconds)


def _fmt_pct(value: float | None, *, decimals: int = 1) -> str:
    if value is None:
        return "N/A"
    return f"{value:.{decimals}f}%"


def _fmt_minutes(value: float | None) -> str:
    if value is None:
        return "N/A"
    rounded = round(value, 1)
    if rounded == int(rounded):
        return f"{int(rounded)} min"
    return f"{rounded:.1f} min"


def _fmt_signed_minutes(value: float | None) -> str:
    if value is None:
        return "N/A"
    rounded = round(value, 1)
    sign = "+" if rounded > 0 else ""
    if rounded == int(rounded):
        return f"{sign}{int(rounded)} min"
    return f"{sign}{rounded:.1f} min"


def build_employee_print_filename(dto: EmployeePrintScorecardDTO) -> str:
    """Builds a sanitized ASCII `.html` download filename with zero path/control chars."""
    if not isinstance(dto, EmployeePrintScorecardDTO):
        raise TypeError(
            f"dto must be EmployeePrintScorecardDTO, got {type(dto).__name__}"
        )
    ascii_only = dto.employee_name.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_only).strip("_")
    if not slug:
        slug = "employee"
    slug = slug[:48].strip("_") or "employee"
    start_iso = dto.window.start_date.isoformat()
    end_iso = dto.window.end_date.isoformat()
    return f"scorecard_{slug}_{start_iso}_to_{end_iso}.html"


def render_employee_print_html(dto: EmployeePrintScorecardDTO) -> str:
    """Renders an escaped, self-contained HTML5 1-on-1 scorecard with `@media print`."""
    if not isinstance(dto, EmployeePrintScorecardDTO):
        raise TypeError(
            f"dto must be EmployeePrintScorecardDTO, got {type(dto).__name__}"
        )

    emp_name_html = _safe_text(dto.employee_name, fallback="Employee")
    window_label = (
        f"{dto.window.start_date.isoformat()} to {dto.window.end_date.isoformat()}"
    )

    att = dto.attendance
    prod = dto.productivity
    safety = dto.safety
    hub = dto.hub_averages
    sign = dto.sign_off

    reviewer_scrubbed = scrub_employee_free_text(sign.reviewer_label)
    if not reviewer_scrubbed or reviewer_scrubbed in (
        REDACTED_OTHER_EMPLOYEE_TEXT,
        REDACTED_UNSAFE_CONTENT_TEXT,
    ):
        reviewer_scrubbed = DEFAULT_REVIEWER_LABEL
    reviewer_html = _esc(reviewer_scrubbed)

    # Shift facts table rows
    if dto.shift_facts:
        shift_rows_html = "\n".join(
            (
                "<tr>"
                f"<td>{_esc(sf.shift_date.isoformat())}</td>"
                f'<td class="num">{_esc(_fmt_duration(sf.driving_seconds))}</td>'
                f'<td class="num">{_esc("Incomplete" if sf.duty_record_incomplete or sf.on_duty_seconds is None else _fmt_duration(sf.on_duty_seconds))}</td>'
                f'<td class="num">{_esc(_fmt_duration(sf.break_seconds))}</td>'
                f'<td class="num">{_esc(_fmt_duration(sf.speeding_seconds))}</td>'
                f"<td>{_safe_text(sf.status_label, fallback='Standard')}</td>"
                "</tr>"
            )
            for sf in dto.shift_facts
        )
        shift_section_body = (
            "<table>"
            "<thead><tr>"
            "<th>Date (PT)</th>"
            '<th class="num">Driving</th>'
            '<th class="num">On Duty</th>'
            '<th class="num">Break</th>'
            '<th class="num">Speeding</th>'
            "<th>Status / Notes</th>"
            "</tr></thead>"
            f"<tbody>{shift_rows_html}</tbody>"
            "</table>"
        )
    else:
        shift_section_body = (
            '<p class="empty-note">No recorded shifts in this reporting window.</p>'
        )

    # Agreed coaching objectives table rows
    if dto.agreed_objectives:
        obj_rows_html = "\n".join(
            (
                "<tr>"
                f"<td>{_esc(obj.coaching_date.isoformat())}</td>"
                f"<td>{_safe_text(obj.agreed_objectives)}</td>"
                f"<td>{_esc(obj.follow_up_date.isoformat() if obj.follow_up_date is not None else 'None')}</td>"
                f'<td><span class="badge">{_esc(obj.status.value)}</span></td>'
                "</tr>"
            )
            for obj in dto.agreed_objectives
        )
        objectives_section_body = (
            "<table>"
            "<thead><tr>"
            "<th>Coaching Date</th>"
            "<th>Agreed Objectives</th>"
            "<th>Follow-Up Date</th>"
            "<th>Status</th>"
            "</tr></thead>"
            f"<tbody>{obj_rows_html}</tbody>"
            "</table>"
        )
    else:
        objectives_section_body = (
            '<p class="empty-note">No agreed coaching objectives recorded.</p>'
        )

    # Sign-off signature lines
    sig_blocks: list[str] = []
    if sign.include_employee_signature_line:
        sig_blocks.append(
            "<div>"
            '<div class="sig-line"></div>'
            '<div class="sig-caption">Employee Signature &amp; Date</div>'
            "</div>"
        )
    if sign.include_manager_signature_line:
        sig_blocks.append(
            "<div>"
            '<div class="sig-line"></div>'
            f'<div class="sig-caption">Manager Signature ({reviewer_html}) &amp; Date</div>'
            "</div>"
        )
    sig_grid_html = (
        f'<div class="signoff-grid">{"".join(sig_blocks)}</div>' if sig_blocks else ""
    )

    provenance_html = _safe_text(safety.provenance_label, fallback="Unavailable")
    target_hm = format_seconds_hm(prod.driving_target_minutes * 60)

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>1-on-1 Performance Scorecard — {emp_name_html}</title>\n"
        f"<style>\n{_PRINT_CSS}\n</style>\n"
        "</head>\n"
        "<body>\n"
        '<div class="page">\n'
        "<header>\n"
        f"<h1>1-on-1 Performance Scorecard: {emp_name_html}</h1>\n"
        f'<div class="meta">Reporting Window (PT): {_esc(window_label)}</div>\n'
        "</header>\n"
        "<section>\n"
        "<h2>Attendance &amp; Punctuality</h2>\n"
        '<div class="kpi-grid">\n'
        f'<div class="kpi-card"><div class="kpi-label">Scheduled Shifts</div>'
        f'<div class="kpi-value">{att.scheduled_shifts}</div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">On-Time Rate</div>'
        f'<div class="kpi-value">{_esc(_fmt_pct(att.on_time_pct, decimals=1))}</div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">Absences</div>'
        f'<div class="kpi-value">{att.unexcused_absences} unexcused</div>'
        f'<div class="kpi-sub">{att.excused_absences} excused</div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">Tardies</div>'
        f'<div class="kpi-value">{att.unexcused_tardies} unexcused</div>'
        f'<div class="kpi-sub">{att.excused_tardies} excused &middot; '
        f"Total {_esc(_fmt_minutes(float(att.total_minutes_late)))} &middot; "
        f"Avg {_esc(_fmt_minutes(att.avg_minutes_late))}</div></div>\n"
        "</div>\n"
        "</section>\n"
        "<section>\n"
        "<h2>Productivity (Raw &amp; Adjusted)</h2>\n"
        '<div class="kpi-grid">\n'
        f'<div class="kpi-card"><div class="kpi-label">Total Shifts</div>'
        f'<div class="kpi-value">{prod.total_shifts}</div>'
        f'<div class="kpi-sub">{prod.shifts_gte_target} &ge; target ({_esc(target_hm)}) &middot; '
        f"{prod.shifts_lt_6h} &lt; 06:00</div></div>\n"
        f'<div class="kpi-card"><div class="kpi-label">Raw Avg Driving</div>'
        f'<div class="kpi-value">{_esc(_fmt_duration(prod.raw_avg_driving_seconds))}</div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">Adjusted Avg Driving</div>'
        f'<div class="kpi-value">{_esc(_fmt_duration(prod.adjusted_avg_driving_seconds))}</div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">Avg On Duty</div>'
        f'<div class="kpi-value">{_esc(_fmt_duration(prod.avg_on_duty_seconds))}</div>'
        f'<div class="kpi-sub">n = {prod.duty_eligible_n} complete</div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">Avg Break</div>'
        f'<div class="kpi-value">{_esc(_fmt_duration(prod.avg_break_seconds))}</div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">Avg Departure Delay</div>'
        f'<div class="kpi-value">{_esc(_fmt_signed_minutes(prod.avg_departure_delay_minutes))}</div>'
        f'<div class="kpi-sub">n = {prod.departure_delay_n} qualifying</div></div>\n'
        "</div>\n"
        "</section>\n"
        "<section>\n"
        "<h2>Safety &amp; Speeding</h2>\n"
        '<div class="kpi-grid">\n'
        f'<div class="kpi-card"><div class="kpi-label">Pooled Speeding %</div>'
        f'<div class="kpi-value">{_esc(_fmt_pct(safety.pooled_speeding_pct, decimals=2))}</div>'
        f'<div class="kpi-sub"><span class="badge">{provenance_html}</span></div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">Total Speeding Time</div>'
        f'<div class="kpi-value">{_esc(_fmt_duration(safety.total_speeding_seconds))}</div></div>\n'
        "</div>\n"
        "</section>\n"
        "<section>\n"
        "<h2>Chronological Shift Facts</h2>\n"
        f"{shift_section_body}\n"
        "</section>\n"
        "<section>\n"
        "<h2>Agreed Coaching Objectives</h2>\n"
        f"{objectives_section_body}\n"
        "</section>\n"
        "<section>\n"
        "<h2>Anonymized Hub Averages</h2>\n"
        '<div class="kpi-grid">\n'
        f'<div class="kpi-card"><div class="kpi-label">Hub Avg Driving</div>'
        f'<div class="kpi-value">{_esc(_fmt_duration(hub.hub_avg_driving_seconds))}</div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">Hub Avg On Duty</div>'
        f'<div class="kpi-value">{_esc(_fmt_duration(hub.hub_avg_on_duty_seconds))}</div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">Hub Avg Break</div>'
        f'<div class="kpi-value">{_esc(_fmt_duration(hub.hub_avg_break_seconds))}</div></div>\n'
        f'<div class="kpi-card"><div class="kpi-label">Hub Pooled Speeding %</div>'
        f'<div class="kpi-value">{_esc(_fmt_pct(hub.hub_pooled_speeding_pct, decimals=2))}</div></div>\n'
        "</div>\n"
        "</section>\n"
        "<section>\n"
        "<h2>1-on-1 Sign-Off</h2>\n"
        f'<div class="meta">Review Date: {_esc(sign.review_date.isoformat())} &middot; '
        f"Reviewer: {reviewer_html}</div>\n"
        f"{sig_grid_html}\n"
        "</section>\n"
        "</div>\n"
        "</body>\n"
        "</html>\n"
    )


def render_employee_print_html_bytes(dto: EmployeePrintScorecardDTO) -> bytes:
    """Encodes `render_employee_print_html(dto)` as UTF-8 bytes."""
    return render_employee_print_html(dto).encode("utf-8")


__all__ = [
    "DEFAULT_REVIEWER_LABEL",
    "REDACTED_OTHER_EMPLOYEE_TEXT",
    "REDACTED_UNSAFE_CONTENT_TEXT",
    "EmployeePrintDocument",
    "build_employee_print_dto",
    "build_employee_print_filename",
    "format_employee_speeding_provenance",
    "render_employee_print_html",
    "render_employee_print_html_bytes",
    "scrub_employee_free_text",
]
