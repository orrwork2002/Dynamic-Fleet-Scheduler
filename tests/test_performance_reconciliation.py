"""End-to-end pure parser + engine reconciliation tests against the 104-shift fixture (Task 13).

Feeds the actual fixture bytes (`drivers.csv`, `shifts.csv`, `hub.csv`) through the public
APIs of `src/samsara_csv.py` and `src/performance_engine.py`, verifying population, windowing,
integer-second totals, thresholds, pooled speeding, quality codes, 18/18 CSV 1 and 14/14
computable CSV 3 reconciliation (`delta=0`), zero canary leakage, CSV 2-only parity, and
CSV 1 speed-bridge activation & invalidation without altering raw totals.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from src.performance_engine import (
    build_driver_scorecard,
    build_hub_overview,
    compare_driver_summary,
    compare_hub_summaries,
    format_seconds_hm,
    format_speeding_provenance_label,
    reduce_productivity,
    resolve_driver_speeding,
    resolve_hub_speeding,
    round_half_up_pct,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    CsvFileKind,
    DateWindow,
    DriverIdentityKind,
    IdentityDecision,
    IdentityResolutionAction,
    PreviewSeverity,
    SamsaraDriverSummaryDTO,
    SamsaraShiftRecordDTO,
    ShiftDiffOperation,
    ShiftQualityCode,
    SpeedingProvenance,
    SummaryValidationResult,
)
from src.samsara_csv import (
    ArchivedDriverRef,
    IdentityReferenceData,
    ParsedUploadBundle,
    RawCsvUpload,
    classify_driver_identities,
    filter_shifts_by_window,
    match_and_diff_shifts,
    parse_samsara_uploads,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "scorecards"
DRIVERS_CSV = FIXTURE_DIR / "drivers.csv"
SHIFTS_CSV = FIXTURE_DIR / "shifts.csv"
HUB_CSV = FIXTURE_DIR / "hub.csv"
EXPECTED_JSON = FIXTURE_DIR / "expected.json"

FIXTURE_WINDOW = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
ACTIVE_ROSTER_NAMES: tuple[str, ...] = tuple(
    f"Fixture Driver {i:02d}" for i in range(1, 18)
)
CANARY_TOKENS: tuple[str, ...] = ("DROP_ORIGIN_CANARY", "DROP_DESTINATION_CANARY")


def _load_expected() -> dict[str, Any]:
    return dict(json.loads(EXPECTED_JSON.read_text(encoding="utf-8")))


def _strip_column_from_csv_bytes(raw_bytes: bytes, column_name: str) -> bytes:
    """Removes a single column by exact header name from UTF-8 CSV bytes."""
    text = raw_bytes.decode("utf-8-sig")
    reader = list(csv.reader(io.StringIO(text, newline="")))
    assert reader, "CSV must have a header row"
    header = reader[0]
    col_idx = header.index(column_name)
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    for row in reader:
        writer.writerow([cell for i, cell in enumerate(row) if i != col_idx])
    return out.getvalue().encode("utf-8")


def _mutate_csv1_cell(
    raw_bytes: bytes,
    *,
    samsara_driver_id: str,
    column_name: str,
    new_value: str,
) -> bytes:
    """Alters one specific cell in CSV 1 bytes for a given Samsara driver ID."""
    text = raw_bytes.decode("utf-8-sig")
    reader = list(csv.reader(io.StringIO(text, newline="")))
    header = reader[0]
    id_idx = header.index("Samsara driver ID")
    col_idx = header.index(column_name)
    mutated = False
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    for row in reader[1:]:
        row_copy = list(row)
        if row_copy[id_idx].strip() == samsara_driver_id:
            row_copy[col_idx] = new_value
            mutated = True
        writer.writerow(row_copy)
    assert mutated, f"Driver ID {samsara_driver_id} not found in CSV 1"
    return out.getvalue().encode("utf-8")


def _parse_classify_and_materialize_shifts(
    uploads: list[RawCsvUpload],
    *,
    window: DateWindow = FIXTURE_WINDOW,
    archive_d18_decision: bool = True,
) -> tuple[
    ParsedUploadBundle,
    tuple[SamsaraShiftRecordDTO, ...],
    dict[str, CanonicalDriverIdentity],
    frozenset[str],
    tuple[SamsaraDriverSummaryDTO, ...],
]:
    """Runs the pure `samsara_csv` pipeline and materializes accepted `SamsaraShiftRecordDTO`s."""
    bundle = parse_samsara_uploads(uploads, reporting_window=window)
    in_window_rows, _ = filter_shifts_by_window(bundle.shift_rows, window)

    ref_data = IdentityReferenceData(
        active_scheduler_names=ACTIVE_ROSTER_NAMES,
        archived_drivers=(
            ArchivedDriverRef(
                archived_driver_id=18,
                display_label="Fixture Driver 18",
                external_samsara_id="D18",
            ),
        )
        if not archive_d18_decision
        else (),
    )
    decisions = (
        (
            IdentityDecision(
                source_identity_key="id:D18",
                action=IdentityResolutionAction.ARCHIVE,
                archived_driver_id=18,
                archived_display_label="Fixture Driver 18",
                external_samsara_id="D18",
            ),
        )
        if archive_d18_decision
        else ()
    )

    id_result = classify_driver_identities(
        shift_rows=in_window_rows,
        driver_summaries=bundle.parsed_driver_summaries,
        reference_data=ref_data,
        decisions=decisions,
    )
    assert not id_result.has_red_issues, (
        f"Unexpected RED identity issues: {id_result.issues}"
    )

    match_res = match_and_diff_shifts(
        shift_rows=in_window_rows,
        resolved_identities=id_result.resolved_by_source_key,
        skipped_source_keys=id_result.skipped_source_keys,
        existing_shifts=(),
    )
    assert not match_res.has_red_issues, (
        f"Unexpected RED match issues: {match_res.issues}"
    )

    shift_dtos: list[SamsaraShiftRecordDTO] = []
    for idx, diff in enumerate(match_res.diffs, start=1):
        if diff.operation is ShiftDiffOperation.INSERT and diff.after is not None:
            s_in = diff.after
            assert s_in.natural_shift_key is not None
            shift_dtos.append(
                SamsaraShiftRecordDTO(
                    driver_identity=s_in.driver_identity,
                    shift_date=s_in.shift_date,
                    driving_seconds=s_in.driving_seconds,
                    break_seconds=s_in.break_seconds,
                    speeding_seconds=s_in.speeding_seconds,
                    natural_shift_key=s_in.natural_shift_key,
                    on_duty_seconds=s_in.on_duty_seconds,
                    speed_tracked_seconds=s_in.speed_tracked_seconds,
                    on_duty_start_utc=s_in.on_duty_start_utc,
                    first_drive_departure_utc=s_in.first_drive_departure_utc,
                    last_drive_return_utc=s_in.last_drive_return_utc,
                    off_duty_utc=s_in.off_duty_utc,
                    duty_record_incomplete=s_in.duty_record_incomplete,
                    quality_codes=s_in.quality_codes,
                    samsara_shift_id=s_in.samsara_shift_id,
                    shift_record_id=idx,
                    source_import_batch_id=1,
                    last_updated_batch_id=1,
                    version=1,
                    displayed_speeding_pct=s_in.displayed_speeding_pct,
                    data_notes_sanitized=s_in.data_notes_sanitized,
                )
            )

    bound_summaries: list[SamsaraDriverSummaryDTO] = []
    for summary in bundle.driver_summaries:
        resolved_ident = id_result.resolved_by_source_key.get(
            summary.source_identity_key
        )
        bound_summaries.append(
            replace(
                summary,
                resolved_identity=resolved_ident,
                source_batch_id=1,
            )
        )

    return (
        bundle,
        tuple(shift_dtos),
        dict(id_result.resolved_by_source_key),
        id_result.skipped_source_keys,
        tuple(bound_summaries),
    )


def _assert_no_canaries(*objects: object) -> None:
    """Asserts that neither discarded address canary appears anywhere in the repr of outputs."""
    for obj in objects:
        rendered = repr(obj)
        for token in CANARY_TOKENS:
            assert token not in rendered, (
                f"Canary {token!r} leaked into {type(obj).__name__}"
            )


def test_full_three_csv_reconciliation_matches_independent_oracle() -> None:
    """Feeds all three fixture CSVs (shuffled + renamed) through parser -> engine."""
    expected = _load_expected()
    drivers_bytes = DRIVERS_CSV.read_bytes()
    shifts_bytes = SHIFTS_CSV.read_bytes()
    hub_bytes = HUB_CSV.read_bytes()

    # Deliberately shuffle order & rename files to prove header-signature detection.
    uploads = [
        RawCsvUpload("renamed_c.csv", hub_bytes),
        RawCsvUpload("renamed_b.csv", shifts_bytes),
        RawCsvUpload("renamed_a.csv", drivers_bytes),
    ]

    bundle = parse_samsara_uploads(uploads, reporting_window=FIXTURE_WINDOW)
    assert not bundle.has_red_issues
    assert len(bundle.yellow_issues) == 0
    assert set(bundle.file_kinds_present) == {
        CsvFileKind.DRIVER_SUMMARY,
        CsvFileKind.SHIFT_RECORDS,
        CsvFileKind.HUB_SUMMARY,
    }

    # 1. Population checks from parsed CSV 1.
    assert len(bundle.parsed_driver_summaries) == expected["tagged"] == 38
    deactivated_rows = [
        r
        for r in bundle.parsed_driver_summaries
        if r.driver_status.lower() == "deactivated"
    ]
    assert len(deactivated_rows) == expected["deactivated"] == 14
    with_activity_rows = [
        r for r in bundle.parsed_driver_summaries if r.total_shifts_worked > 0
    ]
    zero_shift_rows = [
        r for r in bundle.parsed_driver_summaries if r.total_shifts_worked == 0
    ]
    assert len(with_activity_rows) == expected["with_activity"] == 18
    assert len(zero_shift_rows) == 20

    # 2. Window filtering: 106 raw -> 104 in Dec 9-22 PT (S105 Dec 8 & S106 Dec 23 excluded).
    assert len(bundle.shift_rows) == expected["raw_shift_rows"] == 106
    in_window_rows, excluded_rows = filter_shifts_by_window(
        bundle.shift_rows, FIXTURE_WINDOW
    )
    assert len(in_window_rows) == expected["shift_count"] == 104
    assert sorted(r.samsara_shift_id or "" for r in excluded_rows) == [
        "S105",
        "S106",
    ]
    assert {r.samsara_shift_id: r.shift_date for r in excluded_rows} == {
        "S105": date(2026, 12, 8),
        "S106": date(2026, 12, 23),
    }

    # 3. Identity classification: without D18 decision, D18 blocks RED; with ARCHIVE decision, passes!
    unmapped_res = classify_driver_identities(
        shift_rows=in_window_rows,
        driver_summaries=bundle.parsed_driver_summaries,
        reference_data=IdentityReferenceData(
            active_scheduler_names=ACTIVE_ROSTER_NAMES
        ),
    )
    assert unmapped_res.has_red_issues
    assert any(
        i.code == "UNMAPPED_SHIFT_BEARING_DRIVER"
        and i.driver_or_shift_alias == "Fixture Driver 18"
        for i in unmapped_res.issues
    )

    _, shift_dtos, resolved_map, skipped_keys, bound_summaries = (
        _parse_classify_and_materialize_shifts(uploads, archive_d18_decision=True)
    )
    assert len(shift_dtos) == 104
    assert len(resolved_map) == 18
    assert len(skipped_keys) == 20

    scheduler_ids = sorted(
        ident.external_samsara_id or ""
        for ident in resolved_map.values()
        if ident.kind is DriverIdentityKind.SCHEDULER
    )
    archived_ids = sorted(
        ident.external_samsara_id or ""
        for ident in resolved_map.values()
        if ident.kind is DriverIdentityKind.ARCHIVED
    )
    assert scheduler_ids == [f"D{i:02d}" for i in range(1, 18)]
    assert archived_ids == ["D18"]

    # 4. Quality codes on the 104 materialized shifts.
    incomplete_duty_shifts = [s for s in shift_dtos if s.duty_record_incomplete]
    assert len(incomplete_duty_shifts) == expected["duty_missing"] == 5
    for s in incomplete_duty_shifts:
        assert s.on_duty_seconds is None
        assert ShiftQualityCode.DUTY_LOG_INCOMPLETE in s.quality_codes
    assert all(
        ShiftQualityCode.MISSING_SPEED_TRACKED_DENOMINATOR not in s.quality_codes
        for s in shift_dtos
    )
    assert sorted(s.driving_seconds // 60 for s in incomplete_duty_shifts) == [
        210,
        375,
        375,
        380,
        395,
    ]

    # 5. Productivity, duty, break, thresholds, and pooled speeding via `performance_engine`.
    prod = reduce_productivity(shift_dtos, window=FIXTURE_WINDOW)
    assert prod.total_shifts == 104
    assert prod.raw_total_driving_seconds == expected["drive_seconds"] == 2_272_200
    assert format_seconds_hm(prod.raw_total_driving_seconds) == "631:10"
    assert prod.raw_avg_driving_seconds is not None
    assert (
        format_seconds_hm(prod.raw_avg_driving_seconds)
        == expected["drive_mean_hm"]
        == "06:04"
    )

    assert prod.duty_eligible_n == expected["duty_n"] == 99
    assert prod.duty_incomplete_n == expected["duty_missing"] == 5
    assert prod.total_on_duty_seconds == 2_548_260
    assert prod.avg_on_duty_seconds is not None
    assert (
        format_seconds_hm(prod.avg_on_duty_seconds)
        == expected["duty_mean_hm"]
        == "07:09"
    )

    assert prod.break_n == expected["break_n"] == 104
    assert prod.total_break_seconds == 399_360
    assert prod.avg_break_seconds is not None
    assert (
        format_seconds_hm(prod.avg_break_seconds)
        == expected["break_mean_hm"]
        == "01:04"
    )

    assert prod.shifts_gte_6h == expected["ge360"] == 80
    assert prod.shifts_gte_6h30_fixed == expected["ge390"] == 51
    assert prod.shifts_gte_target == expected["ge390"] == 51
    assert prod.shifts_gte_7h == expected["ge420"] == 10
    assert prod.shifts_lt_6h == expected["lt360"] == 24
    assert prod.shifts_lt_4h == expected["lt240"] == 9

    hub_safety = resolve_hub_speeding(shift_dtos, window=FIXTURE_WINDOW)
    assert hub_safety.provenance is SpeedingProvenance.EXACT_SHIFT
    assert hub_safety.eligible_n == 104
    assert hub_safety.total_speeding_seconds == expected["speed_seconds"] == 8_880
    assert format_seconds_hm(hub_safety.total_speeding_seconds) == "02:28"
    assert (
        hub_safety.total_speed_tracked_seconds
        == expected["tracked_seconds"]
        == 2_205_660
    )
    assert format_seconds_hm(hub_safety.total_speed_tracked_seconds) == "612:41"
    assert hub_safety.pooled_speeding_pct is not None
    assert hub_safety.pooled_speeding_pct == pytest.approx(
        (8_880 * 100.0) / 2_205_660, abs=1e-12
    )
    assert (
        f"{round_half_up_pct(hub_safety.pooled_speeding_pct, 2):.2f}%"
        == expected["pooled_display"]
        == "0.40%"
    )

    # 6. Hub Overview projection consistency (17 active + 1 archived = 18 rows).
    overview = build_hub_overview(
        window=FIXTURE_WINDOW,
        shifts=shift_dtos,
        as_of_date=date(2026, 12, 22),
    )
    assert overview.total_active_drivers_with_activity == 17
    assert overview.total_archived_drivers_with_activity == 1
    assert len(overview.rows) == 18
    assert overview.total_shifts == 104
    assert overview.hub_total_driving_seconds == 2_272_200
    assert overview.hub_duty_eligible_n == 99
    assert overview.hub_total_speeding_seconds == 8_880
    assert overview.hub_total_speed_tracked_seconds == 2_205_660
    assert overview.hub_speeding_provenance is SpeedingProvenance.EXACT_SHIFT
    assert overview.hub_shifts_gte_6h == 80
    assert overview.hub_shifts_gte_6h30_fixed == 51
    assert overview.hub_shifts_gte_7h == 10
    assert overview.hub_shifts_lt_6h == 24
    assert overview.hub_shifts_lt_4h == 9

    # 7. Reconcile all 18/18 active/archived CSV 1 driver summaries with exact delta=0.
    active_summaries = [s for s in bound_summaries if s.resolved_identity is not None]
    assert len(active_summaries) == 18
    driver_scorecards = []
    for summary in active_summaries:
        comp = compare_driver_summary(
            summary, shift_dtos, window=FIXTURE_WINDOW, filename="drivers.csv"
        )
        assert comp.status.validation_result is SummaryValidationResult.VALIDATED, (
            f"Driver {summary.source_driver_name} failed reconciliation: {comp.issues}"
        )
        assert comp.issues == (), (
            f"Expected exact delta=0 (zero issues/drift) for {summary.source_driver_name}, "
            f"got {comp.issues}"
        )
        assert comp.status.speed_bridge_eligible is True
        assert comp.updated_summary.covered_row_fingerprint is not None

        assert summary.resolved_identity is not None
        sc = build_driver_scorecard(
            summary.resolved_identity,
            window=FIXTURE_WINDOW,
            shifts=shift_dtos,
            driver_summary=comp.updated_summary,
            is_active_roster=(
                summary.resolved_identity.kind is DriverIdentityKind.SCHEDULER
            ),
            as_of_date=date(2026, 12, 22),
        )
        assert sc.safety.provenance is SpeedingProvenance.EXACT_SHIFT
        driver_scorecards.append(sc)

    # 8. Reconcile CSV 3 hub summaries: 14/14 computable metrics VALIDATED with delta=0.
    hub_comp = compare_hub_summaries(
        bundle.hub_summaries,
        shift_dtos,
        window=FIXTURE_WINDOW,
        filename="hub.csv",
    )
    assert hub_comp.issues == (), (
        f"Expected zero CSV 3 issues/drift, got {hub_comp.issues}"
    )
    validated_hub_rows = [
        r
        for r in hub_comp.hub_summaries
        if r.validation_result is SummaryValidationResult.VALIDATED
    ]
    unvalidated_hub_rows = [
        r
        for r in hub_comp.hub_summaries
        if r.validation_result is SummaryValidationResult.UNVALIDATED
    ]
    assert len(validated_hub_rows) == 14
    assert len(unvalidated_hub_rows) == 1
    assert unvalidated_hub_rows[0].metric_name == "Drivers assigned to fixture tag"
    for row in validated_hub_rows:
        assert row.validation_delta == Decimal(0), (
            f"Expected delta=0 for CSV 3 metric {row.metric_name!r}, got {row.validation_delta}"
        )

    # 9. Zero address canary leakage across ALL parsed and computed outputs!
    _assert_no_canaries(
        bundle,
        shift_dtos,
        bound_summaries,
        overview,
        hub_comp,
        driver_scorecards,
    )


def test_csv2_alone_matches_full_three_csv_totals_and_summary_only_produces_no_shifts() -> (
    None
):
    """CSV 2 alone produces identical authoritative totals; CSV 1/3 alone cannot fabricate shifts."""
    shifts_bytes = SHIFTS_CSV.read_bytes()
    drivers_bytes = DRIVERS_CSV.read_bytes()
    hub_bytes = HUB_CSV.read_bytes()

    bundle_c2, shifts_c2, resolved_c2, _, _ = _parse_classify_and_materialize_shifts(
        [RawCsvUpload("shifts_only.csv", shifts_bytes)],
        archive_d18_decision=True,
    )
    assert not bundle_c2.has_red_issues
    assert len(bundle_c2.yellow_issues) == 0
    assert bundle_c2.file_kinds_present == (CsvFileKind.SHIFT_RECORDS,)
    assert len(shifts_c2) == 104
    assert len(resolved_c2) == 18

    prod_c2 = reduce_productivity(shifts_c2, window=FIXTURE_WINDOW)
    safety_c2 = resolve_hub_speeding(shifts_c2, window=FIXTURE_WINDOW)

    assert prod_c2.total_shifts == 104
    assert prod_c2.raw_total_driving_seconds == 2_272_200
    assert prod_c2.raw_avg_driving_seconds is not None
    assert format_seconds_hm(prod_c2.raw_avg_driving_seconds) == "06:04"
    assert prod_c2.duty_eligible_n == 99
    assert prod_c2.avg_on_duty_seconds is not None
    assert format_seconds_hm(prod_c2.avg_on_duty_seconds) == "07:09"
    assert prod_c2.break_n == 104
    assert prod_c2.avg_break_seconds is not None
    assert format_seconds_hm(prod_c2.avg_break_seconds) == "01:04"
    assert (
        prod_c2.shifts_gte_6h,
        prod_c2.shifts_gte_6h30_fixed,
        prod_c2.shifts_gte_7h,
        prod_c2.shifts_lt_6h,
        prod_c2.shifts_lt_4h,
    ) == (80, 51, 10, 24, 9)
    assert safety_c2.provenance is SpeedingProvenance.EXACT_SHIFT
    assert safety_c2.total_speeding_seconds == 8_880
    assert safety_c2.total_speed_tracked_seconds == 2_205_660
    assert safety_c2.pooled_speeding_pct is not None
    assert f"{round_half_up_pct(safety_c2.pooled_speeding_pct, 2):.2f}%" == "0.40%"

    _assert_no_canaries(bundle_c2, shifts_c2, prod_c2, safety_c2)

    # Summary-only upload (CSV 1 + CSV 3 without CSV 2) must NEVER fabricate shift activity.
    summary_only_bundle, summary_only_shifts, _, _, _ = (
        _parse_classify_and_materialize_shifts(
            [
                RawCsvUpload("drivers.csv", drivers_bytes),
                RawCsvUpload("hub.csv", hub_bytes),
            ],
            archive_d18_decision=True,
        )
    )
    assert not summary_only_bundle.has_red_issues
    assert len(summary_only_shifts) == 0
    assert (
        reduce_productivity(summary_only_shifts, window=FIXTURE_WINDOW).total_shifts
        == 0
    )


def test_stripped_speed_tracked_column_csv1_bridge_and_invalidation() -> None:
    """Stripping optional speed-tracked column activates CSV 1 bridge on exact window and
    invalidates to UNAVAILABLE on altered summary, shifted window, or dropped shift while
    leaving all raw totals unchanged."""
    drivers_bytes = DRIVERS_CSV.read_bytes()
    shifts_bytes = SHIFTS_CSV.read_bytes()
    stripped_shifts_bytes = _strip_column_from_csv_bytes(
        shifts_bytes, "Speed-tracked driving duration (HH:MM)"
    )

    bundle, shift_dtos, _, _, bound_summaries = _parse_classify_and_materialize_shifts(
        [
            RawCsvUpload("drivers.csv", drivers_bytes),
            RawCsvUpload("shifts_no_tracked.csv", stripped_shifts_bytes),
        ],
        archive_d18_decision=True,
    )

    # Missing speed-tracked denominator raises YELLOW issues even when CSV 1 bridge works!
    assert not bundle.has_red_issues
    assert len(bundle.yellow_issues) == 106
    assert all(
        i.code == "MISSING_SPEED_TRACKED_DENOMINATOR" for i in bundle.yellow_issues
    )
    assert len(shift_dtos) == 104
    assert all(s.speed_tracked_seconds is None for s in shift_dtos)
    assert all(
        ShiftQualityCode.MISSING_SPEED_TRACKED_DENOMINATOR in s.quality_codes
        for s in shift_dtos
    )

    # Raw productivity totals & speeding duration remain completely unchanged!
    prod = reduce_productivity(shift_dtos, window=FIXTURE_WINDOW)
    assert prod.total_shifts == 104
    assert prod.raw_total_driving_seconds == 2_272_200
    assert prod.duty_eligible_n == 99
    assert prod.total_on_duty_seconds == 2_548_260
    assert prod.total_break_seconds == 399_360
    assert (
        prod.shifts_gte_6h,
        prod.shifts_gte_6h30_fixed,
        prod.shifts_gte_7h,
        prod.shifts_lt_6h,
        prod.shifts_lt_4h,
    ) == (80, 51, 10, 24, 9)

    # Hub-level speed NEVER averages CSV 1 summaries -> UNAVAILABLE, speeding_seconds intact.
    hub_safety = resolve_hub_speeding(shift_dtos, window=FIXTURE_WINDOW)
    assert hub_safety.provenance is SpeedingProvenance.UNAVAILABLE
    assert hub_safety.pooled_speeding_pct is None
    assert hub_safety.total_speeding_seconds == 8_880

    # (a) Exact reconciled Dec 9-22 window -> VALIDATED_CSV1_BRIDGE for all 18/18 drivers!
    active_summaries = [s for s in bound_summaries if s.resolved_identity is not None]
    assert len(active_summaries) == 18
    validated_by_id: dict[str, SamsaraDriverSummaryDTO] = {}

    for summary in active_summaries:
        comp = compare_driver_summary(
            summary, shift_dtos, window=FIXTURE_WINDOW, filename="drivers.csv"
        )
        assert comp.status.validation_result is SummaryValidationResult.VALIDATED
        assert comp.status.speed_bridge_eligible is True
        assert comp.issues == ()
        validated_summary = comp.updated_summary
        assert validated_summary.external_samsara_id is not None
        validated_by_id[validated_summary.external_samsara_id] = validated_summary

        assert validated_summary.resolved_identity is not None
        d_key = validated_summary.resolved_identity.canonical_key
        d_shifts = tuple(
            s for s in shift_dtos if s.driver_identity.canonical_key == d_key
        )
        safety = resolve_driver_speeding(
            d_shifts, window=FIXTURE_WINDOW, driver_summary=validated_summary
        )
        assert safety.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE
        assert safety.source_batch_id == 1
        assert safety.pooled_speeding_pct == pytest.approx(
            float(validated_summary.pooled_speeding_pct or Decimal(0)), abs=1e-12
        )
        assert (
            format_speeding_provenance_label(safety)
            == "Validated Summary (CSV 1) (Batch #1)"
        )

    # Pick D01 as our focus driver for the three bridge-invalidation proofs.
    d01_summary = validated_by_id["D01"]
    assert d01_summary.resolved_identity is not None
    d01_key = d01_summary.resolved_identity.canonical_key
    d01_shifts = tuple(
        s for s in shift_dtos if s.driver_identity.canonical_key == d01_key
    )
    d01_baseline_prod = reduce_productivity(d01_shifts, window=FIXTURE_WINDOW)
    d01_baseline_speeding_s = sum(s.speeding_seconds for s in d01_shifts)

    # (b.1) Altering ONE summary value in CSV 1 (D01 total drive 36:28 -> 36:35, +7 min)
    #       -> MISMATCHED (YELLOW), bridge UNAVAILABLE, raw totals unchanged!
    altered_drivers_bytes = _mutate_csv1_cell(
        drivers_bytes,
        samsara_driver_id="D01",
        column_name="Total drive time (HH:MM)",
        new_value="36:35",
    )
    _, altered_shifts, _, _, altered_summaries = _parse_classify_and_materialize_shifts(
        [
            RawCsvUpload("drivers_altered.csv", altered_drivers_bytes),
            RawCsvUpload("shifts_no_tracked.csv", stripped_shifts_bytes),
        ],
        archive_d18_decision=True,
    )
    d01_altered_summary = next(
        s for s in altered_summaries if s.external_samsara_id == "D01"
    )
    d01_altered_comp = compare_driver_summary(
        d01_altered_summary,
        altered_shifts,
        window=FIXTURE_WINDOW,
        filename="drivers_altered.csv",
    )
    assert (
        d01_altered_comp.status.validation_result is SummaryValidationResult.MISMATCHED
    )
    assert d01_altered_comp.status.speed_bridge_eligible is False
    assert any(
        i.severity is PreviewSeverity.YELLOW and i.field_name == "total_drive_time"
        for i in d01_altered_comp.issues
    )
    d01_altered_shifts = tuple(
        s for s in altered_shifts if s.driver_identity.canonical_key == d01_key
    )
    d01_altered_safety = resolve_driver_speeding(
        d01_altered_shifts,
        window=FIXTURE_WINDOW,
        driver_summary=d01_altered_comp.updated_summary,
    )
    assert d01_altered_safety.provenance is SpeedingProvenance.UNAVAILABLE
    assert d01_altered_safety.pooled_speeding_pct is None
    assert d01_altered_safety.total_speeding_seconds == d01_baseline_speeding_s
    assert (
        reduce_productivity(d01_altered_shifts, window=FIXTURE_WINDOW)
        == d01_baseline_prod
    )

    # (b.2) Shifting dates (window shifted by +1 day: Dec 10-23 PT)
    #       -> bridge UNAVAILABLE while raw totals on Dec 9-22 remain unchanged!
    shifted_window = DateWindow(
        start_date=date(2026, 12, 10), end_date=date(2026, 12, 23)
    )
    shifted_comp = compare_driver_summary(
        d01_summary, shift_dtos, window=shifted_window, filename="drivers.csv"
    )
    assert shifted_comp.status.validation_result is SummaryValidationResult.MISMATCHED
    assert any(i.code == "summary_window_mismatch" for i in shifted_comp.issues)
    shifted_safety = resolve_driver_speeding(
        d01_shifts, window=shifted_window, driver_summary=d01_summary
    )
    assert shifted_safety.provenance is SpeedingProvenance.UNAVAILABLE
    assert shifted_safety.pooled_speeding_pct is None
    # Passing a summary with shifted reporting_window against the original Dec 9-22 shifts also invalidates!
    shifted_summary = replace(d01_summary, reporting_window=shifted_window)
    safety_mismatched_summary_window = resolve_driver_speeding(
        d01_shifts, window=FIXTURE_WINDOW, driver_summary=shifted_summary
    )
    assert safety_mismatched_summary_window.provenance is SpeedingProvenance.UNAVAILABLE
    assert safety_mismatched_summary_window.pooled_speeding_pct is None
    assert (
        safety_mismatched_summary_window.total_speeding_seconds
        == d01_baseline_speeding_s
    )
    assert reduce_productivity(d01_shifts, window=FIXTURE_WINDOW) == d01_baseline_prod

    # (b.3) Dropping a single shift from D01 invalidates bridge -> UNAVAILABLE!
    d01_dropped_shifts = d01_shifts[:-1]
    assert len(d01_dropped_shifts) == len(d01_shifts) - 1
    dropped_safety = resolve_driver_speeding(
        d01_dropped_shifts, window=FIXTURE_WINDOW, driver_summary=d01_summary
    )
    assert dropped_safety.provenance is SpeedingProvenance.UNAVAILABLE
    assert dropped_safety.pooled_speeding_pct is None
    assert dropped_safety.total_speeding_seconds == sum(
        s.speeding_seconds for s in d01_dropped_shifts
    )
    dropped_comp = compare_driver_summary(
        d01_summary, d01_dropped_shifts, window=FIXTURE_WINDOW, filename="drivers.csv"
    )
    assert dropped_comp.status.validation_result is SummaryValidationResult.MISMATCHED
    assert dropped_comp.status.speed_bridge_eligible is False

    _assert_no_canaries(bundle, shift_dtos, bound_summaries, altered_shifts)
