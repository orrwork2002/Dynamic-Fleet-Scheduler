"""Tests for server-side interactive schedule board services (`src/board_actions.py`)."""

from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import AuthContext, AuthorizationError
from src.auth_store import (
    ensure_app_passcode_seeded,
    reset_driver_pin,
    rotate_app_passcode,
    set_driver_pin_if_unset,
)
from src.board_actions import (
    BOARD_EDIT_TARGETS,
    BOARD_MODES,
    BoardConflictError,
    BoardEditAction,
    BoardEditValidationError,
    BoardSlotRef,
    apply_board_edits,
    build_board_payload,
    build_board_payload_verified,
    commit_draft_board_edits_db,
    commit_live_board_edits_db,
    get_draft_schedule_version,
    get_live_schedule_version_token,
    preview_open_shift_pickup,
    submit_open_shift_pickup_db,
)
from src.database import (
    DRAFT_SANDBOX_META_ID,
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    VehicleSpecORM,
)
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
    _is_called_out_label,
)
from src.serialization import (
    _rebuild_assignments_and_lookups_from_grid,
    _serialize_schedule_result,
)
from src.state_persistence import (
    _decode_meta_payload,
    _save_draft_bundle_to_db,
    _save_stacked_blocks_to_db,
)
from src.swap_routes import SwapConflictError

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
    # Clear any baseline Day 3 assignment for Alex so Alex is genuinely called out on Day 3
    for k_slot, occ_val in list(grid.items()):
        if k_slot[0] == 3 and str(occ_val).strip().lower() == "alex":
            grid[k_slot] = OPEN_SHIFT_LABEL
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
    assert payload["editTarget"] is None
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
    assert payload["editTarget"] == "live"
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
        edit_target="draft",
        session=async_db_session,
    )
    assert mgr_payload["boardMode"] == "manager_edit"
    assert mgr_payload["editTarget"] == "draft"


def test_build_board_payload_edit_target_contract_and_non_manager_redaction() -> None:
    """Task 21: editTarget emits 'live' vs 'draft' for manager_edit, None otherwise, and validates values."""
    res = _make_board_fixture()
    assert set(BOARD_EDIT_TARGETS) == {"live", "draft"}

    draft_primary = build_board_payload(
        res,
        auth_context=_MGR_CTX,
        board_mode="manager_edit",
        edit_target="draft",
        is_primary=True,
    )
    assert draft_primary["editTarget"] == "draft"

    live_stacked = build_board_payload(
        res,
        auth_context=_MGR_CTX,
        board_mode="manager_edit",
        edit_target="live",
        is_primary=False,
    )
    assert live_stacked["editTarget"] == "live"

    # Non-manager_edit payloads never expose an editTarget even if passed defensively
    ro_payload = build_board_payload(
        res,
        auth_context=_DRV_TAYLOR_CTX,
        board_mode="driver_pickup",
        edit_target="draft",
    )
    assert ro_payload["editTarget"] is None

    with pytest.raises(ValueError, match="Unsupported edit_target"):
        build_board_payload(
            res,
            auth_context=_MGR_CTX,
            board_mode="manager_edit",
            edit_target="bogus",  # type: ignore[arg-type]
        )


# ==============================================================================
# TASK 3: BATCH EDIT VALIDATOR & ATOMIC DRAFT/LIVE DB COMMITS
# ==============================================================================


async def _seed_primary_schedule_in_db(
    session: AsyncSession,
    res: ScheduleResult,
) -> datetime:
    """Seeds normalized primary schedule tables (`id=1` metadata + `AssignmentRecordORM`) in SQLite."""
    now_utc = datetime.now(UTC)
    sys_orm = SystemConstraintParamsORM.from_domain(res.system_params, row_id=1)
    sys_orm.total_driver_headcount = len(res.driver_profiles)
    sys_orm.morning_drivers_headcount = sum(
        1 for d in res.driver_profiles if d.shift_type == "Morning"
    )
    sys_orm.afternoon_drivers_headcount = sum(
        1 for d in res.driver_profiles if d.shift_type == "Afternoon"
    )
    sys_orm.updated_at = now_utc
    session.add(sys_orm)

    cd_orm = CycleDateConfigORM.from_domain(res.cycle_dates, row_id=1)
    cd_orm.updated_at = now_utc
    session.add(cd_orm)

    cfg_orm = SolverConfigORM.from_domain(res.config, row_id=1)
    cfg_orm.updated_at = now_utc
    session.add(cfg_orm)

    valid_vids = {v.vehicle_id for v in res.fleet}
    for idx, v in enumerate(res.fleet):
        session.add(VehicleSpecORM.from_domain(v, display_order=idx))
    for idx, d in enumerate(res.driver_profiles):
        if d.status.strip().lower() != "active":
            continue
        session.add(
            DriverProfileORM.from_domain(
                d, roster_order=idx, valid_vehicle_ids=valid_vids
            )
        )
    await session.flush()

    for a_rec in res.assignments:
        session.add(AssignmentRecordORM.from_domain(a_rec))

    grid_ser = {f"{k[0]}|{k[1]}|{k[2]}": v for k, v in res.grid_lookup.items()}
    drv_ser = {f"{k[0]}|{k[1]}": [v[0], v[1]] for k, v in res.driver_lookup.items()}
    session.add(
        ActiveScheduleMetadataORM(
            id=PRIMARY_ACTIVE_META_ID,
            status=res.status,
            objective_value=float(res.objective_value),
            solve_time_seconds=float(res.solve_time_seconds),
            grid_lookup_serialized=grid_ser,
            driver_lookup_serialized=drv_ser,
            saved_at=now_utc,
        )
    )
    session.add(
        ActiveScheduleMetadataORM(
            id=EMAIL_SETTINGS_META_ID,
            status="SETTINGS",
            objective_value=0.0,
            solve_time_seconds=0.0,
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "vehicle_crew_sizes": {
                            v.vehicle_id: int(v.crew_size) for v in res.fleet
                        },
                        "driver_two_person_qualified": {
                            d.name: bool(d.two_person_qualified)
                            for d in res.driver_profiles
                        },
                    }
                )
            },
            driver_lookup_serialized={},
            saved_at=now_utc,
        )
    )
    await session.flush()
    return now_utc


def test_apply_board_edits_validates_frozen_grounded_callout_source_and_double_booking() -> (
    None
):
    """Hard blocks reject frozen days, grounded vans, CALLED OUT sources, and same-day double-booking."""
    res = _make_board_fixture()

    # 1. Frozen day edit is rejected
    with pytest.raises(BoardEditValidationError, match="frozen"):
        apply_board_edits(
            res,
            [
                BoardEditAction(
                    kind="assign",
                    target=BoardSlotRef(
                        day_idx=1, vehicle_id="103", shift_key="Morning"
                    ),
                    driver="Alex",
                )
            ],
        )

    # 2. Grounded vehicle cell is rejected
    with pytest.raises(BoardEditValidationError, match="grounded"):
        apply_board_edits(
            res,
            [
                BoardEditAction(
                    kind="assign",
                    target=BoardSlotRef(
                        day_idx=5, vehicle_id="106", shift_key="Morning"
                    ),
                    driver="Alex",
                )
            ],
        )

    # 3. D-010: CALLED OUT cell cannot be dragged as a source
    with pytest.raises(BoardEditValidationError, match="CALLED OUT"):
        apply_board_edits(
            res,
            [
                BoardEditAction(
                    kind="move",
                    source=BoardSlotRef(
                        day_idx=3, vehicle_id="104", shift_key="Morning"
                    ),
                    target=BoardSlotRef(
                        day_idx=3, vehicle_id="103", shift_key="Morning"
                    ),
                )
            ],
        )

    # 4. Same-day double-booking is rejected (Taylor is already on Day 3 Van 102 Morning Seat 1)
    with pytest.raises(BoardEditValidationError, match="already scheduled"):
        apply_board_edits(
            res,
            [
                BoardEditAction(
                    kind="assign",
                    target=BoardSlotRef(
                        day_idx=3, vehicle_id="103", shift_key="Morning"
                    ),
                    driver="Taylor",
                )
            ],
        )


def test_apply_board_edits_backfills_callout_preserving_driver_lookup_and_supports_swap() -> (
    None
):
    """D-010: Moving a driver onto a CALLED OUT cell backfills it, vacates source to OPEN, and preserves Alex's call-out."""
    res = _make_board_fixture()

    # Move Taylor from Day 3 Van 102 Morning Seat 1 onto Day 3 Van 104 Morning (CALLED OUT: Alex)
    applied = apply_board_edits(
        res,
        [
            BoardEditAction(
                kind="move",
                source=BoardSlotRef(day_idx=3, vehicle_id="102", shift_key="Morning"),
                target=BoardSlotRef(day_idx=3, vehicle_id="104", shift_key="Morning"),
            )
        ],
    )

    assert applied.updated_result.grid_lookup[(3, "104", "Morning")] == "Taylor"
    assert applied.updated_result.grid_lookup[(3, "102", "Morning")] == OPEN_SHIFT_LABEL
    # Original driver's CALLED OUT lookup entry stays intact!
    alex_entry = applied.updated_result.driver_lookup.get(("Alex", 3))
    assert alex_entry is not None
    assert _is_called_out_label(alex_entry[0])
    assert "Taylor" in applied.affected_drivers
    assert len(applied.diff_report.changed_slots) == 2

    # Valid kind="swap" exchanges two assigned drivers across active slots
    slot_a = BoardSlotRef(day_idx=3, vehicle_id="102", shift_key="Morning")
    slot_b = BoardSlotRef(day_idx=3, vehicle_id="107", shift_key="Morning")
    other_drv = res.grid_lookup[(3, "107", "Morning")]
    assert other_drv not in ("Taylor", OPEN_SHIFT_LABEL, "GROUNDED")
    swapped = apply_board_edits(
        res,
        [BoardEditAction(kind="swap", source=slot_a, target=slot_b)],
    )
    assert swapped.updated_result.grid_lookup[(3, "102", "Morning")] == other_drv
    assert swapped.updated_result.grid_lookup[(3, "107", "Morning")] == "Taylor"
    assert {"Taylor", other_drv}.issubset(set(swapped.affected_drivers))

    # kind="swap" rejects CALLED OUT on either source or target endpoint
    co_slot = BoardSlotRef(day_idx=3, vehicle_id="104", shift_key="Morning")
    with pytest.raises(BoardEditValidationError, match="CALLED OUT"):
        apply_board_edits(
            res,
            [BoardEditAction(kind="swap", source=co_slot, target=slot_a)],
        )
    with pytest.raises(BoardEditValidationError, match="CALLED OUT"):
        apply_board_edits(
            res,
            [BoardEditAction(kind="swap", source=slot_a, target=co_slot)],
        )


def test_apply_board_edits_rejects_sibling_grounded_seat_and_invalid_assign_drivers() -> (
    None
):
    """Medium #8/#9: Half-day grounded 2-crew sibling seat and invalid/inactive assign drivers are rejected."""
    res = _make_board_fixture()
    # Ground only Seat 1 of 2-crew Van 102 on Day 4 Morning; Seat 2 stays OPEN
    res.grid_lookup[(4, "102", "Morning")] = "GROUNDED"
    res.grid_lookup[(4, "102", f"Morning{SEAT_2_SUFFIX}")] = OPEN_SHIFT_LABEL

    with pytest.raises(BoardEditValidationError, match="grounded"):
        apply_board_edits(
            res,
            [
                BoardEditAction(
                    kind="assign",
                    target=BoardSlotRef(
                        day_idx=4,
                        vehicle_id="102",
                        shift_key=f"Morning{SEAT_2_SUFFIX}",
                    ),
                    driver="Alex",
                )
            ],
        )

    open_slot = BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning")
    for bad_name in ("Alex|Injected", "Alex + Taylor", "FormerPat", "GhostDriver"):
        with pytest.raises(BoardEditValidationError):
            apply_board_edits(
                res,
                [BoardEditAction(kind="assign", target=open_slot, driver=bad_name)],
            )


@pytest.mark.asyncio
async def test_commit_draft_board_edits_rbac_atomic_save_and_conflict(
    async_db_session: AsyncSession,
) -> None:
    """Draft commit enforces Manager RBAC, persists atomically to id=2, and raises BoardConflictError on stale saved_at."""
    res = _make_board_fixture()
    draft_payload = _serialize_schedule_result(res, block_label="Draft Sandbox Cycle")
    await _save_draft_bundle_to_db(
        draft_payload, session=async_db_session, auth_context=_MGR_CTX
    )

    # RBAC: Unauthenticated and Driver denied for draft version & commit
    for denied_ctx in (_UNAUTH_CTX, _DRV_ALEX_CTX):
        with pytest.raises(AuthorizationError):
            await get_draft_schedule_version(
                auth_context=denied_ctx, session=async_db_session
            )
        with pytest.raises(AuthorizationError):
            await commit_draft_board_edits_db(
                [
                    BoardEditAction(
                        kind="open",
                        target=BoardSlotRef(
                            day_idx=3, vehicle_id="102", shift_key="Morning"
                        ),
                    )
                ],
                auth_context=denied_ctx,
                session=async_db_session,
            )

    draft_ver = await get_draft_schedule_version(
        auth_context=_MGR_CTX, session=async_db_session
    )
    assert draft_ver is not None

    # Stale saved_at fails closed with BoardConflictError and zero writes
    stale_ver = draft_ver - timedelta(seconds=60)
    with pytest.raises(BoardConflictError):
        await commit_draft_board_edits_db(
            [
                BoardEditAction(
                    kind="open",
                    target=BoardSlotRef(
                        day_idx=3, vehicle_id="102", shift_key="Morning"
                    ),
                )
            ],
            auth_context=_MGR_CTX,
            expected_saved_at=stale_ver,
            session=async_db_session,
        )

    # Omitting expected_saved_at (None) also fails closed when draft row has a saved_at timestamp
    with pytest.raises(BoardConflictError):
        await commit_draft_board_edits_db(
            [
                BoardEditAction(
                    kind="open",
                    target=BoardSlotRef(
                        day_idx=3, vehicle_id="102", shift_key="Morning"
                    ),
                )
            ],
            auth_context=_MGR_CTX,
            expected_saved_at=None,
            session=async_db_session,
        )

    # Confirm draft row was NOT mutated
    meta_row = await async_db_session.get(
        ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID
    )
    decoded_before = _decode_meta_payload(meta_row)
    assert decoded_before is not None
    assert decoded_before["grid_lookup_serialized"]["3|102|Morning"] == "Taylor"

    # Matching version succeeds and updates id=2
    commit_res = await commit_draft_board_edits_db(
        [
            BoardEditAction(
                kind="move",
                source=BoardSlotRef(day_idx=3, vehicle_id="102", shift_key="Morning"),
                target=BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning"),
            )
        ],
        auth_context=_MGR_CTX,
        expected_saved_at=draft_ver,
        session=async_db_session,
    )
    assert commit_res.updated_result.grid_lookup[(3, "103", "Morning")] == "Taylor"
    assert (
        commit_res.updated_result.grid_lookup[(3, "102", "Morning")] == OPEN_SHIFT_LABEL
    )

    meta_after = await async_db_session.get(
        ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID
    )
    decoded_after = _decode_meta_payload(meta_after)
    assert decoded_after is not None
    assert decoded_after["grid_lookup_serialized"]["3|103|Morning"] == "Taylor"
    assert decoded_after["grid_lookup_serialized"]["3|102|Morning"] == OPEN_SHIFT_LABEL


@pytest.mark.asyncio
async def test_commit_live_board_edits_primary_syncs_assignments_preserves_callout_orm_and_handles_conflict(
    async_db_session: AsyncSession,
) -> None:
    """Live primary commit syncs AssignmentRecordORM + id=1, preserves CallOutRecordORM, and rejects stale tokens."""
    res = _make_board_fixture()
    await _seed_primary_schedule_in_db(async_db_session, res)
    # Seed a CallOutRecordORM for Alex on day 3 to prove backfill preserves the 60-day ledger (D-010)
    co_row = CallOutRecordORM(
        week_of=res.cycle_dates.week1_start.isoformat(),
        day_idx=3,
        day_label="Wed 28th",
        calendar_date="2026-10-28",
        vehicle="104",
        shift="Morning",
        driver="Alex",
        vacated_to_open=False,
        notes="Sick",
    )
    async_db_session.add(co_row)
    await async_db_session.flush()
    co_id = int(co_row.id)

    # RBAC: Unauthenticated & Driver denied for live commit
    for denied_ctx in (_UNAUTH_CTX, _DRV_ALEX_CTX):
        with pytest.raises(AuthorizationError):
            await commit_live_board_edits_db(
                [
                    BoardEditAction(
                        kind="open",
                        target=BoardSlotRef(
                            day_idx=3, vehicle_id="102", shift_key="Morning"
                        ),
                    )
                ],
                auth_context=denied_ctx,
                session=async_db_session,
            )

    token = await get_live_schedule_version_token(
        auth_context=_MGR_CTX, session=async_db_session
    )
    assert token is not None

    # Stale token fails closed with BoardConflictError and zero partial writes
    with pytest.raises(BoardConflictError):
        await commit_live_board_edits_db(
            [
                BoardEditAction(
                    kind="move",
                    source=BoardSlotRef(
                        day_idx=3, vehicle_id="102", shift_key="Morning"
                    ),
                    target=BoardSlotRef(
                        day_idx=3, vehicle_id="104", shift_key="Morning"
                    ),
                )
            ],
            auth_context=_MGR_CTX,
            expected_version_token="2020-01-01T00:00:00+00:00|",
            session=async_db_session,
        )

    # Omitting expected_version_token (None) fails closed when live rows have a version token
    with pytest.raises(BoardConflictError):
        await commit_live_board_edits_db(
            [
                BoardEditAction(
                    kind="move",
                    source=BoardSlotRef(
                        day_idx=3, vehicle_id="102", shift_key="Morning"
                    ),
                    target=BoardSlotRef(
                        day_idx=3, vehicle_id="104", shift_key="Morning"
                    ),
                )
            ],
            auth_context=_MGR_CTX,
            expected_version_token=None,
            session=async_db_session,
        )

    # Valid commit backfills CALLED OUT: Alex with Taylor
    commit_res = await commit_live_board_edits_db(
        [
            BoardEditAction(
                kind="move",
                source=BoardSlotRef(day_idx=3, vehicle_id="102", shift_key="Morning"),
                target=BoardSlotRef(day_idx=3, vehicle_id="104", shift_key="Morning"),
            )
        ],
        auth_context=_MGR_CTX,
        expected_version_token=token,
        session=async_db_session,
    )
    assert commit_res.updated_result.grid_lookup[(3, "104", "Morning")] == "Taylor"
    assert commit_res.version_token != token

    # Verify AssignmentRecordORM and ActiveScheduleMetadataORM(id=1) are strictly synchronized
    assign_rows = (
        (
            await async_db_session.execute(
                select(AssignmentRecordORM).where(
                    AssignmentRecordORM.day_idx == 3,
                    AssignmentRecordORM.shift == "Morning",
                    AssignmentRecordORM.vehicle.in_(("102", "104")),
                )
            )
        )
        .scalars()
        .all()
    )
    by_veh = {row.vehicle: row.driver for row in assign_rows}
    assert by_veh.get("104") == "Taylor"
    assert "102" not in by_veh

    primary_meta = await async_db_session.get(
        ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
    )
    assert primary_meta is not None
    assert primary_meta.grid_lookup_serialized["3|104|Morning"] == "Taylor"
    assert primary_meta.grid_lookup_serialized["3|102|Morning"] == OPEN_SHIFT_LABEL

    # CallOutRecordORM row must still exist untouched
    co_after = await async_db_session.get(CallOutRecordORM, co_id)
    assert co_after is not None
    assert co_after.driver == "Alex"


@pytest.mark.asyncio
async def test_commit_live_board_edits_stacked_block_updates_id3_atomically(
    async_db_session: AsyncSession,
) -> None:
    """Live commit targeting a stacked block updates id=3 cleanly without mutating id=1."""
    primary_res = _make_board_fixture(week1_start=date(2026, 10, 25))
    stacked_res = _make_board_fixture(week1_start=date(2026, 11, 8))
    await _seed_primary_schedule_in_db(async_db_session, primary_res)
    await _save_stacked_blocks_to_db(
        [_serialize_schedule_result(stacked_res, block_label="Cycle 2")],
        session=async_db_session,
        auth_context=_MGR_CTX,
    )

    token = await get_live_schedule_version_token(
        auth_context=_MGR_CTX, session=async_db_session
    )
    assert token is not None

    stacked_id = stacked_res.cycle_dates.week1_start.isoformat()
    commit_res = await commit_live_board_edits_db(
        [
            BoardEditAction(
                kind="move",
                source=BoardSlotRef(day_idx=3, vehicle_id="102", shift_key="Morning"),
                target=BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning"),
            )
        ],
        block_id=stacked_id,
        auth_context=_MGR_CTX,
        expected_version_token=token,
        session=async_db_session,
    )
    assert commit_res.updated_result.grid_lookup[(3, "103", "Morning")] == "Taylor"

    stacked_meta = await async_db_session.get(
        ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID
    )
    decoded = _decode_meta_payload(stacked_meta)
    assert decoded is not None
    assert decoded["blocks"][0]["grid_lookup_serialized"]["3|103|Morning"] == "Taylor"


@pytest.mark.asyncio
async def test_commit_live_primary_preserves_solver_weights_empty_weekdays_and_reconciles_assignments(
    async_db_session: AsyncSession,
) -> None:
    """High #5: Live primary load preserves all 16 SolverConfig fields, empty available_weekdays=[], and AssignmentRecordORM rows."""
    res = _make_board_fixture()
    res.config.weight_2wk_variance = 9999
    res.config.weight_preferred_vehicle = 54321
    res.config.weight_unaffected_vehicle_change = 7777
    for d in res.driver_profiles:
        if d.name == "Alex":
            d.available_weekdays = []

    await _seed_primary_schedule_in_db(async_db_session, res)

    # Simulate primary_meta stored via PAYLOAD_JSON_KEY and missing an AssignmentRecordORM row (Day 4 Van 103 Morning)
    primary_meta = await async_db_session.get(
        ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
    )
    assert primary_meta is not None
    raw_grid = dict(primary_meta.grid_lookup_serialized)
    preserved_driver = raw_grid.get("4|103|Morning")
    assert preserved_driver is not None and preserved_driver != OPEN_SHIFT_LABEL
    raw_grid.pop("4|103|Morning", None)
    primary_meta.grid_lookup_serialized = {PAYLOAD_JSON_KEY: json.dumps(raw_grid)}
    await async_db_session.flush()

    token = await get_live_schedule_version_token(
        auth_context=_MGR_CTX, session=async_db_session
    )
    assert token is not None

    commit_res = await commit_live_board_edits_db(
        [
            BoardEditAction(
                kind="assign",
                target=BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning"),
                driver="Alex",
            )
        ],
        auth_context=_MGR_CTX,
        expected_version_token=token,
        session=async_db_session,
    )

    # All 16 SolverConfig fields (including custom penalty weights) preserved
    assert commit_res.updated_result.config.weight_2wk_variance == 9999
    assert commit_res.updated_result.config.weight_preferred_vehicle == 54321
    assert commit_res.updated_result.config.weight_unaffected_vehicle_change == 7777

    # Empty available_weekdays=[] is preserved (not coerced to 0..6) and triggers Availability Warning
    alex_prof = next(
        d for d in commit_res.updated_result.driver_profiles if d.name == "Alex"
    )
    assert alex_prof.available_weekdays == []
    assert any("Availability Warning" in w for w in commit_res.warnings)

    # Reconciled AssignmentRecordORM row (Day 4 Van 103 Morning) survived the commit!
    assert (
        commit_res.updated_result.grid_lookup[(4, "103", "Morning")] == preserved_driver
    )
    db_row = (
        (
            await async_db_session.execute(
                select(AssignmentRecordORM).where(
                    AssignmentRecordORM.day_idx == 4,
                    AssignmentRecordORM.vehicle == "103",
                    AssignmentRecordORM.shift == "Morning",
                )
            )
        )
        .scalars()
        .first()
    )
    assert db_row is not None
    assert db_row.driver == preserved_driver


@pytest.mark.asyncio
async def test_commit_draft_and_stacked_merge_newly_added_roster_driver_and_fallback_week1_start(
    async_db_session: AsyncSession,
) -> None:
    """High #6: Draft and stacked commits merge newly added active DB roster drivers and match legacy stacked blocks via cycle_dates.week1_start."""
    primary_res = _make_board_fixture(week1_start=date(2026, 10, 25))
    stacked_res = _make_board_fixture(week1_start=date(2026, 11, 8))
    await _seed_primary_schedule_in_db(async_db_session, primary_res)

    # Save draft and legacy stacked block (without top-level block_id) BEFORE adding NewDriver to DB
    draft_payload = _serialize_schedule_result(primary_res, block_label="Draft")
    await _save_draft_bundle_to_db(
        draft_payload, session=async_db_session, auth_context=_MGR_CTX
    )
    legacy_stacked_dict = _serialize_schedule_result(stacked_res, block_label="Cycle 2")
    legacy_stacked_dict.pop("block_id", None)
    await _save_stacked_blocks_to_db(
        [legacy_stacked_dict], session=async_db_session, auth_context=_MGR_CTX
    )

    # Add a brand-new active Afternoon driver with PTO on day 3 to PostgreSQL
    new_driver = DriverProfile(
        name="NewHire",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        available_weekdays=[0, 1, 2, 3, 4],
        unavailable_days=[3],
    )
    async_db_session.add(
        DriverProfileORM.from_domain(
            new_driver,
            roster_order=99,
            valid_vehicle_ids={v.vehicle_id for v in primary_res.fleet},
        )
    )
    await async_db_session.flush()

    # 1. Assign NewHire on draft commit -> merged active profile triggers PTO + Shift Mismatch warnings & stays Active
    draft_ver = await get_draft_schedule_version(
        auth_context=_MGR_CTX, session=async_db_session
    )
    draft_commit = await commit_draft_board_edits_db(
        [
            BoardEditAction(
                kind="assign",
                target=BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning"),
                driver="NewHire",
            )
        ],
        auth_context=_MGR_CTX,
        expected_saved_at=draft_ver,
        session=async_db_session,
    )
    newhire_draft = next(
        d for d in draft_commit.updated_result.driver_profiles if d.name == "NewHire"
    )
    assert newhire_draft.status == "Active"
    assert any("PTO Warning" in w for w in draft_commit.warnings)
    assert any("Shift Mismatch" in w for w in draft_commit.warnings)

    # 2. Assign NewHire on legacy stacked block (matched via cycle_dates.week1_start fallback)
    token = await get_live_schedule_version_token(
        auth_context=_MGR_CTX, session=async_db_session
    )
    stacked_id = stacked_res.cycle_dates.week1_start.isoformat()
    stacked_commit = await commit_live_board_edits_db(
        [
            BoardEditAction(
                kind="assign",
                target=BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning"),
                driver="NewHire",
            )
        ],
        block_id=stacked_id,
        auth_context=_MGR_CTX,
        expected_version_token=token,
        session=async_db_session,
    )
    assert stacked_commit.updated_result.grid_lookup[(3, "103", "Morning")] == "NewHire"
    newhire_stacked = next(
        d for d in stacked_commit.updated_result.driver_profiles if d.name == "NewHire"
    )
    assert newhire_stacked.status == "Active"
    assert any("PTO Warning" in w for w in stacked_commit.warnings)


# ==============================================================================
# TASK 4: DRIVER TAP-TO-PICK-UP PREVIEW & SUBMISSION ORCHESTRATION
# ==============================================================================


def test_preview_open_shift_pickup_rejects_callout_assigned_frozen_and_computes_guardrails() -> (
    None
):
    """D-009: Preview rejects CALLED OUT, assigned, and frozen slots; computes 2-crew/streak/availability badges."""
    res = _make_board_fixture()

    # Unauthenticated denied
    with pytest.raises(AuthorizationError):
        preview_open_shift_pickup(
            res,
            BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning"),
            driver_name="Alex",
            auth_context=_UNAUTH_CTX,
        )

    # CALLED OUT cell rejected (D-009)
    with pytest.raises(BoardEditValidationError, match="CALLED OUT"):
        preview_open_shift_pickup(
            res,
            BoardSlotRef(day_idx=3, vehicle_id="104", shift_key="Morning"),
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
        )

    # Frozen OPEN cell rejected
    with pytest.raises(BoardEditValidationError, match="frozen"):
        preview_open_shift_pickup(
            res,
            BoardSlotRef(day_idx=1, vehicle_id="103", shift_key="Morning"),
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
        )

    # Already assigned cell rejected
    with pytest.raises(BoardEditValidationError, match="no longer open"):
        preview_open_shift_pickup(
            res,
            BoardSlotRef(day_idx=3, vehicle_id="102", shift_key="Morning"),
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
        )

    # Valid OPEN slot for Alex (not working Day 3 because Alex called out)
    preview_ok = preview_open_shift_pickup(
        res,
        BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning"),
        driver_name="Alex",
        auth_context=_DRV_ALEX_CTX,
        today=date(2026, 10, 25),
    )
    assert preview_ok.is_eligible is True
    assert preview_ok.blockers == []
    assert preview_ok.vehicle_id == "103"
    assert preview_ok.shift_key == "Morning"
    assert preview_ok.two_person_qualified is True

    # Taylor is already working Day 3 (Van 102 Morning Seat 1) -> hard blocker + 2-crew warning on Seat 2
    preview_blocked = preview_open_shift_pickup(
        res,
        BoardSlotRef(day_idx=3, vehicle_id="102", shift_key=f"Morning{SEAT_2_SUFFIX}"),
        driver_name="Taylor",
        auth_context=_DRV_TAYLOR_CTX,
        today=date(2026, 10, 25),
    )
    assert preview_blocked.is_eligible is False
    assert any("already scheduled" in b for b in preview_blocked.blockers)
    assert preview_blocked.two_person_qualified is False
    assert any("2-Person" in w for w in preview_blocked.warnings)


def test_preview_open_shift_pickup_enforces_driver_pin_ownership_and_streak_fallback() -> (
    None
):
    """Blocking #1 & Medium #10: Preview denies unverified, cross-driver PTO queries, and stale pin_version; simulates streaks even when all_blocks omits result."""
    res = _make_board_fixture()
    # Make Day 5 Van 103 Morning OPEN (Alex has PTO on Day 5: unavailable_days=[5])
    res.grid_lookup[(5, "103", "Morning")] = OPEN_SHIFT_LABEL
    pto_open_slot = BoardSlotRef(day_idx=5, vehicle_id="103", shift_key="Morning")

    # 1. Unverified passcode-only driver cannot read Alex's PTO / availability
    with pytest.raises(AuthorizationError):
        preview_open_shift_pickup(
            res,
            pto_open_slot,
            driver_name="Alex",
            auth_context=_DRV_UNVERIFIED_CTX,
        )

    # 2. Cross-driver query (PIN-verified Taylor asking about Alex's PTO day) denied
    with pytest.raises(AuthorizationError):
        preview_open_shift_pickup(
            res,
            pto_open_slot,
            driver_name="Alex",
            auth_context=_DRV_TAYLOR_CTX,
        )

    # 3. Stale pin_version denied
    with pytest.raises(AuthorizationError):
        preview_open_shift_pickup(
            res,
            pto_open_slot,
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            current_pin_version=2,
        )

    # 4. Manager allowed (allow_manager=True) and PIN-verified Alex allowed for own preview
    mgr_prev = preview_open_shift_pickup(
        res,
        pto_open_slot,
        driver_name="Alex",
        auth_context=_MGR_CTX,
        today=date(2026, 10, 25),
    )
    assert mgr_prev.is_available_day is False
    assert any("PTO" in w for w in mgr_prev.warnings)

    # 5. Medium #10: Streak simulation still includes `result` when `all_blocks` omits its block_id
    other_block = _make_board_fixture(week1_start=date(2026, 11, 8))
    prev_with_other = preview_open_shift_pickup(
        res,
        BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning"),
        driver_name="Alex",
        auth_context=_DRV_ALEX_CTX,
        all_blocks=[
            (
                other_block.cycle_dates.week1_start.isoformat(),
                "Next Cycle",
                other_block,
                False,
            )
        ],
        today=date(2026, 10, 25),
    )
    assert prev_with_other.projected_streak_days >= 1


@pytest.mark.asyncio
async def test_submit_open_shift_pickup_rbac_pending_submission_and_conflicts(
    async_db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tap-pickup enforces PIN/passcode RBAC + DB versions, submits Pending SwapRequest, and rejects conflicts."""
    from src.database import DatabaseConfigurationError

    async def _fail_if_global_init_db_called(*_a: object, **_kw: object) -> None:
        raise DatabaseConfigurationError(
            "Global init_db must not run for caller-supplied session."
        )

    monkeypatch.setattr("src.swap_routes.init_db", _fail_if_global_init_db_called)
    monkeypatch.setattr("src.board_actions.init_db", _fail_if_global_init_db_called)

    res = _make_board_fixture()
    await _seed_primary_schedule_in_db(async_db_session, res)
    await ensure_app_passcode_seeded("fleet-pass-1", session=async_db_session)
    await set_driver_pin_if_unset("Alex", "4829", session=async_db_session)
    await set_driver_pin_if_unset("Taylor", "7391", session=async_db_session)

    open_slot = BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning")

    # 1. Unauthenticated denied
    with pytest.raises(AuthorizationError):
        await submit_open_shift_pickup_db(
            res,
            open_slot,
            driver_name="Alex",
            auth_context=_UNAUTH_CTX,
            session=async_db_session,
        )

    # 2. Driver without personal PIN denied
    with pytest.raises(AuthorizationError):
        await submit_open_shift_pickup_db(
            res,
            open_slot,
            driver_name="Alex",
            auth_context=_DRV_UNVERIFIED_CTX,
            session=async_db_session,
        )

    # 3. Driver trying to submit as a different driver denied
    with pytest.raises(AuthorizationError):
        await submit_open_shift_pickup_db(
            res,
            open_slot,
            driver_name="Alex",
            auth_context=_DRV_TAYLOR_CTX,
            session=async_db_session,
        )

    # 4. Taylor already working Day 3 -> SwapConflictError
    with pytest.raises(SwapConflictError, match="already scheduled"):
        await submit_open_shift_pickup_db(
            res,
            open_slot,
            driver_name="Taylor",
            auth_context=_DRV_TAYLOR_CTX,
            today=date(2026, 10, 25),
            session=async_db_session,
        )

    # 5. PIN-verified Alex succeeds and creates a Pending pickup SwapRequest
    submit_res = await submit_open_shift_pickup_db(
        res,
        open_slot,
        driver_name="Alex",
        notes="Happy to cover!",
        auth_context=_DRV_ALEX_CTX,
        today=date(2026, 10, 25),
        session=async_db_session,
    )
    assert submit_res.success is True
    assert submit_res.status == "Pending"
    assert submit_res.request.driver1 == "Alex"
    assert submit_res.request.openShiftRequestMode == "pickup"
    assert submit_res.request.driver2Vehicle == "103"
    assert submit_res.request.driver2DayIdx == 3

    # 6. Stale pin_version rejected (fail-closed)
    await reset_driver_pin(
        "Alex", reset_by="mgr@example.com", new_pin="9164", session=async_db_session
    )
    with pytest.raises(AuthorizationError):
        await submit_open_shift_pickup_db(
            res,
            open_slot,
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            today=date(2026, 10, 25),
            session=async_db_session,
        )

    # 7. Dispatch Manager can also submit a Pending pickup on behalf of an eligible driver
    mgr_submit = await submit_open_shift_pickup_db(
        res,
        BoardSlotRef(day_idx=3, vehicle_id="102", shift_key=f"Morning{SEAT_2_SUFFIX}"),
        driver_name="Alex",
        auth_context=_MGR_CTX,
        today=date(2026, 10, 25),
        session=async_db_session,
    )
    assert mgr_submit.success is True
    assert mgr_submit.status == "Pending"


@pytest.mark.asyncio
async def test_submit_open_shift_pickup_checks_db_revocation_before_slot_validation(
    async_db_session: AsyncSession,
) -> None:
    """Blocking #2: Revoked passcode_version or pin_version fails with AuthorizationError even on CALLED OUT or ineligible slots."""
    res = _make_board_fixture()
    await _seed_primary_schedule_in_db(async_db_session, res)
    await ensure_app_passcode_seeded("fleet-pass-1", session=async_db_session)
    await set_driver_pin_if_unset("Alex", "4829", session=async_db_session)
    await set_driver_pin_if_unset("Taylor", "7391", session=async_db_session)

    callout_slot = BoardSlotRef(day_idx=3, vehicle_id="104", shift_key="Morning")
    open_slot = BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning")

    # 1. Reset Taylor's PIN (Taylor is already working Day 3 -> ineligible on open_slot, and callout_slot is CALLED OUT)
    await reset_driver_pin(
        "Taylor", reset_by="mgr@example.com", new_pin="8123", session=async_db_session
    )
    with pytest.raises(AuthorizationError):
        await submit_open_shift_pickup_db(
            res,
            callout_slot,
            driver_name="Taylor",
            auth_context=_DRV_TAYLOR_CTX,
            session=async_db_session,
        )
    with pytest.raises(AuthorizationError):
        await submit_open_shift_pickup_db(
            res,
            open_slot,
            driver_name="Taylor",
            auth_context=_DRV_TAYLOR_CTX,
            session=async_db_session,
        )

    # 2. Rotate shared app passcode -> Alex's passcode_version=1 fails with AuthorizationError even on CALLED OUT slot
    await rotate_app_passcode(
        "fleet-pass-2", updated_by="mgr@example.com", session=async_db_session
    )
    with pytest.raises(AuthorizationError):
        await submit_open_shift_pickup_db(
            res,
            callout_slot,
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            session=async_db_session,
        )


@pytest.mark.asyncio
async def test_submit_open_shift_pickup_rejects_stale_db_toctou_and_duplicate_pending(
    async_db_session: AsyncSession,
) -> None:
    """High #3: Pickup validates against live DB primary/stacked state (preventing TOCTOU) and rejects duplicate Pending pickups."""
    primary_res = _make_board_fixture(week1_start=date(2026, 10, 25))
    stacked_res = _make_board_fixture(week1_start=date(2026, 11, 8))
    await _seed_primary_schedule_in_db(async_db_session, primary_res)
    await _save_stacked_blocks_to_db(
        [_serialize_schedule_result(stacked_res, block_label="Cycle 2")],
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    await ensure_app_passcode_seeded("fleet-pass-1", session=async_db_session)
    await set_driver_pin_if_unset("Alex", "4829", session=async_db_session)

    open_slot = BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning")
    seat2_slot = BoardSlotRef(
        day_idx=3, vehicle_id="102", shift_key=f"Morning{SEAT_2_SUFFIX}"
    )

    # 1. First pickup succeeds; duplicate Pending pickup for the same (weekOf, driver, day, vehicle, shift) fails with SwapConflictError
    first = await submit_open_shift_pickup_db(
        primary_res,
        open_slot,
        driver_name="Alex",
        auth_context=_DRV_ALEX_CTX,
        today=date(2026, 10, 25),
        session=async_db_session,
    )
    assert first.success is True
    with pytest.raises(SwapConflictError, match="pending pickup"):
        await submit_open_shift_pickup_db(
            primary_res,
            open_slot,
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            today=date(2026, 10, 25),
            session=async_db_session,
        )

    # 2. Stale-DB primary TOCTOU: Manager assigns Alex onto Day 3 Van 103 Morning in live DB while Driver holds stale `primary_res`
    token = await get_live_schedule_version_token(
        auth_context=_MGR_CTX, session=async_db_session
    )
    await commit_live_board_edits_db(
        [BoardEditAction(kind="assign", target=open_slot, driver="Alex")],
        auth_context=_MGR_CTX,
        expected_version_token=token,
        session=async_db_session,
    )
    # Stale tap on now-filled slot fails with BoardEditValidationError
    with pytest.raises(BoardEditValidationError, match="no longer open"):
        await submit_open_shift_pickup_db(
            primary_res,
            open_slot,
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            today=date(2026, 10, 25),
            session=async_db_session,
        )
    # Stale tap on another open slot same day fails with SwapConflictError because Alex is now double-booked in live DB
    with pytest.raises(SwapConflictError, match="already scheduled"):
        await submit_open_shift_pickup_db(
            primary_res,
            seat2_slot,
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            today=date(2026, 10, 25),
            session=async_db_session,
        )

    # Stale tap on a slot marked CALLED OUT in live DB fails with BoardEditValidationError (D-009)
    primary_meta = await async_db_session.get(
        ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID
    )
    assert primary_meta is not None
    mut_grid = dict(primary_meta.grid_lookup_serialized)
    mut_grid[f"3|102|Morning{SEAT_2_SUFFIX}"] = _format_called_out_cell("Morgan")
    primary_meta.grid_lookup_serialized = mut_grid
    await async_db_session.flush()
    with pytest.raises(BoardEditValidationError, match="CALLED OUT"):
        await submit_open_shift_pickup_db(
            primary_res,
            seat2_slot,
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            today=date(2026, 10, 25),
            session=async_db_session,
        )

    # 3. Stale-DB stacked block TOCTOU: Manager fills stacked block slot in id=3 while Driver holds stale `stacked_res`
    token2 = await get_live_schedule_version_token(
        auth_context=_MGR_CTX, session=async_db_session
    )
    stacked_id = stacked_res.cycle_dates.week1_start.isoformat()
    await commit_live_board_edits_db(
        [BoardEditAction(kind="assign", target=open_slot, driver="Alex")],
        block_id=stacked_id,
        auth_context=_MGR_CTX,
        expected_version_token=token2,
        session=async_db_session,
    )
    with pytest.raises(BoardEditValidationError, match="no longer open"):
        await submit_open_shift_pickup_db(
            stacked_res,
            open_slot,
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            today=date(2026, 10, 25),
            session=async_db_session,
        )


def test_build_board_payload_can_quick_log_attendance_gate() -> None:
    """A6/A9: `canQuickLogAttendance` is True ONLY for Manager + Live + allow_quick_log_attendance + healthy DB."""
    res = _make_board_fixture()

    # Manager Live Edit OFF (read_only) with allow_quick_log_attendance=True -> True
    mgr_ro_live = build_board_payload(
        res,
        auth_context=_MGR_CTX,
        board_mode="read_only",
        edit_target="live",
        allow_quick_log_attendance=True,
        db_read_error=False,
    )
    assert mgr_ro_live["canQuickLogAttendance"] is True
    assert mgr_ro_live["boardMode"] == "read_only"
    assert mgr_ro_live["editTarget"] is None

    # Manager Live Edit ON (manager_edit) with allow_quick_log_attendance=True -> True
    mgr_edit_live = build_board_payload(
        res,
        auth_context=_MGR_CTX,
        board_mode="manager_edit",
        edit_target="live",
        allow_quick_log_attendance=True,
        db_read_error=False,
    )
    assert mgr_edit_live["canQuickLogAttendance"] is True

    # Default allow_quick_log_attendance=False (e.g. Past Schedules) -> False
    mgr_past = build_board_payload(
        res,
        auth_context=_MGR_CTX,
        board_mode="read_only",
    )
    assert mgr_past["canQuickLogAttendance"] is False

    # Draft Sandbox (edit_target="draft") -> ALWAYS False even if allow_quick_log_attendance=True
    mgr_draft_edit = build_board_payload(
        res,
        auth_context=_MGR_CTX,
        board_mode="manager_edit",
        edit_target="draft",
        allow_quick_log_attendance=True,
    )
    assert mgr_draft_edit["canQuickLogAttendance"] is False

    mgr_draft_ro = build_board_payload(
        res,
        auth_context=_MGR_CTX,
        board_mode="read_only",
        edit_target="draft",
        allow_quick_log_attendance=True,
    )
    assert mgr_draft_ro["canQuickLogAttendance"] is False

    # Degraded DB -> ALWAYS False even for Manager Live
    mgr_degraded = build_board_payload(
        res,
        auth_context=_MGR_CTX,
        board_mode="read_only",
        edit_target="live",
        allow_quick_log_attendance=True,
        db_read_error=True,
    )
    assert mgr_degraded["canQuickLogAttendance"] is False

    # Driver View -> ALWAYS False even if allow_quick_log_attendance=True is passed
    drv_pickup = build_board_payload(
        res,
        auth_context=_DRV_ALEX_CTX,
        board_mode="driver_pickup",
        allow_quick_log_attendance=True,
    )
    assert drv_pickup["canQuickLogAttendance"] is False

    drv_ro = build_board_payload(
        res,
        auth_context=_DRV_UNVERIFIED_CTX,
        board_mode="read_only",
        allow_quick_log_attendance=True,
    )
    assert drv_ro["canQuickLogAttendance"] is False


@pytest.mark.asyncio
async def test_build_board_payload_verified_forwards_allow_quick_log_attendance(
    async_db_session: AsyncSession,
) -> None:
    """Async verified payload builder forwards `allow_quick_log_attendance` with same RBAC gate."""
    await ensure_app_passcode_seeded("fleet-demo", session=async_db_session)
    res = _make_board_fixture()

    mgr_payload = await build_board_payload_verified(
        res,
        auth_context=_MGR_CTX,
        board_mode="read_only",
        edit_target="live",
        allow_quick_log_attendance=True,
        session=async_db_session,
    )
    assert mgr_payload["canQuickLogAttendance"] is True

    drv_payload = await build_board_payload_verified(
        res,
        auth_context=_DRV_UNVERIFIED_CTX,
        board_mode="driver_pickup",
        allow_quick_log_attendance=True,
        session=async_db_session,
    )
    assert drv_payload["canQuickLogAttendance"] is False


def test_build_board_payload_marks_past_open_seats_non_tappable() -> None:
    """Task 3: Past-date open seats have isTappable=False; today and future open seats stay isTappable=True."""
    res = _make_board_fixture(
        week1_start=date(2026, 10, 25),
        freeze_before_day_idx=0,
    )
    # Day 2 = 2026-10-27 (past), Day 3 = 2026-10-28 (today), Day 4 = 2026-10-29 (future)
    res.grid_lookup[(2, "103", "Morning")] = OPEN_SHIFT_LABEL
    res.grid_lookup[(3, "103", "Morning")] = OPEN_SHIFT_LABEL
    res.grid_lookup[(4, "103", "Morning")] = OPEN_SHIFT_LABEL

    payload = build_board_payload(
        res,
        auth_context=_DRV_TAYLOR_CTX,
        board_mode="driver_pickup",
        today=date(2026, 10, 28),
    )

    past_seat = _find_seat(payload, day_idx=2, shift="Morning", vehicle_id="103")
    today_seat = _find_seat(payload, day_idx=3, shift="Morning", vehicle_id="103")
    future_seat = _find_seat(payload, day_idx=4, shift="Morning", vehicle_id="103")

    assert past_seat["status"] == "open"
    assert past_seat["isTappable"] is False
    assert today_seat["status"] == "open"
    assert today_seat["isTappable"] is True
    assert future_seat["status"] == "open"
    assert future_seat["isTappable"] is True


def test_preview_open_shift_pickup_blocks_past_date_and_cross_block_dec11() -> None:
    """Task 3: preview_open_shift_pickup hard-blocks past dates and cross-block same-day double-booking."""
    # Block 2: Sun Nov 29..Sat Dec 12 (Day 12 = Fri 2026-12-11)
    block2 = _make_board_fixture(
        week1_start=date(2026, 11, 29), freeze_before_day_idx=0
    )
    # Ensure Alex works Fri Dec 11 (day_idx=12) on Van 104 Morning in Block 2
    grid2 = dict(block2.grid_lookup)
    for k_slot, occ_val in list(grid2.items()):
        if k_slot[0] == 12 and str(occ_val).strip().lower() == "alex":
            grid2[k_slot] = OPEN_SHIFT_LABEL
    grid2[(12, "104", "Morning")] = "Alex"
    a2, g2, dl2 = _rebuild_assignments_and_lookups_from_grid(
        grid2, block2.fleet, block2.driver_profiles, block2.cycle_dates
    )
    block2.assignments, block2.grid_lookup, block2.driver_lookup = a2, g2, dl2

    # Block 3: Sun Dec 6..Sat Dec 19 (Day 5 = Fri 2026-12-11)
    block3 = _make_board_fixture(week1_start=date(2026, 12, 6), freeze_before_day_idx=0)
    grid3 = dict(block3.grid_lookup)
    for k_slot, occ_val in list(grid3.items()):
        if k_slot[0] == 5 and str(occ_val).strip().lower() == "alex":
            grid3[k_slot] = OPEN_SHIFT_LABEL
    grid3[(5, "103", "Morning")] = OPEN_SHIFT_LABEL
    a3, g3, dl3 = _rebuild_assignments_and_lookups_from_grid(
        grid3, block3.fleet, block3.driver_profiles, block3.cycle_dates
    )
    block3.assignments, block3.grid_lookup, block3.driver_lookup = a3, g3, dl3

    dec11_slot = BoardSlotRef(day_idx=5, vehicle_id="103", shift_key="Morning")

    # 1. Past-date hard blocker (today=2026-12-12 > 2026-12-11)
    past_preview = preview_open_shift_pickup(
        block3,
        dec11_slot,
        driver_name="Alex",
        auth_context=_DRV_ALEX_CTX,
        today=date(2026, 12, 12),
    )
    assert past_preview.is_eligible is False
    assert any("past" in b.lower() for b in past_preview.blockers)

    # 2. Cross-block double-booking hard blocker on Fri Dec 11
    cross_preview = preview_open_shift_pickup(
        block3,
        dec11_slot,
        driver_name="Alex",
        auth_context=_DRV_ALEX_CTX,
        all_blocks=[
            (block2.cycle_dates.week1_start.isoformat(), "Block 2", block2, True),
            (block3.cycle_dates.week1_start.isoformat(), "Block 3", block3, False),
        ],
        today=date(2026, 12, 11),
    )
    assert cross_preview.is_eligible is False
    assert any("already scheduled" in b.lower() for b in cross_preview.blockers)
    assert any(
        "2026-12-11" in b or "block 2" in b.lower() for b in cross_preview.blockers
    )


@pytest.mark.asyncio
async def test_submit_open_shift_pickup_db_fresh_locked_revalidation_and_zero_writes(
    async_db_session: AsyncSession,
) -> None:
    """Task 3: submit_open_shift_pickup_db locks Meta(1)->Meta(3), ignores stale caller all_blocks, blocks past/cross-block/missing/filled with 0 DB writes."""
    from src.database import SwapRequest

    block2 = _make_board_fixture(
        week1_start=date(2026, 11, 29), freeze_before_day_idx=0
    )
    grid2 = dict(block2.grid_lookup)
    for k_slot, occ_val in list(grid2.items()):
        if k_slot[0] == 12 and str(occ_val).strip().lower() == "alex":
            grid2[k_slot] = OPEN_SHIFT_LABEL
    grid2[(12, "104", "Morning")] = "Alex"
    a2, g2, dl2 = _rebuild_assignments_and_lookups_from_grid(
        grid2, block2.fleet, block2.driver_profiles, block2.cycle_dates
    )
    block2.assignments, block2.grid_lookup, block2.driver_lookup = a2, g2, dl2

    block3 = _make_board_fixture(week1_start=date(2026, 12, 6), freeze_before_day_idx=0)
    grid3 = dict(block3.grid_lookup)
    for k_slot, occ_val in list(grid3.items()):
        if k_slot[0] == 5 and str(occ_val).strip().lower() == "alex":
            grid3[k_slot] = OPEN_SHIFT_LABEL
    grid3[(5, "103", "Morning")] = OPEN_SHIFT_LABEL
    a3, g3, dl3 = _rebuild_assignments_and_lookups_from_grid(
        grid3, block3.fleet, block3.driver_profiles, block3.cycle_dates
    )
    block3.assignments, block3.grid_lookup, block3.driver_lookup = a3, g3, dl3

    await _seed_primary_schedule_in_db(async_db_session, block2)
    await _save_stacked_blocks_to_db(
        [_serialize_schedule_result(block3, block_label="Block 3")],
        session=async_db_session,
        auth_context=_MGR_CTX,
    )
    await ensure_app_passcode_seeded("fleet-pass-1", session=async_db_session)
    await set_driver_pin_if_unset("Alex", "4829", session=async_db_session)

    dec11_slot = BoardSlotRef(day_idx=5, vehicle_id="103", shift_key="Morning")

    # 1. Past-date refusal -> SwapConflictError, 0 DB rows written
    with pytest.raises(SwapConflictError, match="past"):
        await submit_open_shift_pickup_db(
            block3,
            dec11_slot,
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            all_blocks=[],
            today=date(2026, 12, 12),
            session=async_db_session,
        )

    # 2. Cross-block conflict detected from fresh locked DB even when caller passes stale/empty all_blocks=[]
    with pytest.raises(SwapConflictError, match="already scheduled"):
        await submit_open_shift_pickup_db(
            block3,
            dec11_slot,
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            all_blocks=[],
            today=date(2026, 12, 11),
            session=async_db_session,
        )

    # 3. Missing / stale block -> BoardConflictError
    ghost_block = _make_board_fixture(
        week1_start=date(2027, 1, 3), freeze_before_day_idx=0
    )
    with pytest.raises(BoardConflictError, match="no longer live"):
        await submit_open_shift_pickup_db(
            ghost_block,
            BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning"),
            driver_name="Alex",
            auth_context=_DRV_ALEX_CTX,
            today=date(2027, 1, 3),
            session=async_db_session,
        )

    # Confirm 0 SwapRequest rows were written across all rejected attempts
    rows_after = (await async_db_session.execute(select(SwapRequest))).scalars().all()
    assert len(rows_after) == 0


@pytest.mark.asyncio
async def test_submit_open_shift_pickup_db_lock_order_no_swap_for_update_and_rejects_duplicate(
    async_db_session: AsyncSession,
) -> None:
    """High #1: submit_open_shift_pickup_db locks Meta(1)->Meta(3), never FOR UPDATE on swap_requests, and rejects duplicate Pending pickups."""
    from src.database import SwapRequest

    res = _make_board_fixture(week1_start=date(2026, 11, 29), freeze_before_day_idx=0)
    grid = dict(res.grid_lookup)
    for k_slot, occ_val in list(grid.items()):
        if k_slot[0] == 3 and str(occ_val).strip().lower() == "alex":
            grid[k_slot] = OPEN_SHIFT_LABEL
    grid[(3, "103", "Morning")] = OPEN_SHIFT_LABEL
    a_new, g_new, dl_new = _rebuild_assignments_and_lookups_from_grid(
        grid, res.fleet, res.driver_profiles, res.cycle_dates
    )
    res.assignments, res.grid_lookup, res.driver_lookup = a_new, g_new, dl_new

    await _seed_primary_schedule_in_db(async_db_session, res)
    await ensure_app_passcode_seeded("fleet-pass-1", session=async_db_session)
    await set_driver_pin_if_unset("Alex", "4829", session=async_db_session)

    slot = BoardSlotRef(day_idx=3, vehicle_id="103", shift_key="Morning")
    pg_trace: list[tuple[str, bool, dict[str, object]]] = []
    orig_execute = async_db_session.execute

    async def _traced_execute(
        statement: object, *args: object, **kwargs: object
    ) -> object:
        if hasattr(statement, "compile"):
            compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[union-attr]
            pg_sql = " ".join(str(compiled).upper().split())
            is_for_update = getattr(statement, "_for_update_arg", None) is not None
            pg_trace.append((pg_sql, is_for_update, dict(compiled.params)))
        return await orig_execute(statement, *args, **kwargs)  # type: ignore[arg-type]

    async_db_session.execute = _traced_execute  # type: ignore[method-assign]
    try:
        # 1. First pickup submission succeeds and acquires Meta(1) -> Meta(3) with zero SwapRequest FOR UPDATE
        first = await submit_open_shift_pickup_db(
            res,
            slot,
            driver_name="Alex",
            notes="Can cover morning route",
            auth_context=_DRV_ALEX_CTX,
            today=date(2026, 11, 29),
            session=async_db_session,
        )
        assert first.status == "Pending"

        first_meta_locks = [
            next(iter(params.values()))
            for sql, fu, params in pg_trace
            if fu and "FROM ACTIVE_SCHEDULE_METADATA" in sql
        ]
        assert first_meta_locks[:2] == [
            PRIMARY_ACTIVE_META_ID,
            STACKED_BLOCKS_META_ID,
        ]
        first_swap_locks = [
            sql
            for sql, fu, _params in pg_trace
            if "FROM SWAP_REQUESTS" in sql and (fu or "FOR UPDATE" in sql)
        ]
        assert first_swap_locks == [], (
            f"Unexpected FOR UPDATE on swap_requests: {first_swap_locks}"
        )

        # 2. Duplicate Pending pickup is rejected while still issuing Meta(1) -> Meta(3) and zero SwapRequest FOR UPDATE
        pg_trace.clear()
        with pytest.raises(SwapConflictError, match="already exists"):
            await submit_open_shift_pickup_db(
                res,
                slot,
                driver_name="Alex",
                notes="Duplicate tap",
                auth_context=_DRV_ALEX_CTX,
                today=date(2026, 11, 29),
                session=async_db_session,
            )

        dup_meta_locks = [
            next(iter(params.values()))
            for sql, fu, params in pg_trace
            if fu and "FROM ACTIVE_SCHEDULE_METADATA" in sql
        ]
        assert dup_meta_locks == [PRIMARY_ACTIVE_META_ID, STACKED_BLOCKS_META_ID]
        dup_swap_locks = [
            sql
            for sql, fu, _params in pg_trace
            if "FROM SWAP_REQUESTS" in sql and (fu or "FOR UPDATE" in sql)
        ]
        assert dup_swap_locks == [], (
            f"Unexpected FOR UPDATE on swap_requests: {dup_swap_locks}"
        )
    finally:
        async_db_session.execute = orig_execute  # type: ignore[method-assign]

    rows = (await async_db_session.execute(select(SwapRequest))).scalars().all()
    assert len(rows) == 1
    assert rows[0].id == first.id
