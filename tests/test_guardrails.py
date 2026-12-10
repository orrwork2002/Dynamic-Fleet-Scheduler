"""Test Harness 2A: Guardrails, Structured PTO Metadata, Called-Out Streak Exclusions & Block Isolation."""

from __future__ import annotations

from copy import deepcopy
from datetime import date

from src.database import SwapRequest
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.guardrails import (
    _check_swap_request_consecutive_flag,
    _check_swap_request_qualification_flag,
    _evaluate_driver_consecutive_streak,
    _extract_pto_days_and_slots,
    _is_shift_giveaway_request,
    _is_time_off_request,
)
from src.models import (
    OPEN_SHIFTS_KEY,
    TIME_OFF_PARTNER_KEY,
    CycleDateConfig,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
)
from src.swap_routes import SwapRequestResponse


def _make_baseline_block(week_start: date = date(2026, 10, 25)) -> ScheduleResult:
    fleet = deepcopy(get_default_fleet())
    drivers = deepcopy(get_default_drivers())
    return build_control_panel_baseline_result(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=week_start),
        config=SolverConfig(),
    )


def test_is_time_off_request_uses_structured_metadata_and_ignores_note_tags() -> None:
    """Verifies `_is_time_off_request` honors structured fields and is immune to `[PTO_DAYS:]`/`[VACATED:]` note injection."""
    assert _is_time_off_request(TIME_OFF_PARTNER_KEY, "") is True
    assert _is_time_off_request("PTO", "") is True
    assert _is_time_off_request("Drop Shift", "") is True
    assert _is_time_off_request("Taylor", "Van 102 ⇄ Van 103") is False

    # Note-tag injection MUST NOT reclassify an open-shift or regular swap into PTO
    assert _is_time_off_request("OPEN SHIFTS", "Doctor appt [PTO_DAYS:2,3]") is False
    assert _is_time_off_request("Taylor", "[VACATED:4:Morning:102]") is False

    structured_pto = SwapRequest(
        id="SWP-200",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver2=TIME_OFF_PARTNER_KEY,
        request_kind="time_off",
        pto_day_indices=[2, 3],
        vacated_slots=[],
        notes="Regular doctor visit",
        status="Pending",
    )
    assert _is_time_off_request(structured_pto) is True

    injected_swap = SwapRequest(
        id="SWP-200B",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver2="Taylor",
        request_kind="swap",
        notes="[PTO_DAYS:2,3] [VACATED:2:Morning:102] [GIVEAWAY]",
        status="Pending",
    )
    assert _is_time_off_request(injected_swap) is False
    assert _is_shift_giveaway_request(injected_swap) is False


def test_is_shift_giveaway_request_identifies_giveaway_and_ignores_note_injection() -> None:
    """Verifies `_is_shift_giveaway_request` uses structured `requestKind`/`openShiftRequestMode` and ignores `[GIVEAWAY]` in notes."""
    giveaway_req = SwapRequestResponse(
        id="SWP-205",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver1Day="Mon 26th (W1)",
        driver1DayIdx=1,
        driver1Shift="Morning",
        driver1Vehicle="102",
        driver2="Taylor",
        driver2Day="Covering Mon 26th (W1)",
        driver2DayIdx=None,
        driver2Shift="Taking Over Shift",
        driver2Vehicle="102",
        openShiftRequestMode="giveaway",
        requestKind="giveaway",
        notes="Shift Giveaway: Alex giving Van 102 to Taylor",
        status="Pending",
    )
    assert _is_shift_giveaway_request(giveaway_req) is True

    # Injected `[GIVEAWAY]` note inside a 2-way swap MUST NOT trigger giveaway classification
    swap_with_injected_note = SwapRequestResponse(
        id="SWP-206",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver1Day="Mon 26th (W1)",
        driver1DayIdx=1,
        driver1Shift="Morning",
        driver1Vehicle="102",
        driver2="Taylor",
        driver2Day="Tue 27th (W1)",
        driver2DayIdx=2,
        driver2Shift="Morning",
        driver2Vehicle="103",
        openShiftRequestMode="swap",
        requestKind="swap",
        notes="[GIVEAWAY] SHIFT GIVEAWAY: trying to hijack mode",
        status="Pending",
    )
    assert _is_shift_giveaway_request(swap_with_injected_note) is False
    assert _is_shift_giveaway_request("Taylor", "[GIVEAWAY]", open_mode="swap") is False


def test_extract_pto_days_and_slots_reads_structured_metadata_and_ignores_notes() -> None:
    """Verifies `_extract_pto_days_and_slots` reads structured JSON columns and rejects note-injected slots."""
    swap_req = SwapRequest(
        id="SWP-201",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver2=TIME_OFF_PARTNER_KEY,
        driver1DayIdx=1,
        driver1Day="Mon 26th (W1), Tue 27th (W1), Fri 30th (W1)",
        driver1Shift="Drop 2 Shift(s) + PTO",
        driver1Vehicle="",
        driver2DayIdx=5,
        driver2Day="Vacate 2 Van(s) to OPEN & Lock PTO",
        driver2Shift="PTO",
        driver2Vehicle="",
        openShiftRequestMode="swap",
        request_kind="time_off",
        pto_day_indices=[1, 2, 5],
        vacated_slots=[
            {"day_idx": 2, "shift": "Morning (Seat 2)", "vehicle": "101"},
            {"day_idx": 5, "shift": "Morning", "vehicle": "102"},
        ],
        # Attempt to inject day 1 (OFF day) and day 9 into notes — MUST be ignored!
        notes="Multi-day PTO [PTO_DAYS:9] [VACATED:1:Morning:103, 9:Afternoon:104]",
        status="Pending",
    )
    days, vacated = _extract_pto_days_and_slots(swap_req)
    assert days == [1, 2, 5]
    assert vacated == {2: ("Morning (Seat 2)", "101"), 5: ("Morning", "102")}
    assert 1 not in vacated
    assert 9 not in days


def test_check_swap_request_qualification_flag_alerts_and_ignores_unknown_week_of() -> None:
    """Verifies `_check_swap_request_qualification_flag` alerts on 2-person vans and never falls back to wrong cycle block."""
    res = _make_baseline_block()
    for v in res.fleet:
        v.crew_size = 2 if v.vehicle_id == "101" else 1
    for d in res.driver_profiles:
        d.two_person_qualified = d.name == "Alex"

    blocks_list = [("2026-10-25", "Oct 25 – Nov 7", res, True)]

    req_unqual_pickup = SwapRequestResponse(
        id="SWP-301",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Jordan",
        driver1Day="Pick Up Only",
        driver1DayIdx=None,
        driver1Shift="Extra Shift Pickup",
        driver1Vehicle="",
        driver2=OPEN_SHIFTS_KEY,
        driver2Day="Mon 26th (W1)",
        driver2DayIdx=1,
        driver2Shift="Morning",
        driver2Vehicle="101",
        openShiftRequestMode="pickup",
        requestKind="pickup",
        notes="",
        status="Pending",
    )
    alert_pickup = _check_swap_request_qualification_flag(req_unqual_pickup, blocks_list)
    assert alert_pickup is not None
    assert "Jordan is not flagged as 2-Person Qualified for Van 101" in alert_pickup

    # Unknown / archived `weekOf` MUST return None instead of falling back to `2026-10-25`
    req_unknown_week = req_unqual_pickup.model_copy(update={"weekOf": "2026-12-06"})
    assert _check_swap_request_qualification_flag(req_unknown_week, blocks_list) is None

    req_qual_pickup = req_unqual_pickup.model_copy(update={"driver1": "Alex"})
    assert _check_swap_request_qualification_flag(req_qual_pickup, blocks_list) is None

    req_trade = SwapRequestResponse(
        id="SWP-302",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver1Day="Mon 26th (W1)",
        driver1DayIdx=1,
        driver1Shift="Morning",
        driver1Vehicle="101",
        driver2="Taylor",
        driver2Day="Tue 27th (W1)",
        driver2DayIdx=2,
        driver2Shift="Morning",
        driver2Vehicle="102",
        openShiftRequestMode="swap",
        requestKind="swap",
        notes="",
        status="Pending",
    )
    alert_trade = _check_swap_request_qualification_flag(req_trade, blocks_list)
    assert alert_trade is not None
    assert "Taylor is not flagged as 2-Person Qualified for Van 101" in alert_trade

    req_giveaway = SwapRequestResponse(
        id="SWP-302G",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver1Day="Mon 26th (W1)",
        driver1DayIdx=1,
        driver1Shift="Morning",
        driver1Vehicle="101",
        driver2="Taylor",
        driver2Day="Covering Mon 26th (W1)",
        driver2DayIdx=None,
        driver2Shift="Taking Over Shift",
        driver2Vehicle="101",
        openShiftRequestMode="giveaway",
        requestKind="giveaway",
        notes="",
        status="Pending",
    )
    alert_giveaway = _check_swap_request_qualification_flag(req_giveaway, blocks_list)
    assert alert_giveaway is not None
    assert "Taylor is not flagged as 2-Person Qualified for Van 101" in alert_giveaway


def test_consecutive_streak_excludes_called_out_entries_and_ignores_unknown_week_of() -> None:
    """Verifies called-out shifts break streaks via `is_worked_driver_lookup_entry()` and unknown `weekOf` returns None."""
    res = _make_baseline_block()
    for t in range(14):
        res.driver_lookup[("Alex", t)] = ("OFF", "—")
    # Days 0..2 worked, day 3 CALLED OUT (parenthesized), days 4..6 worked, day 7 CALLED OUT (colon)
    for t in (0, 1, 2, 4, 5, 6):
        res.driver_lookup[("Alex", t)] = ("Morning", "102")
    res.driver_lookup[("Alex", 3)] = ("CALLED OUT (Morning)", "102")
    res.driver_lookup[("Alex", 7)] = ("CALLED OUT: Alex", "102")

    blocks_list = [("2026-10-25", "Oct 25 – Nov 7", res, True)]

    streak_with_callouts, over_with_callouts = _evaluate_driver_consecutive_streak("Alex", blocks_list)
    assert streak_with_callouts == 3
    assert over_with_callouts == []

    # Now set days 0..5 worked (6d streak) and verify day 6 pickup flags 7d streak on matching weekOf
    for t in range(6):
        res.driver_lookup[("Alex", t)] = ("Morning", "102")
    res.driver_lookup[("Alex", 6)] = ("OFF", "—")

    pickup_req = SwapRequestResponse(
        id="SWP-303",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver1Day="Pick Up Only",
        driver1DayIdx=None,
        driver1Shift="Extra Shift Pickup",
        driver1Vehicle="",
        driver2=OPEN_SHIFTS_KEY,
        driver2Day="Sat 31st (W1)",
        driver2DayIdx=6,
        driver2Shift="Morning",
        driver2Vehicle="102",
        openShiftRequestMode="pickup",
        requestKind="pickup",
        notes="",
        status="Pending",
    )
    flag_msg = _check_swap_request_consecutive_flag(pickup_req, blocks_list)
    assert flag_msg is not None
    assert "Alex: 7d streak" in flag_msg

    # Unknown `weekOf` MUST return None instead of applying day 6 to the 2026-10-25 block
    unknown_week_req = pickup_req.model_copy(update={"weekOf": "2026-12-20"})
    assert _check_swap_request_consecutive_flag(unknown_week_req, blocks_list) is None

    giveaway_req = SwapRequestResponse(
        id="SWP-304",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Taylor",
        driver1Day="Sat 31st (W1)",
        driver1DayIdx=6,
        driver1Shift="Morning",
        driver1Vehicle="102",
        driver2="Alex",
        driver2Day="Covering Sat 31st (W1)",
        driver2DayIdx=None,
        driver2Shift="Taking Over Shift",
        driver2Vehicle="102",
        openShiftRequestMode="giveaway",
        requestKind="giveaway",
        notes="",
        status="Pending",
    )
    giveaway_flag = _check_swap_request_consecutive_flag(giveaway_req, blocks_list)
    assert giveaway_flag is not None
    assert "Alex: 7d streak" in giveaway_flag
