"""Tests for server-side interactive schedule board services (`src/board_actions.py`)."""

from __future__ import annotations

import ast
import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, AuthorizationError
from src.auth_store import (
    ensure_app_passcode_seeded,
    reset_driver_pin,
    rotate_app_passcode,
    set_driver_pin_if_unset,
)
from src.board_actions import (
    BOARD_MODES,
    build_board_payload,
    build_board_payload_verified,
)
from src.database import DriverProfileORM
from src.default_data import (
    build_control_panel_baseline_result,
    get_default_drivers,
    get_default_fleet,
)
from src.models import (
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    _format_called_out_cell,
)
from src.serialization import _rebuild_assignments_and_lookups_from_grid

_UNAUTH_CTX = AuthContext.unauthenticated()
_DRV_UNVERIFIED_CTX = AuthContext.driver(passcode_version=1)
_DRV_ALEX_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_DRV_TAYLOR_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Taylor",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_MGR_CTX = AuthContext.manager("fleet.manager@example.com")


def _make_board_fixture(
    *,
    week1_start: date = date(2026, 10, 25),
    freeze_before_day_idx: int = 2,
    two_crew_van: str = "102",
    grounded_van: str = "106",
    grounded_from: int = 4,
) -> ScheduleResult:
    fleet = get_default_fleet()
    for v in fleet:
        if v.vehicle_id == two_crew_van:
            v.crew_size = 2
        if v.vehicle_id == grounded_van:
            v.status = "Grounded"
            v.grounded_from_day_idx = grounded_from

    drivers = get_default_drivers()
    # Mark Alex as 2-person qualified with specific PTO and private manager notes
    for d in drivers:
        if d.name == "Alex":
            d.two_person_qualified = True
            d.unavailable_days = [5]
            d.custom_notes = "INTERNAL MANAGER NOTE: do not expose to drivers"
        elif d.name == "Taylor":
            d.two_person_qualified = False
            d.unavailable_days = [6]
            d.custom_notes = "SECRET TAYLOR HR NOTE"

    # Append a removed/inactive former driver preserved on the schedule
    former_driver = DriverProfile(
        name="FormerPat",
        shift_type="Morning",
        status="Inactive",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        custom_notes="Former Roster Driver (Preserved on Schedule)",
    )
    drivers.append(former_driver)

    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig(week1_start=week1_start)
    config = SolverConfig(freeze_before_day_idx=freeze_before_day_idx)
    res = build_control_panel_baseline_result(
        fleet, drivers, sys_params, cycle_dates, config
    )

    grid = dict(res.grid_lookup)
    # Day 3 Van 104 Morning -> CALLED OUT: Alex
    grid[(3, "104", "Morning")] = _format_called_out_cell("Alex")
    # Day 3 Van 103 Morning -> OPEN
    grid[(3, "103", "Morning")] = OPEN_SHIFT_LABEL
    # Day 3 Van 102 Morning (2-crew): Seat 1 = Taylor, Seat 2 = OPEN
    grid[(3, two_crew_van, "Morning")] = "Taylor"
    grid[(3, two_crew_van, f"Morning{SEAT_2_SUFFIX}")] = OPEN_SHIFT_LABEL
    # Day 1 (frozen) Van 103 Morning -> OPEN (frozen, so non-tappable / non-editable)
    grid[(1, "103", "Morning")] = OPEN_SHIFT_LABEL

    assignments, clean_grid, driver_lookup = _rebuild_assignments_and_lookups_from_grid(
        grid, fleet, drivers, cycle_dates
    )
    res.assignments = assignments
    res.grid_lookup = clean_grid
    res.driver_lookup = driver_lookup
    return res


def _find_seat(
    payload: dict,
    *,
    day_idx: int,
    shift: str,
    vehicle_id: str,
    seat_idx: int = 1,
) -> dict:
    for row in payload["rows"]:
        if row["dayIdx"] == day_idx and row["shift"] == shift:
            for cell in row["cells"]:
                if cell["vehicleId"] == vehicle_id:
                    for seat in cell["seats"]:
                        if seat["seatIdx"] == seat_idx:
                            return seat
    raise AssertionError(
        f"Seat not found: day_idx={day_idx}, shift={shift}, vehicle_id={vehicle_id}, seat_idx={seat_idx}"
    )


def test_board_actions_has_zero_streamlit_imports() -> None:
    """Invariant: `src/board_actions.py` must be pure Python with zero `streamlit` imports."""
    src_path = Path(__file__).resolve().parent.parent / "src" / "board_actions.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("streamlit"), (
                    f"Forbidden import: {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("streamlit"), f"Forbidden import from: {mod}"


def test_build_board_payload_denies_unauthenticated_and_stale_passcode() -> None:
    """RBAC: Unauthenticated callers and stale passcode_version sessions are rejected."""
    res = _make_board_fixture()

    with pytest.raises(AuthorizationError):
        build_board_payload(res, auth_context=_UNAUTH_CTX, board_mode="read_only")

    with pytest.raises(AuthorizationError):
        build_board_payload(res, auth_context=None, board_mode="read_only")

    with pytest.raises(AuthorizationError):
        build_board_payload(
            res,
            auth_context=_DRV_ALEX_CTX,
            board_mode="driver_pickup",
            current_passcode_version=2,
        )


def test_build_board_payload_denies_driver_requesting_manager_edit() -> None:
    """RBAC: Drivers cannot escalate to `manager_edit` board payloads."""
    res = _make_board_fixture()

    with pytest.raises(AuthorizationError):
        build_board_payload(res, auth_context=_DRV_ALEX_CTX, board_mode="manager_edit")

    with pytest.raises(AuthorizationError):
        build_board_payload(
            res, auth_context=_DRV_UNVERIFIED_CTX, board_mode="manager_edit"
        )


def test_build_board_payload_driver_redacts_callouts_inactive_roster_and_notes() -> (
    None
):
    """D-003: Driver payload masks other drivers' call-outs, omits inactive drivers & manager notes."""
    res = _make_board_fixture()

    # Taylor (PIN-verified) should NOT see Alex's call-out name, FormerPat, or manager notes
    payload = build_board_payload(
        res,
        auth_context=_DRV_TAYLOR_CTX,
        board_mode="driver_pickup",
        today=date(2026, 10, 27),
    )

    assert payload["boardMode"] == "driver_pickup"
    assert set(BOARD_MODES) == {"read_only", "driver_pickup", "manager_edit"}

    # Check JSON serialization safety and leak-freeness
    serialized = json.dumps(payload)
    assert "INTERNAL MANAGER NOTE" not in serialized
    assert "SECRET TAYLOR HR NOTE" not in serialized
    assert "FormerPat" not in serialized

    # Day 3 Van 104 Morning is CALLED OUT: Alex -> masked for Taylor and NEVER tappable (D-009)
    co_seat = _find_seat(payload, day_idx=3, shift="Morning", vehicle_id="104")
    assert co_seat["status"] == "called_out"
    assert co_seat["calledOutDriver"] is None
    assert co_seat["displayLabel"] == "🚨 CALLED OUT"
    assert "Alex" not in co_seat["displayLabel"]
    assert co_seat["isTappable"] is False
    assert co_seat["isDraggable"] is False
    assert co_seat["isDropTarget"] is False

    # Day 3 Van 103 Morning is OPEN -> tappable for Driver in driver_pickup mode
    open_seat = _find_seat(payload, day_idx=3, shift="Morning", vehicle_id="103")
    assert open_seat["status"] == "open"
    assert open_seat["displayLabel"] == "★ OPEN SHIFT"
    assert open_seat["isTappable"] is True
    assert open_seat["isDraggable"] is False

    # Day 3 Van 102 Morning Seat 2 is OPEN SEAT -> tappable
    open_seat2 = _find_seat(
        payload, day_idx=3, shift="Morning", vehicle_id="102", seat_idx=2
    )
    assert open_seat2["status"] == "open"
    assert open_seat2["displayLabel"] == "★ OPEN SEAT"
    assert open_seat2["isTappable"] is True

    # Day 1 (frozen) Van 103 Morning is OPEN -> frozen, so NOT tappable
    frozen_open = _find_seat(payload, day_idx=1, shift="Morning", vehicle_id="103")
    assert frozen_open["isTappable"] is False

    # Driver roster list contains only active drivers, with no PTO/unavailableDays or customNotes
    driver_names = {d["name"] for d in payload["drivers"]}
    assert "FormerPat" not in driver_names
    assert "Alex" in driver_names
    for d_entry in payload["drivers"]:
        assert d_entry["isActive"] is True
        assert "customNotes" not in d_entry
        assert "unavailableDays" not in d_entry


def test_build_board_payload_pin_verified_driver_sees_own_callout_only() -> None:
    """D-003: PIN-verified Alex sees own call-out attribution while still non-tappable."""
    res = _make_board_fixture()

    payload = build_board_payload(
        res,
        auth_context=_DRV_ALEX_CTX,
        board_mode="driver_pickup",
    )
    co_seat = _find_seat(payload, day_idx=3, shift="Morning", vehicle_id="104")
    assert co_seat["status"] == "called_out"
    assert co_seat["calledOutDriver"] == "Alex"
    assert "Alex" in co_seat["displayLabel"]
    assert co_seat["isTappable"] is False


def test_build_board_payload_manager_edit_includes_guardrail_hints_and_callout_backfill_target() -> (
    None
):
    """Manager payload exposes full call-out attribution, preserved roster, guardrail hints, and D-010 flags."""
    res = _make_board_fixture()

    payload = build_board_payload(
        res,
        auth_context=_MGR_CTX,
        board_mode="manager_edit",
        today=date(2026, 10, 27),
        version_token="2026-10-25T00:00:00+00:00|",
    )

    assert payload["boardMode"] == "manager_edit"
    assert payload["versionToken"] == "2026-10-25T00:00:00+00:00|"
    assert payload["freezeBeforeDayIdx"] == 2
    assert payload["maxConsecutiveDaysLimit"] == 6

    # D-010: CALLED OUT cell is NOT draggable, IS a valid drop target, and shows full attribution
    co_seat = _find_seat(payload, day_idx=3, shift="Morning", vehicle_id="104")
    assert co_seat["status"] == "called_out"
    assert co_seat["calledOutDriver"] == "Alex"
    assert co_seat["displayLabel"] == "🚨 CALLED OUT: Alex"
    assert co_seat["isDraggable"] is False
    assert co_seat["isDropTarget"] is True

    # Non-frozen assigned seat is draggable & drop target
    assigned_seat = _find_seat(
        payload, day_idx=3, shift="Morning", vehicle_id="102", seat_idx=1
    )
    assert assigned_seat["status"] == "assigned"
    assert assigned_seat["driver"] == "Taylor"
    assert assigned_seat["isDraggable"] is True
    assert assigned_seat["isDropTarget"] is True

    # Grounded van on day 5 is neither draggable nor drop target
    grounded_seat = _find_seat(payload, day_idx=5, shift="Morning", vehicle_id="106")
    assert grounded_seat["status"] == "grounded"
    assert grounded_seat["isDraggable"] is False
    assert grounded_seat["isDropTarget"] is False

    # Frozen day 0 is neither draggable nor drop target
    frozen_seat = _find_seat(payload, day_idx=0, shift="Morning", vehicle_id="104")
    assert frozen_seat["isDraggable"] is False
    assert frozen_seat["isDropTarget"] is False

    # Manager roster includes active + preserved drivers with guardrail hints
    by_name = {d["name"]: d for d in payload["drivers"]}
    assert "FormerPat" in by_name
    assert by_name["FormerPat"]["isActive"] is False
    assert by_name["Alex"]["isActive"] is True
    assert by_name["Alex"]["twoPersonQualified"] is True
    assert by_name["Alex"]["unavailableDays"] == [5]
    assert isinstance(by_name["Alex"]["workedDates"], list)
    assert isinstance(by_name["Alex"]["availableWeekdays"], list)


def test_build_board_payload_locks_interactions_on_db_read_error() -> None:
    """Degraded DB mode disables all tap-pickup and drag/drop interactive flags."""
    res = _make_board_fixture()

    drv_payload = build_board_payload(
        res,
        auth_context=_DRV_TAYLOR_CTX,
        board_mode="driver_pickup",
        db_read_error=True,
    )
    open_seat = _find_seat(drv_payload, day_idx=3, shift="Morning", vehicle_id="103")
    assert drv_payload["dbReadError"] is True
    assert open_seat["isTappable"] is False

    mgr_payload = build_board_payload(
        res,
        auth_context=_MGR_CTX,
        board_mode="manager_edit",
        db_read_error=True,
    )
    assigned_seat = _find_seat(
        mgr_payload, day_idx=3, shift="Morning", vehicle_id="102", seat_idx=1
    )
    assert mgr_payload["dbReadError"] is True
    assert assigned_seat["isDraggable"] is False
    assert assigned_seat["isDropTarget"] is False


@pytest.mark.asyncio
async def test_build_board_payload_verified_enforces_db_passcode_and_pin_versions(
    async_db_session: AsyncSession,
) -> None:
    """Async DB verification rejects rotated passcodes and reset driver PINs (fail-closed)."""
    res = _make_board_fixture()
    await ensure_app_passcode_seeded("fleet-pass-1", session=async_db_session)
    async_db_session.add(
        DriverProfileORM(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            roster_order=0,
        )
    )
    await async_db_session.flush()
    pin_status = await set_driver_pin_if_unset("Alex", "4829", session=async_db_session)
    assert pin_status.pin_version == 1

    # Valid driver session succeeds
    ok_payload = await build_board_payload_verified(
        res,
        auth_context=_DRV_ALEX_CTX,
        board_mode="driver_pickup",
        session=async_db_session,
    )
    assert ok_payload["boardMode"] == "driver_pickup"

    # Resetting Alex's PIN invalidates Alex's pin_version=1 session
    await reset_driver_pin(
        "Alex", reset_by="mgr@example.com", new_pin="7391", session=async_db_session
    )
    with pytest.raises(AuthorizationError):
        await build_board_payload_verified(
            res,
            auth_context=_DRV_ALEX_CTX,
            board_mode="driver_pickup",
            session=async_db_session,
        )

    # Rotating the shared passcode invalidates unverified passcode_version=1 driver sessions
    await rotate_app_passcode(
        "fleet-pass-2", updated_by="mgr@example.com", session=async_db_session
    )
    with pytest.raises(AuthorizationError):
        await build_board_payload_verified(
            res,
            auth_context=_DRV_UNVERIFIED_CTX,
            board_mode="read_only",
            session=async_db_session,
        )

    # Manager session remains allowed
    mgr_payload = await build_board_payload_verified(
        res,
        auth_context=_MGR_CTX,
        board_mode="manager_edit",
        session=async_db_session,
    )
    assert mgr_payload["boardMode"] == "manager_edit"
