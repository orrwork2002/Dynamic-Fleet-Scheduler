"""Unit tests for Task 9: Pure Samsara identity classification and shift correction matching."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    DriverIdentityKind,
    IdentityDecision,
    IdentityResolutionAction,
    PreviewSeverity,
    SamsaraShiftRecordDTO,
    ShiftDiffOperation,
)
from src.samsara_csv import (
    ArchivedDriverRef,
    IdentityReferenceData,
    ParsedDriverSummaryRow,
    ParsedShiftRow,
    RawCsvUpload,
    SavedDriverMappingRef,
    ShiftMatchDecision,
    classify_driver_identities,
    compute_natural_shift_key,
    match_and_diff_shifts,
    parse_samsara_uploads,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "scorecards"
DRIVERS_CSV = FIXTURE_DIR / "drivers.csv"
SHIFTS_CSV = FIXTURE_DIR / "shifts.csv"
HUB_CSV = FIXTURE_DIR / "hub.csv"


def _shift_row(
    *,
    physical_row: int = 2,
    filename: str = "shifts.csv",
    driver_name: str = "Avery",
    ext_id: str | None = None,
    shift_id: str | None = None,
    shift_date: date = date(2026, 12, 10),
    start_h: int = 14,
    dep_h: int = 14,
    dep_m: int = 5,
    ret_h: int = 21,
    off_h: int = 21,
    off_m: int = 10,
    driving_seconds: int = 22_500,
    break_seconds: int = 3_840,
    speeding_seconds: int = 60,
    on_duty_seconds: int | None = 26_340,
    speed_tracked_seconds: int | None = 21_900,
) -> ParsedShiftRow:
    return ParsedShiftRow(
        physical_row=physical_row,
        source_filename=filename,
        source_driver_name=driver_name,
        shift_date=shift_date,
        driving_seconds=driving_seconds,
        break_seconds=break_seconds,
        speeding_seconds=speeding_seconds,
        on_duty_seconds=on_duty_seconds,
        speed_tracked_seconds=speed_tracked_seconds,
        on_duty_start_utc=datetime(
            shift_date.year, shift_date.month, shift_date.day, start_h, 0, tzinfo=UTC
        ),
        first_drive_departure_utc=datetime(
            shift_date.year, shift_date.month, shift_date.day, dep_h, dep_m, tzinfo=UTC
        ),
        last_drive_return_utc=datetime(
            shift_date.year, shift_date.month, shift_date.day, ret_h, 0, tzinfo=UTC
        ),
        off_duty_utc=datetime(
            shift_date.year, shift_date.month, shift_date.day, off_h, off_m, tzinfo=UTC
        ),
        external_samsara_id=ext_id,
        samsara_shift_id=shift_id,
        displayed_speeding_pct=Decimal("0.27"),
        displayed_speeding_precision=2,
    )


def _existing_shift_from_parsed(
    sh: ParsedShiftRow,
    ident: CanonicalDriverIdentity,
    *,
    record_id: int = 1,
) -> SamsaraShiftRecordDTO:
    nat_key = compute_natural_shift_key(
        driver_identity=ident,
        shift_date=sh.shift_date,
        on_duty_start_utc=sh.on_duty_start_utc,
        first_drive_departure_utc=sh.first_drive_departure_utc,
        last_drive_return_utc=sh.last_drive_return_utc,
        off_duty_utc=sh.off_duty_utc,
        samsara_shift_id=sh.samsara_shift_id,
    )
    return SamsaraShiftRecordDTO(
        driver_identity=ident,
        shift_date=sh.shift_date,
        driving_seconds=sh.driving_seconds,
        break_seconds=sh.break_seconds,
        speeding_seconds=sh.speeding_seconds,
        natural_shift_key=nat_key,
        on_duty_seconds=sh.on_duty_seconds,
        speed_tracked_seconds=sh.speed_tracked_seconds,
        on_duty_start_utc=sh.on_duty_start_utc,
        first_drive_departure_utc=sh.first_drive_departure_utc,
        last_drive_return_utc=sh.last_drive_return_utc,
        off_duty_utc=sh.off_duty_utc,
        duty_record_incomplete=sh.duty_record_incomplete,
        quality_codes=sh.quality_codes,
        samsara_shift_id=sh.samsara_shift_id,
        shift_record_id=record_id,
        source_import_batch_id=1,
        last_updated_batch_id=1,
        version=1,
        displayed_speeding_pct=sh.displayed_speeding_pct,
        data_notes_sanitized=sh.data_notes_sanitized,
    )


def test_identity_resolution_hierarchy_id_saved_exact_and_alias() -> None:
    """Resolves by stable ID -> saved mapping -> exact canonical name -> normalize_driver_name alias."""
    avery = CanonicalDriverIdentity.for_scheduler("Avery", external_samsara_id="ID-1")
    dana = CanonicalDriverIdentity.for_scheduler("Dana")
    ref = IdentityReferenceData(
        active_scheduler_names=("Avery", "Dana", "Jamie", "Logan"),
        saved_mappings=(
            SavedDriverMappingRef(
                source_identity_key="id:ID-1",
                source_driver_name="Avery Old",
                target_identity=avery,
                external_samsara_id="ID-1",
            ),
            SavedDriverMappingRef(
                source_identity_key="name:dana samsara",
                source_driver_name="Dana Samsara",
                target_identity=dana,
            ),
        ),
    )
    rows = [
        _shift_row(physical_row=2, driver_name="Completely Renamed", ext_id="ID-1"),
        _shift_row(physical_row=3, driver_name="Dana Samsara"),
        _shift_row(physical_row=4, driver_name="jamie"),
        _shift_row(physical_row=5, driver_name="Logon"),  # DRIVER_NAME_ALIASES -> Logan
    ]
    res = classify_driver_identities(shift_rows=rows, reference_data=ref)
    assert not res.has_red_issues
    assert res.resolved_by_source_key["id:ID-1"].scheduler_driver_name == "Avery"
    assert (
        res.resolved_by_source_key["name:dana samsara"].scheduler_driver_name == "Dana"
    )
    assert res.resolved_by_source_key["name:jamie"].scheduler_driver_name == "Jamie"
    assert res.resolved_by_source_key["name:logan"].scheduler_driver_name == "Logan"


def test_conflicting_and_colliding_identities_block_as_red_never_guessing() -> None:
    """Rejects conflicting ID vs name saved mappings and normalized multi-source collisions as RED."""
    avery = CanonicalDriverIdentity.for_scheduler("Avery")
    dana = CanonicalDriverIdentity.for_scheduler("Dana")
    ref = IdentityReferenceData(
        active_scheduler_names=("Avery", "Dana"),
        saved_mappings=(
            SavedDriverMappingRef(
                source_identity_key="id:ID-CONFLICT",
                source_driver_name="Avery",
                target_identity=avery,
                external_samsara_id="ID-CONFLICT",
            ),
            SavedDriverMappingRef(
                source_identity_key="name:dana alias",
                source_driver_name="Dana Alias",
                target_identity=dana,
            ),
        ),
    )
    # 1. Conflict: ID-CONFLICT maps to Avery, but source name "Dana Alias" has saved mapping to Dana.
    conflict_res = classify_driver_identities(
        shift_rows=[
            _shift_row(physical_row=2, driver_name="Dana Alias", ext_id="ID-CONFLICT")
        ],
        reference_data=ref,
    )
    assert conflict_res.has_red_issues
    assert any(i.code == "AMBIGUOUS_DRIVER_IDENTITY" for i in conflict_res.issues)
    assert "id:ID-CONFLICT" not in conflict_res.resolved_by_source_key

    # 2. Collision: two distinct IDs both normalize to active driver "Avery" without explicit mappings.
    collision_res = classify_driver_identities(
        shift_rows=[
            _shift_row(physical_row=2, driver_name="Avery", ext_id="D-100"),
            _shift_row(physical_row=3, driver_name="Avry", ext_id="D-200"),
        ],
        reference_data=IdentityReferenceData(active_scheduler_names=("Avery",)),
    )
    assert collision_res.has_red_issues
    assert any(i.code == "DRIVER_IDENTITY_COLLISION" for i in collision_res.issues)
    assert "id:D-100" not in collision_res.resolved_by_source_key
    assert "id:D-200" not in collision_res.resolved_by_source_key


def test_unmatched_shift_bearing_driver_red_and_explicit_map_archive_skip_plus_zero_shift_deactivated() -> (
    None
):
    """Shift-bearing unmatched -> RED; explicit MAP/ARCHIVE/SKIP resolves; never auto-creates active driver; 0-shift deactivated -> auto SKIP."""
    ref = IdentityReferenceData(
        active_scheduler_names=("Avery",),
        archived_drivers=(
            ArchivedDriverRef(
                archived_driver_id=18,
                display_label="Fixture Driver 18",
                external_samsara_id="D18",
            ),
        ),
    )
    rows = [
        _shift_row(physical_row=2, driver_name="Mystery Active", ext_id="M1"),
        _shift_row(physical_row=3, driver_name="Former Driver", ext_id="F1"),
        _shift_row(physical_row=4, driver_name="Skip Me", ext_id="SK1"),
    ]
    zero_shift_deactivated = ParsedDriverSummaryRow(
        physical_row=20,
        source_filename="drivers.csv",
        source_driver_name="Fixture Driver 26",
        driver_status="Deactivated",
        total_shifts_worked=0,
        total_drive_seconds=0,
        external_samsara_id="D26",
    )

    # Without decisions: all 3 shift-bearing drivers are RED, zero-shift deactivated is GREEN_BLUE auto-SKIP.
    res_raw = classify_driver_identities(
        shift_rows=rows,
        driver_summaries=[zero_shift_deactivated],
        reference_data=ref,
    )
    assert res_raw.has_red_issues
    red_keys = {
        i.driver_or_shift_alias
        for i in res_raw.issues
        if i.severity is PreviewSeverity.RED
    }
    assert red_keys == {"Mystery Active", "Former Driver", "Skip Me"}
    assert "id:D26" in res_raw.skipped_source_keys
    assert any(
        i.code == "ZERO_SHIFT_DEACTIVATED_AUTO_SKIP"
        and i.severity is PreviewSeverity.GREEN_BLUE
        for i in res_raw.issues
    )

    # Attempting to MAP to a non-existent active driver must fail RED (never auto-creates active drivers).
    bad_map = classify_driver_identities(
        shift_rows=[rows[0]],
        reference_data=ref,
        decisions=[
            IdentityDecision(
                source_identity_key="id:M1",
                action=IdentityResolutionAction.MAP,
                target_scheduler_driver_name="NonExistentDriver",
            )
        ],
    )
    assert bad_map.has_red_issues
    assert any(i.code == "INVALID_MAPPING_TARGET" for i in bad_map.issues)

    # Valid explicit MAP / ARCHIVE / SKIP resolves cleanly with zero RED issues.
    res_resolved = classify_driver_identities(
        shift_rows=rows,
        driver_summaries=[zero_shift_deactivated],
        reference_data=ref,
        decisions=[
            IdentityDecision(
                source_identity_key="id:M1",
                action=IdentityResolutionAction.MAP,
                target_scheduler_driver_name="Avery",
            ),
            IdentityDecision(
                source_identity_key="id:F1",
                action=IdentityResolutionAction.ARCHIVE,
                archived_display_label="Former Driver",
                external_samsara_id="F1",
            ),
            IdentityDecision(
                source_identity_key="id:SK1",
                action=IdentityResolutionAction.SKIP,
            ),
        ],
    )
    assert not res_resolved.has_red_issues
    assert (
        res_resolved.resolved_by_source_key["id:M1"].kind
        is DriverIdentityKind.SCHEDULER
    )
    assert "id:F1" in res_resolved.pending_archive_by_source_key
    assert "id:SK1" in res_resolved.skipped_source_keys


def test_two_same_day_shifts_coexist_and_changed_anchor_or_new_id_blocks_red() -> None:
    """Disjoint same-day shifts coexist as INSERT; changed start anchor or newly supplied ID blocks RED until decided."""
    avery = CanonicalDriverIdentity.for_scheduler("Avery")
    resolved = {"name:avery": avery}

    morning = _shift_row(
        physical_row=2,
        driver_name="Avery",
        start_h=14,
        dep_h=14,
        dep_m=5,
        ret_h=19,
        off_h=19,
        off_m=10,
    )
    afternoon = _shift_row(
        physical_row=3,
        driver_name="Avery",
        start_h=20,
        dep_h=20,
        dep_m=5,
        ret_h=23,
        off_h=23,
        off_m=10,
    )
    existing_morning = _existing_shift_from_parsed(morning, avery, record_id=1)

    # 1. Disjoint second shift on same day coexists cleanly as INSERT while morning is UNCHANGED.
    res_coexist = match_and_diff_shifts(
        shift_rows=[morning, afternoon],
        resolved_identities=resolved,
        existing_shifts=[existing_morning],
    )
    assert not res_coexist.has_red_issues
    assert res_coexist.unchanged_count == 1
    assert res_coexist.insert_count == 1
    assert res_coexist.update_count == 0

    # 2. Changed anchor overlapping existing morning shift -> RED requiring explicit decision.
    shifted_morning = _shift_row(
        physical_row=2,
        driver_name="Avery",
        start_h=15,
        dep_h=15,
        dep_m=5,
        ret_h=20,
        off_h=20,
        off_m=10,
    )
    res_anchor = match_and_diff_shifts(
        shift_rows=[shifted_morning],
        resolved_identities=resolved,
        existing_shifts=[existing_morning],
    )
    assert res_anchor.has_red_issues
    assert res_anchor.issues[0].code == "CHANGED_SHIFT_ANCHOR_REQUIRES_DECISION"

    # Explicit decision resolves changed anchor to UPDATE (YELLOW).
    res_anchor_decided = match_and_diff_shifts(
        shift_rows=[shifted_morning],
        resolved_identities=resolved,
        existing_shifts=[existing_morning],
        match_decisions=[
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:2",
                action="match_existing",
                target_logical_shift_key=existing_morning.natural_shift_key,
            )
        ],
    )
    assert not res_anchor_decided.has_red_issues
    assert res_anchor_decided.update_count == 1
    assert any(
        i.severity is PreviewSeverity.YELLOW and i.code == "HISTORICAL_SHIFT_MODIFIED"
        for i in res_anchor_decided.issues
    )

    # 3. Newly supplied Shift ID on previously ID-less existing shift -> RED until decided.
    with_new_id = _shift_row(
        physical_row=2,
        driver_name="Avery",
        shift_id="SH-NEW-1",
        start_h=14,
        dep_h=14,
        dep_m=5,
        ret_h=19,
        off_h=19,
        off_m=10,
    )
    res_new_id = match_and_diff_shifts(
        shift_rows=[with_new_id],
        resolved_identities=resolved,
        existing_shifts=[existing_morning],
    )
    assert res_new_id.has_red_issues
    assert res_new_id.issues[0].code == "NEWLY_SUPPLIED_SHIFT_ID_REQUIRES_DECISION"


def test_exact_repeat_1min_correction_partial_file_no_delete_and_summary_only_no_fabrication() -> (
    None
):
    """Tests UNCHANGED no-op, 1-minute 0-tolerance UPDATE (YELLOW), partial file never deleting, and CSV1/3 never fabricating shifts."""
    avery = CanonicalDriverIdentity.for_scheduler("Avery")
    resolved = {"name:avery": avery}

    s1 = _shift_row(
        physical_row=2,
        shift_id="S01",
        shift_date=date(2026, 12, 10),
        driving_seconds=22_500,
    )
    s2 = _shift_row(
        physical_row=3,
        shift_id="S02",
        shift_date=date(2026, 12, 11),
        driving_seconds=23_400,
    )
    ex1 = _existing_shift_from_parsed(s1, avery, record_id=1)
    ex2 = _existing_shift_from_parsed(s2, avery, record_id=2)

    # 1. Exact repeat (renamed file) -> UNCHANGED GREEN_BLUE no-op.
    s1_renamed = _shift_row(
        physical_row=2,
        filename="renamed_export.csv",
        shift_id="S01",
        shift_date=date(2026, 12, 10),
        driving_seconds=22_500,
    )
    res_repeat = match_and_diff_shifts(
        shift_rows=[s1_renamed],
        resolved_identities=resolved,
        existing_shifts=[ex1, ex2],
    )
    assert not res_repeat.has_red_issues
    assert res_repeat.unchanged_count == 1
    assert res_repeat.insert_count == 0
    assert res_repeat.update_count == 0
    # Partial file absent s2 never produces a delete!
    assert len(res_repeat.diffs) == 1
    assert res_repeat.diffs[0].operation is ShiftDiffOperation.UNCHANGED

    # 2. 1-minute (60s) historical modification -> UPDATE + YELLOW (0 tolerance!).
    s1_plus_1min = _shift_row(
        physical_row=2,
        shift_id="S01",
        shift_date=date(2026, 12, 10),
        driving_seconds=22_560,
    )
    res_mod = match_and_diff_shifts(
        shift_rows=[s1_plus_1min],
        resolved_identities=resolved,
        existing_shifts=[ex1, ex2],
    )
    assert not res_mod.has_red_issues
    assert res_mod.update_count == 1
    assert res_mod.diffs[0].operation is ShiftDiffOperation.UPDATE
    assert res_mod.diffs[0].before == ex1
    assert res_mod.diffs[0].after is not None
    assert res_mod.diffs[0].after.driving_seconds == 22_560
    assert res_mod.diffs[0].changed_fields == ("driving_seconds",)
    assert any(
        i.severity is PreviewSeverity.YELLOW and i.code == "HISTORICAL_SHIFT_MODIFIED"
        for i in res_mod.issues
    )

    # 3. CSV 1 + CSV 3 alone (zero CSV 2 rows) never fabricates shifts!
    win = DateWindow(date(2026, 12, 9), date(2026, 12, 22))
    bundle_summaries_only = parse_samsara_uploads(
        [
            RawCsvUpload("drivers.csv", DRIVERS_CSV.read_bytes()),
            RawCsvUpload("hub.csv", HUB_CSV.read_bytes()),
        ],
        reporting_window=win,
    )
    assert len(bundle_summaries_only.shift_rows) == 0
    res_empty = match_and_diff_shifts(
        shift_rows=bundle_summaries_only.shift_rows,
        resolved_identities=resolved,
        existing_shifts=[ex1],
    )
    assert res_empty.diffs == ()
    assert res_empty.insert_count == 0
    assert res_empty.update_count == 0


def test_deactivated_driver_with_actual_shifts_blocks_red_and_resolves_via_archive() -> (
    None
):
    """Deactivated CSV 1 driver WITH actual CSV 2 shifts (D18) blocks RED (not auto-skipped) and resolves via ARCHIVE."""
    win = DateWindow(date(2026, 12, 9), date(2026, 12, 22))
    bundle = parse_samsara_uploads(
        [
            RawCsvUpload("drivers.csv", DRIVERS_CSV.read_bytes()),
            RawCsvUpload("shifts.csv", SHIFTS_CSV.read_bytes()),
        ],
        reporting_window=win,
    )
    assert not bundle.has_red_issues

    # Map D01..D17 as active roster drivers; leave D18 (Deactivated with 5 shifts) unmapped.
    active_names = tuple(f"Fixture Driver {i:02d}" for i in range(1, 18))
    ref = IdentityReferenceData(active_scheduler_names=active_names)

    res_blocked = classify_driver_identities(
        shift_rows=bundle.shift_rows,
        driver_summaries=bundle.parsed_driver_summaries,
        reference_data=ref,
    )
    assert res_blocked.has_red_issues
    red_d18 = [
        i
        for i in res_blocked.issues
        if i.severity is PreviewSeverity.RED
        and i.code == "UNMAPPED_SHIFT_BEARING_DRIVER"
        and i.driver_or_shift_alias == "Fixture Driver 18"
    ]
    assert len(red_d18) == 1
    assert "id:D18" not in res_blocked.skipped_source_keys
    # Zero-shift deactivated rows (D26..D38) are auto-skipped GREEN_BLUE.
    assert "id:D26" in res_blocked.skipped_source_keys
    assert "id:D38" in res_blocked.skipped_source_keys

    # Resolving D18 explicitly via ARCHIVE clears all RED issues.
    res_archived = classify_driver_identities(
        shift_rows=bundle.shift_rows,
        driver_summaries=bundle.parsed_driver_summaries,
        reference_data=ref,
        decisions=[
            IdentityDecision(
                source_identity_key="id:D18",
                action=IdentityResolutionAction.ARCHIVE,
                archived_driver_id=18,
                archived_display_label="Fixture Driver 18",
                external_samsara_id="D18",
            )
        ],
    )
    assert not res_archived.has_red_issues
    assert (
        res_archived.resolved_by_source_key["id:D18"].kind
        is DriverIdentityKind.ARCHIVED
    )
    assert res_archived.resolved_by_source_key["id:D18"].archived_driver_id == 18


def test_same_sid_shift_date_change_cross_driver_decision_and_new_id_adoption() -> None:
    """Verifies shift_date 0-tolerance diff, cross-driver ShiftMatchDecision RED rejection, and new-ID adoption UPDATE."""
    avery = CanonicalDriverIdentity.for_scheduler("Avery")
    dana = CanonicalDriverIdentity.for_scheduler("Dana")
    resolved = {"name:avery": avery, "name:dana": dana}

    # 1. Same-SID shift_date change with blank timestamps -> UPDATE (YELLOW) with "shift_date" in changed_fields.
    ex_blank_ts = SamsaraShiftRecordDTO(
        driver_identity=avery,
        shift_date=date(2026, 12, 10),
        driving_seconds=22_500,
        break_seconds=3_840,
        speeding_seconds=60,
        natural_shift_key="scheduler:avery|sid:SH-DATE-1",
        on_duty_seconds=None,
        speed_tracked_seconds=21_900,
        on_duty_start_utc=None,
        first_drive_departure_utc=None,
        last_drive_return_utc=None,
        off_duty_utc=None,
        duty_record_incomplete=True,
        samsara_shift_id="SH-DATE-1",
        shift_record_id=10,
        source_import_batch_id=1,
        last_updated_batch_id=1,
        version=1,
        displayed_speeding_pct=Decimal("0.27"),
    )
    incoming_moved_date = ParsedShiftRow(
        physical_row=2,
        source_filename="shifts.csv",
        source_driver_name="Avery",
        shift_date=date(2026, 12, 11),
        driving_seconds=22_500,
        break_seconds=3_840,
        speeding_seconds=60,
        on_duty_seconds=None,
        speed_tracked_seconds=21_900,
        duty_record_incomplete=True,
        samsara_shift_id="SH-DATE-1",
        displayed_speeding_pct=Decimal("0.27"),
        displayed_speeding_precision=2,
    )
    res_date = match_and_diff_shifts(
        shift_rows=[incoming_moved_date],
        resolved_identities=resolved,
        existing_shifts=[ex_blank_ts],
    )
    assert not res_date.has_red_issues
    assert res_date.update_count == 1
    assert res_date.unchanged_count == 0
    assert res_date.diffs[0].operation is ShiftDiffOperation.UPDATE
    assert res_date.diffs[0].changed_fields == ("shift_date",)
    assert any(
        i.severity is PreviewSeverity.YELLOW and i.code == "HISTORICAL_SHIFT_MODIFIED"
        for i in res_date.issues
    )

    # 2. Cross-driver ShiftMatchDecision -> RED INVALID_SHIFT_MATCH_TARGET.
    dana_row = _shift_row(
        physical_row=3, driver_name="Dana", shift_date=date(2026, 12, 10)
    )
    res_cross = match_and_diff_shifts(
        shift_rows=[dana_row],
        resolved_identities=resolved,
        existing_shifts=[ex_blank_ts],
        match_decisions=[
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:3",
                action="match_existing",
                target_logical_shift_key=ex_blank_ts.natural_shift_key,
            )
        ],
    )
    assert res_cross.has_red_issues
    assert res_cross.issues[0].code == "INVALID_SHIFT_MATCH_TARGET"
    assert res_cross.update_count == 0

    # 3. Resolving NEWLY_SUPPLIED_SHIFT_ID_REQUIRES_DECISION via match_existing -> UPDATE adopting samsara_shift_id.
    idless_base = _shift_row(physical_row=2, driver_name="Avery", shift_id=None)
    ex_idless = _existing_shift_from_parsed(idless_base, avery, record_id=20)
    incoming_adopted = _shift_row(
        physical_row=2, driver_name="Avery", shift_id="SH-ADOPTED-20"
    )
    res_adopt = match_and_diff_shifts(
        shift_rows=[incoming_adopted],
        resolved_identities=resolved,
        existing_shifts=[ex_idless],
        match_decisions=[
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:2",
                action="match_existing",
                target_logical_shift_key=ex_idless.natural_shift_key,
            )
        ],
    )
    assert not res_adopt.has_red_issues
    assert res_adopt.update_count == 1
    assert res_adopt.diffs[0].operation is ShiftDiffOperation.UPDATE
    assert res_adopt.diffs[0].changed_fields == ("samsara_shift_id",)
    assert res_adopt.diffs[0].after is not None
    assert res_adopt.diffs[0].after.samsara_shift_id == "SH-ADOPTED-20"
    assert any(
        i.severity is PreviewSeverity.YELLOW and i.code == "HISTORICAL_SHIFT_MODIFIED"
        for i in res_adopt.issues
    )


def test_rem05_shift_match_decision_collisions_and_cleared_sid_reinsert_blocked() -> (
    None
):
    """REM-05 (44.2-H2): Probes 3a, 3b, 3c, and 4a emit RED issues instead of passing preview."""
    avery = CanonicalDriverIdentity.for_scheduler("Avery")
    dana = CanonicalDriverIdentity.for_scheduler("Dana")
    resolved = {"name:avery": avery, "name:dana": dana}

    base_sh100 = _shift_row(physical_row=2, driver_name="Avery", shift_id="SH-100")
    ex_sh100 = _existing_shift_from_parsed(base_sh100, avery, record_id=10)
    base_sh200 = _shift_row(
        physical_row=3,
        driver_name="Avery",
        shift_date=date(2026, 12, 11),
        shift_id="SH-200",
    )
    ex_sh200 = _existing_shift_from_parsed(base_sh200, avery, record_id=11)

    # Probe 3a: Two incoming rows targeting the same existing shift via match_existing -> RED
    in_3a_1 = _shift_row(
        physical_row=2, driver_name="Avery", shift_id="SH-100", driving_seconds=22000
    )
    in_3a_2 = _shift_row(
        physical_row=3,
        driver_name="Avery",
        shift_date=date(2026, 12, 10),
        shift_id=None,
        driving_seconds=23000,
    )
    res_3a = match_and_diff_shifts(
        shift_rows=[in_3a_1, in_3a_2],
        resolved_identities=resolved,
        existing_shifts=[ex_sh100],
        match_decisions=[
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:2",
                action="match_existing",
                target_logical_shift_key=ex_sh100.natural_shift_key,
            ),
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:3",
                action="match_existing",
                target_logical_shift_key=ex_sh100.natural_shift_key,
            ),
        ],
    )
    assert res_3a.has_red_issues
    assert any(
        i.code == "DUPLICATE_SHIFT_MATCH_TARGET" and i.severity is PreviewSeverity.RED
        for i in res_3a.issues
    )

    # Probe 3b: insert_new with an existing samsara_shift_id -> RED SHIFT_ID_COLLISION
    res_3b = match_and_diff_shifts(
        shift_rows=[in_3a_1],
        resolved_identities=resolved,
        existing_shifts=[ex_sh100],
        match_decisions=[
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:2",
                action="insert_new",
            )
        ],
    )
    assert res_3b.has_red_issues
    assert any(
        i.code in {"SHIFT_ID_COLLISION", "NATURAL_SHIFT_KEY_COLLISION"}
        and i.severity is PreviewSeverity.RED
        for i in res_3b.issues
    )

    # Probe 3c: match_existing on SH-200 while carrying SH-100 owned by another row -> RED
    in_3c = _shift_row(
        physical_row=2,
        driver_name="Avery",
        shift_date=date(2026, 12, 11),
        shift_id="SH-100",
    )
    res_3c = match_and_diff_shifts(
        shift_rows=[in_3c],
        resolved_identities=resolved,
        existing_shifts=[ex_sh100, ex_sh200],
        match_decisions=[
            ShiftMatchDecision(
                incoming_row_key="shifts.csv:2",
                action="match_existing",
                target_logical_shift_key=ex_sh200.natural_shift_key,
            )
        ],
    )
    assert res_3c.has_red_issues
    assert any(
        i.code == "SHIFT_ID_COLLISION" and i.severity is PreviewSeverity.RED
        for i in res_3c.issues
    )

    # Probe 4a: Existing shift had samsara_shift_id cleared to None while keeping
    # natural_shift_key='scheduler:avery|sid:SH-100'; inserting a new Avery row with SH-100 -> RED
    from dataclasses import replace

    ex_cleared_sid = replace(ex_sh100, samsara_shift_id=None)
    in_4a = _shift_row(
        physical_row=2,
        driver_name="Avery",
        shift_date=date(2026, 12, 12),
        shift_id="SH-100",
    )
    res_4a = match_and_diff_shifts(
        shift_rows=[in_4a],
        resolved_identities=resolved,
        existing_shifts=[ex_cleared_sid],
    )
    assert res_4a.has_red_issues
    assert any(
        i.code == "NATURAL_SHIFT_KEY_COLLISION" and i.severity is PreviewSeverity.RED
        for i in res_4a.issues
    )

    # Probe 3d: Two distinct incoming rows (Avery & Dana) sharing one samsara_shift_id -> RED
    in_batch_dup_1 = _shift_row(
        physical_row=2, driver_name="Avery", shift_id="SH-SHARED"
    )
    in_batch_dup_2 = _shift_row(
        physical_row=3, driver_name="Dana", shift_id="SH-SHARED"
    )
    res_3d = match_and_diff_shifts(
        shift_rows=[in_batch_dup_1, in_batch_dup_2],
        resolved_identities=resolved,
        existing_shifts=[],
    )
    assert res_3d.has_red_issues
    assert any(
        i.code == "SHIFT_ID_COLLISION" and i.severity is PreviewSeverity.RED
        for i in res_3d.issues
    )
