"""Pure cell-by-cell schedule diffing and per-driver shift-count delta calculations.

Zero Streamlit imports — safe to run on background threads, CLI scripts, and headless tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from src.models import (
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    ScheduleResult,
    _extract_called_out_driver,
    _is_called_out_cell,
    _is_open_or_unassigned_cell,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
)

CellDiffKind = Literal[
    "unchanged",
    "added",
    "removed",
    "reassigned",
    "grounded",
    "called_out",
    "opened",
]

DriverDayDiffKind = Literal[
    "unchanged",
    "added",
    "removed",
    "changed_vehicle_or_shift",
    "called_out",
]


@dataclass(slots=True, frozen=True)
class SlotDiff:
    """Comparison of a single `(day_idx, vehicle_id, shift_key)` slot between reference and draft."""

    day_idx: int
    week_num: int
    day_label: str
    iso_date: str
    vehicle_id: str
    shift_key: str
    reference_value: str
    draft_value: str
    kind: CellDiffKind

    @property
    def is_changed(self) -> bool:
        return self.kind != "unchanged"


@dataclass(slots=True, frozen=True)
class DriverShiftDelta:
    """Per-driver shift-count comparison between reference and draft schedules."""

    driver_name: str
    shift_type: str
    reference_shifts: int
    draft_shifts: int
    delta: int


@dataclass(slots=True, frozen=True)
class ScheduleDiffSummary:
    """Aggregate change counts across all compared schedule slots."""

    total_slots: int
    unchanged_count: int
    changed_count: int
    added_count: int
    removed_count: int
    reassigned_count: int
    grounded_count: int
    called_out_count: int
    opened_count: int


@dataclass(slots=True, frozen=True)
class ScheduleDiffReport:
    """Complete diff payload comparing a Draft schedule against a reference Previous/Published schedule."""

    reference_window: str
    draft_window: str
    same_cycle_dates: bool
    slot_diffs: list[SlotDiff]
    changed_slots: list[SlotDiff]
    driver_deltas: list[DriverShiftDelta]
    summary: ScheduleDiffSummary


def _normalize_cell_value(raw_val: str | None) -> tuple[str, str]:
    """
    Normalizes a raw grid cell into `(category, canonical_display)` where `category` is one of:
    `'grounded'`, `'open'`, `'called_out'`, or `'driver'`.
    """
    cleaned = str(raw_val or "").strip()
    if not cleaned:
        return ("open", OPEN_SHIFT_LABEL)
    if cleaned.upper() == "GROUNDED":
        return ("grounded", "GROUNDED")
    if _is_called_out_cell(cleaned):
        co_driver = _extract_called_out_driver(cleaned).strip()
        disp = f"CALLED OUT: {co_driver}" if co_driver else "CALLED OUT"
        return ("called_out", disp)
    if _is_open_or_unassigned_cell(cleaned) or is_synthetic_slot_status(cleaned):
        return ("open", OPEN_SHIFT_LABEL)
    return ("driver", normalize_driver_name(cleaned))


def classify_slot_change(reference_raw: str | None, draft_raw: str | None) -> CellDiffKind:
    """Classifies the transition of a single slot from `reference_raw` to `draft_raw`."""
    ref_cat, ref_disp = _normalize_cell_value(reference_raw)
    draft_cat, draft_disp = _normalize_cell_value(draft_raw)

    if ref_cat == draft_cat and ref_disp.lower() == draft_disp.lower():
        return "unchanged"
    if draft_cat == "called_out":
        return "called_out"
    if draft_cat == "grounded":
        return "grounded"
    if ref_cat == "driver" and draft_cat == "driver":
        return "reassigned"
    if draft_cat == "driver":
        return "added"
    if ref_cat == "driver" and draft_cat == "open":
        return "removed"
    return "opened"


def _resolve_pure_vehicle_crew_size(
    vehicle_id: str,
    draft_result: ScheduleResult,
    reference_result: ScheduleResult,
) -> int:
    """Determines whether a vehicle uses 2-crew Seat 2 in either schedule without reading `st.session_state`."""
    for res in (draft_result, reference_result):
        for v in res.fleet:
            if v.vehicle_id == vehicle_id and int(v.crew_size) == 2:
                return 2
        for _, v_k, s_k in res.grid_lookup:
            if v_k == vehicle_id and SEAT_2_SUFFIX in str(s_k):
                return 2
    return 1


def _resolve_slot_raw_value(
    result: ScheduleResult,
    day_idx: int,
    vehicle_id: str,
    shift_key: str,
) -> str:
    """Reads a slot's effective raw value from `result`, respecting vehicle grounding status."""
    raw = result.grid_lookup.get((day_idx, vehicle_id, shift_key))
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    v_spec = next((v for v in result.fleet if v.vehicle_id == vehicle_id), None)
    if v_spec is not None and not v_spec.is_active_on_day(day_idx):
        return "GROUNDED"
    return OPEN_SHIFT_LABEL


def _count_worked_shifts_by_driver(result: ScheduleResult) -> dict[str, int]:
    """Counts worked shifts per driver in `result`, excluding OFF, OPEN, GROUNDED, and CALLED OUT."""
    num_days = int(result.cycle_dates.cycle_length_days)
    counts: dict[str, int] = {d.name: 0 for d in result.driver_profiles}
    for d in result.driver_profiles:
        counts[d.name] = sum(
            1
            for t in range(num_days)
            if is_worked_driver_lookup_entry(result.driver_lookup.get((d.name, t), ("OFF", "—")))
        )
    return counts


def compute_schedule_diff(
    draft_result: ScheduleResult,
    reference_result: ScheduleResult,
) -> ScheduleDiffReport:
    """
    Computes a pure cell-by-cell comparison and per-driver shift-count delta between
    `draft_result` and `reference_result` (typically the active/published or previous cycle).
    """
    draft_cd = draft_result.cycle_dates
    ref_cd = reference_result.cycle_dates
    num_days = max(int(draft_cd.cycle_length_days), int(ref_cd.cycle_length_days))

    # Preserve draft fleet ordering, then append any vehicle only present in reference
    vehicle_ids: list[str] = []
    seen_vehs: set[str] = set()
    for v in list(draft_result.fleet) + list(reference_result.fleet):
        if v.vehicle_id not in seen_vehs:
            seen_vehs.add(v.vehicle_id)
            vehicle_ids.append(v.vehicle_id)

    crew_by_veh = {
        vid: _resolve_pure_vehicle_crew_size(vid, draft_result, reference_result)
        for vid in vehicle_ids
    }

    draft_labels_by_idx = {idx: (wk, lbl, iso) for idx, wk, lbl, iso in draft_cd.day_labels}
    ref_labels_by_idx = {idx: (wk, lbl, iso) for idx, wk, lbl, iso in ref_cd.day_labels}

    slot_diffs: list[SlotDiff] = []
    counts_by_kind: dict[CellDiffKind, int] = {
        "unchanged": 0,
        "added": 0,
        "removed": 0,
        "reassigned": 0,
        "grounded": 0,
        "called_out": 0,
        "opened": 0,
    }

    for day_idx in range(num_days):
        wk_num, day_lbl, iso_dt = draft_labels_by_idx.get(
            day_idx,
            ref_labels_by_idx.get(day_idx, ((day_idx // 7) + 1, f"Day {day_idx}", "")),
        )
        for shift in ("Morning", "Afternoon"):
            for vid in vehicle_ids:
                shift_keys = (
                    [shift, f"{shift}{SEAT_2_SUFFIX}"] if crew_by_veh[vid] == 2 else [shift]
                )
                for s_key in shift_keys:
                    ref_raw = _resolve_slot_raw_value(reference_result, day_idx, vid, s_key)
                    draft_raw = _resolve_slot_raw_value(draft_result, day_idx, vid, s_key)
                    _, ref_disp = _normalize_cell_value(ref_raw)
                    _, draft_disp = _normalize_cell_value(draft_raw)
                    kind = classify_slot_change(ref_raw, draft_raw)
                    counts_by_kind[kind] += 1
                    slot_diffs.append(
                        SlotDiff(
                            day_idx=day_idx,
                            week_num=wk_num,
                            day_label=day_lbl,
                            iso_date=iso_dt,
                            vehicle_id=vid,
                            shift_key=s_key,
                            reference_value=ref_disp,
                            draft_value=draft_disp,
                            kind=kind,
                        )
                    )

    changed_slots = [sd for sd in slot_diffs if sd.is_changed]

    ref_counts = _count_worked_shifts_by_driver(reference_result)
    draft_counts = _count_worked_shifts_by_driver(draft_result)
    shift_types: dict[str, str] = {}
    for d in reference_result.driver_profiles:
        shift_types[d.name] = d.shift_type
    for d in draft_result.driver_profiles:
        shift_types[d.name] = d.shift_type

    all_driver_names = sorted(set(ref_counts.keys()) | set(draft_counts.keys()))
    driver_deltas = [
        DriverShiftDelta(
            driver_name=name,
            shift_type=shift_types.get(name, "Morning"),
            reference_shifts=ref_counts.get(name, 0),
            draft_shifts=draft_counts.get(name, 0),
            delta=draft_counts.get(name, 0) - ref_counts.get(name, 0),
        )
        for name in all_driver_names
    ]

    summary = ScheduleDiffSummary(
        total_slots=len(slot_diffs),
        unchanged_count=counts_by_kind["unchanged"],
        changed_count=len(changed_slots),
        added_count=counts_by_kind["added"],
        removed_count=counts_by_kind["removed"],
        reassigned_count=counts_by_kind["reassigned"],
        grounded_count=counts_by_kind["grounded"],
        called_out_count=counts_by_kind["called_out"],
        opened_count=counts_by_kind["opened"],
    )

    return ScheduleDiffReport(
        reference_window=ref_cd.window_summary,
        draft_window=draft_cd.window_summary,
        same_cycle_dates=(draft_cd.week1_start == ref_cd.week1_start),
        slot_diffs=slot_diffs,
        changed_slots=changed_slots,
        driver_deltas=driver_deltas,
        summary=summary,
    )


@dataclass(slots=True, frozen=True)
class DriverDayComparison:
    """Single-day side-by-side comparison for one driver between Reference and Draft."""

    day_idx: int
    week_num: int
    day_label: str
    iso_date: str
    reference_shift: str
    reference_vehicle: str
    draft_shift: str
    draft_vehicle: str
    kind: DriverDayDiffKind

    @property
    def is_changed(self) -> bool:
        return self.kind != "unchanged"


@dataclass(slots=True, frozen=True)
class DriverScheduleComparison:
    """Complete day-by-day comparison of one driver across Reference and Draft schedules."""

    driver_name: str
    shift_type: str
    reference_window: str
    draft_window: str
    same_cycle_dates: bool
    reference_shifts: int
    draft_shifts: int
    delta: int
    changed_days_count: int
    days: list[DriverDayComparison]


def _normalize_driver_day_entry(
    raw_entry: tuple[str, str] | None,
) -> tuple[str, str, str]:
    """Normalizes a `(shift, vehicle)` lookup entry into `(category, shift_disp, vehicle_disp)`."""
    if raw_entry is None:
        return ("off", "OFF", "—")
    shift_str = str(raw_entry[0] or "OFF").strip()
    veh_str = str(raw_entry[1] or "—").strip()
    if shift_str.upper().startswith("CALLED OUT"):
        return ("called_out", shift_str, veh_str or "—")
    if is_worked_driver_lookup_entry(shift_str, veh_str):
        return ("worked", shift_str, veh_str)
    return ("off", "OFF", "—")


def _classify_driver_day_change(
    ref_norm: tuple[str, str, str],
    draft_norm: tuple[str, str, str],
) -> DriverDayDiffKind:
    """Classifies a single driver's day-level transition from Reference to Draft."""
    ref_cat, ref_shf, ref_veh = ref_norm
    draft_cat, draft_shf, draft_veh = draft_norm
    if (
        ref_cat == draft_cat
        and ref_shf.lower() == draft_shf.lower()
        and ref_veh.lower() == draft_veh.lower()
    ):
        return "unchanged"
    if draft_cat == "called_out":
        return "called_out"
    if ref_cat == "called_out" and draft_cat == "off":
        return "unchanged"
    if draft_cat == "worked" and ref_cat != "worked":
        return "added"
    if ref_cat == "worked" and draft_cat != "worked":
        return "removed"
    return "changed_vehicle_or_shift"


def compute_driver_schedule_comparison(
    driver_name: str,
    draft_result: ScheduleResult,
    reference_result: ScheduleResult,
) -> DriverScheduleComparison:
    """
    Computes a pure day-by-day comparison for `driver_name` between `reference_result`
    (Previous / Published) and `draft_result`. Zero Streamlit imports.
    """
    canonical_name = normalize_driver_name(str(driver_name or "")).strip()
    draft_cd = draft_result.cycle_dates
    ref_cd = reference_result.cycle_dates
    num_days = max(int(draft_cd.cycle_length_days), int(ref_cd.cycle_length_days))

    shift_type = "Morning"
    for prof in list(reference_result.driver_profiles) + list(draft_result.driver_profiles):
        if prof.name.lower() == canonical_name.lower():
            canonical_name = prof.name
            shift_type = prof.shift_type

    draft_labels_by_idx = {idx: (wk, lbl, iso) for idx, wk, lbl, iso in draft_cd.day_labels}
    ref_labels_by_idx = {idx: (wk, lbl, iso) for idx, wk, lbl, iso in ref_cd.day_labels}

    days: list[DriverDayComparison] = []
    ref_worked = 0
    draft_worked = 0

    for day_idx in range(num_days):
        wk_num, day_lbl, iso_dt = draft_labels_by_idx.get(
            day_idx,
            ref_labels_by_idx.get(day_idx, ((day_idx // 7) + 1, f"Day {day_idx}", "")),
        )
        ref_norm = _normalize_driver_day_entry(
            reference_result.driver_lookup.get((canonical_name, day_idx))
        )
        draft_norm = _normalize_driver_day_entry(
            draft_result.driver_lookup.get((canonical_name, day_idx))
        )
        if ref_norm[0] == "worked":
            ref_worked += 1
        if draft_norm[0] == "worked":
            draft_worked += 1

        kind = _classify_driver_day_change(ref_norm, draft_norm)
        days.append(
            DriverDayComparison(
                day_idx=day_idx,
                week_num=wk_num,
                day_label=day_lbl,
                iso_date=iso_dt,
                reference_shift=ref_norm[1],
                reference_vehicle=ref_norm[2],
                draft_shift=draft_norm[1],
                draft_vehicle=draft_norm[2],
                kind=kind,
            )
        )

    changed_days = sum(1 for d in days if d.is_changed)
    return DriverScheduleComparison(
        driver_name=canonical_name,
        shift_type=shift_type,
        reference_window=ref_cd.window_summary,
        draft_window=draft_cd.window_summary,
        same_cycle_dates=(draft_cd.week1_start == ref_cd.week1_start),
        reference_shifts=ref_worked,
        draft_shifts=draft_worked,
        delta=draft_worked - ref_worked,
        changed_days_count=changed_days,
        days=days,
    )
