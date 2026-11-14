"""Test Harness 2A: Guardrails, 2-Person Qualification Alerts & Consecutive Streak Checks."""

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


def test_is_time_off_request_identifies_pto_variants() -> None:
    """Verifies `_is_time_off_request` detects PTO partner tokens and note tags."""
    assert _is_time_off_request(TIME_OFF_PARTNER_KEY, "") is True
    assert _is_time_off_request("PTO", "") is True
    assert _is_time_off_request("Drop Shift", "") is True
    assert _is_time_off_request("OPEN SHIFTS", "Doctor appt [PTO_DAYS:2,3]") is True
    assert _is_time_off_request("OPEN SHIFTS", "[VACATED:4:Morning:731]") is True
    assert _is_time_off_request("Taylor", "Van 731 ⇄ Van 745") is False


def test_is_shift_giveaway_request_identifies_giveaway_variants() -> None:
    """Verifies `_is_shift_giveaway_request` detects 1-way shift giveaway requests and excludes PTO/pickup."""
    giveaway_req = SwapRequestResponse(
        id="SWP-205",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver1Day="Mon 26th (W1)",
        driver1DayIdx=1,
        driver1Shift="Morning",
        driver1Vehicle="731",
        driver2="Taylor",
        driver2Day="Covering Mon 26th (W1)",
        driver2DayIdx=None,
        driver2Shift="Taking Over Shift",
        driver2Vehicle="731",
        openShiftRequestMode="giveaway",
        notes="[GIVEAWAY] Van 731 (Alex) ➔ Covered by Taylor",
        status="Pending",
    )
    assert _is_shift_giveaway_request(giveaway_req) is True


def test_extract_pto_days_and_slots_parses_single_and_multi_day_pto() -> None:
    """Verifies `_extract_pto_days_and_slots` extracts PTO day indices and vacated van/shift pairs."""
    swap_req = SwapRequest(
        id="SWP-201",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver2=TIME_OFF_PARTNER_KEY,
        driver1DayIdx=2,
        driver1Day="Tue 27th (W1)",
        driver1Shift="Morning (Seat 2)",
        driver1Vehicle="730",
        driver2DayIdx=5,
        driver2Day="Fri 30th (W1)",
        driver2Shift="PTO",
        driver2Vehicle="",
        openShiftRequestMode="swap",
        notes="Multi-day PTO [PTO_DAYS:2, 3, 5] [VACATED:2:Morning (Seat 2):730, 5:Morning:731]",
        status="Pending",
    )
    days, vacated = _extract_pto_days_and_slots(swap_req)
    assert days == [2, 3, 5]
    assert vacated[2] == ("Morning (Seat 2)", "730")
    assert vacated[5] == ("Morning", "731")
    assert 3 not in vacated


def test_check_swap_request_qualification_flag_alerts_for_unqualified_2_person_van() -> None:
    """Verifies `_check_swap_request_qualification_flag` flags unqualified drivers entering a 2-person van."""
    res = _make_baseline_block()
    for v in res.fleet:
        v.crew_size = 2 if v.vehicle_id == "730" else 1
    for d in res.driver_profiles:
        d.two_person_qualified = d.name == "Alex"

    blocks_list = [("2026-10-25", "Oct 25 – Nov 7", res, True)]

    # 1. Unqualified driver ("Jordan") picking up an open shift on 2-person Van 730 -> Alert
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
        driver2Vehicle="730",
        openShiftRequestMode="pickup",
        notes="",
        status="Pending",
    )
    alert_pickup = _check_swap_request_qualification_flag(req_unqual_pickup, blocks_list)
    assert alert_pickup is not None
    assert "Jordan is not flagged as 2-Person Qualified for Van 730" in alert_pickup

    # 2. Qualified driver ("Alex") picking up on 2-person Van 730 -> None
    req_qual_pickup = req_unqual_pickup.model_copy(update={"driver1": "Alex"})
    assert _check_swap_request_qualification_flag(req_qual_pickup, blocks_list) is None

    # 3. 2-way swap where qualified Alex trades Van 730 to unqualified Taylor -> Alert for Taylor
    req_trade = SwapRequestResponse(
        id="SWP-302",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver1Day="Mon 26th (W1)",
        driver1DayIdx=1,
        driver1Shift="Morning",
        driver1Vehicle="730",
        driver2="Taylor",
        driver2Day="Tue 27th (W1)",
        driver2DayIdx=2,
        driver2Shift="Morning",
        driver2Vehicle="731",
        openShiftRequestMode="swap",
        notes="",
        status="Pending",
    )
    alert_trade = _check_swap_request_qualification_flag(req_trade, blocks_list)
    assert alert_trade is not None
    assert "Taylor is not flagged as 2-Person Qualified for Van 730" in alert_trade

    # 4. 1-way shift giveaway where qualified Alex gives Van 730 to unqualified Taylor -> Alert for Taylor
    req_giveaway = SwapRequestResponse(
        id="SWP-302G",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver1Day="Mon 26th (W1)",
        driver1DayIdx=1,
        driver1Shift="Morning",
        driver1Vehicle="730",
        driver2="Taylor",
        driver2Day="Covering Mon 26th (W1)",
        driver2DayIdx=None,
        driver2Shift="Taking Over Shift",
        driver2Vehicle="730",
        openShiftRequestMode="giveaway",
        notes="[GIVEAWAY] Van 730 (Alex) ➔ Covered by Taylor",
        status="Pending",
    )
    alert_giveaway = _check_swap_request_qualification_flag(req_giveaway, blocks_list)
    assert alert_giveaway is not None
    assert "Taylor is not flagged as 2-Person Qualified for Van 730" in alert_giveaway


def test_evaluate_and_check_consecutive_streak_guardrail() -> None:
    """Verifies `_evaluate_driver_consecutive_streak` and `_check_swap_request_consecutive_flag` detect >6 day streaks."""
    res = _make_baseline_block()
    # Set Alex working days 0..5 (6 consecutive days) and OFF on days 6..13
    for t in range(14):
        if t < 6:
            res.driver_lookup[("Alex", t)] = ("Morning", "731")
        else:
            res.driver_lookup[("Alex", t)] = ("OFF", "—")

    blocks_list = [("2026-10-25", "Oct 25 – Nov 7", res, True)]

    base_streak, base_over = _evaluate_driver_consecutive_streak("Alex", blocks_list)
    assert base_streak == 6
    assert base_over == []

    # Simulating picking up day 6 creates a 7-day consecutive streak (days 0..6)
    sim_streak, sim_over = _evaluate_driver_consecutive_streak(
        "Alex",
        blocks_list,
        target_block_week_of="2026-10-25",
        extra_work_days_in_target=[6],
    )
    assert sim_streak == 7
    assert len(sim_over) == 1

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
        driver2Vehicle="731",
        openShiftRequestMode="pickup",
        notes="",
        status="Pending",
    )
    flag_msg = _check_swap_request_consecutive_flag(pickup_req, blocks_list)
    assert flag_msg is not None
    assert "Alex: 7d streak" in flag_msg

    # Simulating a 1-way shift giveaway where Taylor gives day 6 to Alex -> flags Alex's 7-day streak
    giveaway_req = SwapRequestResponse(
        id="SWP-304",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Taylor",
        driver1Day="Sat 31st (W1)",
        driver1DayIdx=6,
        driver1Shift="Morning",
        driver1Vehicle="731",
        driver2="Alex",
        driver2Day="Covering Sat 31st (W1)",
        driver2DayIdx=None,
        driver2Shift="Taking Over Shift",
        driver2Vehicle="731",
        openShiftRequestMode="giveaway",
        notes="[GIVEAWAY] Van 731 (Taylor) ➔ Covered by Alex",
        status="Pending",
    )
    giveaway_flag = _check_swap_request_consecutive_flag(giveaway_req, blocks_list)
    assert giveaway_flag is not None
    assert "Alex: 7d streak" in giveaway_flag

