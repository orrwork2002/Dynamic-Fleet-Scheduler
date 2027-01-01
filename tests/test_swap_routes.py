"""Test Harness 2B: Swap Routes RBAC, Row Locks, TOCTOU Conflicts, Structured PTO & Call-Out Isolation."""

from __future__ import annotations

import ast
import json
import re
import threading
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import streamlit as st
from sqlalchemy import delete, event, insert, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

import src.attendance_service as att_mod
import src.email_service as email_service_mod
import src.models as models_mod
import src.swap_routes as swap_routes_mod
from src.auth import AuthContext, AuthorizationError
from src.auth_store import (
    ensure_app_passcode_seeded,
    reset_driver_pin,
    rotate_app_passcode,
    set_driver_pin_if_unset,
)
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    EMAIL_SETTINGS_META_ID,
    PAYLOAD_JSON_KEY,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    DriverUnavailableDayORM,
    EmailDispatchLogORM,
    SwapRequest,
    TardinessRecordORM,
    VehicleSpecORM,
)
from src.default_data import get_default_drivers
from src.models import (
    OPEN_SHIFT_LABEL,
    OPEN_SHIFTS_KEY,
    SEAT_2_SUFFIX,
    TIME_OFF_PARTNER_KEY,
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.serialization import _deserialize_schedule_result, _serialize_schedule_result
from src.swap_routes import (
    SwapConflictError,
    SwapRequestCreatePayload,
    SwapStatusUpdatePayload,
    _execute_clear_call_out_record,
    _execute_list_call_out_records,
    _execute_mark_slot_called_out,
    _execute_mark_slot_open,
    _execute_swap_status_update,
    _execute_swap_submit,
    _execute_time_off_submit,
    _update_driver_unavailable_days_in_db,
    apply_swap_to_schedule_db,
    list_swap_requests_db,
    revert_swap_from_schedule_db,
    submit_swap_request_db,
    update_swap_status_db,
)
from tests.conftest import REPO_ROOT, AttrDict, install_thread_isolated_session_state

_MGR_CTX = AuthContext.manager("fleet.manager@example.com")
_ALEX_DRV_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_TAYLOR_DRV_CTX = AuthContext.driver(
    passcode_version=1,
    driver_name="Taylor",
    driver_pin_verified=True,
    driver_pin_version=1,
)
_DRV_NO_PIN_CTX = AuthContext.driver(passcode_version=1)
_UNAUTH_CTX = AuthContext.unauthenticated()


async def _seed_basic_roster(
    session: AsyncSession,
    *,
    driver_names: tuple[str, ...] = ("Alex", "Taylor"),
    vehicle_ids: tuple[str, ...] = ("102", "103"),
    week1_start: date = date(2026, 10, 25),
    seed_auth_versions: bool = True,
) -> None:
    drivers_by_name = {d.name: d for d in get_default_drivers()}
    session.add(CycleDateConfigORM(id=1, week1_start=week1_start, cycle_length_days=14))
    for idx, vid in enumerate(vehicle_ids):
        session.add(
            VehicleSpecORM(
                vehicle_id=vid, status="Active", shifts_per_day=2, display_order=idx
            )
        )
    await session.flush()
    valid_vids = set(vehicle_ids)
    for idx, name in enumerate(driver_names):
        session.add(
            DriverProfileORM.from_domain(
                drivers_by_name[name], roster_order=idx, valid_vehicle_ids=valid_vids
            )
        )
    if seed_auth_versions:
        await ensure_app_passcode_seeded("fleet-test-code", session=session)
        for name in driver_names:
            await set_driver_pin_if_unset(name, "4829", session=session)
    await session.flush()


def test_swap_routes_deduplicated_canonical_imports_and_rfc5322_emails() -> None:
    """Verifies `src/swap_routes.py` imports canonical constants/helpers from `src/models.py` and `DRIVER_EMAILS` is RFC-5322 valid."""
    assert swap_routes_mod.DRIVER_EMAILS is models_mod.DRIVER_EMAILS
    assert swap_routes_mod.DRIVER_NAME_ALIASES is models_mod.DRIVER_NAME_ALIASES
    assert swap_routes_mod.ALL_VEHICLES is models_mod.ALL_VEHICLES
    assert swap_routes_mod.normalize_driver_name is models_mod.normalize_driver_name
    assert swap_routes_mod.normalize_raw_shift is models_mod.normalize_raw_shift
    assert swap_routes_mod.is_open_shift_entity is models_mod.is_open_shift_entity
    assert (
        swap_routes_mod.send_status_notification_email
        is email_service_mod.send_status_notification_email
    )

    rfc5322_re = re.compile(
        r"^[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+)*@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$"
    )
    for drv_name, email_addr in models_mod.DRIVER_EMAILS.items():
        assert ".@" not in email_addr, (
            f"Trailing dot found for {drv_name}: {email_addr}"
        )
        assert rfc5322_re.match(email_addr), (
            f"Invalid email for {drv_name}: {email_addr}"
        )


def test_swap_request_create_payload_validation_and_pickup_normalization() -> None:
    """Verifies `SwapRequestCreatePayload` validates day indices and auto-normalizes open shift pickups and giveaways."""
    with pytest.raises(ValueError, match="cannot be identical"):
        SwapRequestCreatePayload(
            driver1="Alex",
            driver2="Alex",
            driver1DayIdx=0,
            driver2DayIdx=1,
        )

    with pytest.raises(ValueError, match="between 0 and 13"):
        SwapRequestCreatePayload(
            driver1="Alex",
            driver2="Taylor",
            driver1DayIdx=0,
            driver2DayIdx=15,
        )

    pickup_payload = SwapRequestCreatePayload(
        driver1="Alex",
        driver2="OPEN SHIFTS",
        driver1DayIdx=None,
        driver2DayIdx=3,
        driver2Shift="Morning Shift",
        driver2Vehicle="102",
    )
    assert pickup_payload.openShiftRequestMode == "pickup"
    assert pickup_payload.requestKind == "pickup"
    assert pickup_payload.driver2 == OPEN_SHIFTS_KEY
    assert pickup_payload.driver2DayIdx == 3

    giveaway_payload = SwapRequestCreatePayload(
        driver1="Alex",
        driver2="Taylor",
        driver1DayIdx=2,
        driver1Day="Tue 27th (W1)",
        driver1Shift="Morning Shift",
        driver1Vehicle="102",
        driver2DayIdx=None,
        openShiftRequestMode="giveaway",
    )
    assert giveaway_payload.openShiftRequestMode == "giveaway"
    assert giveaway_payload.requestKind == "giveaway"
    assert giveaway_payload.driver1DayIdx == 2
    assert giveaway_payload.driver2DayIdx is None
    assert giveaway_payload.driver2Vehicle == "102"


# ==============================================================================
# 1. ROLE-BASED ACCESS CONTROL MATRIX (UNAUTHENTICATED, DRIVER, DISPATCH MANAGER)
# ==============================================================================


@pytest.mark.parametrize(
    ("role_label", "ctx", "can_submit_as_alex", "can_manage"),
    [
        ("unauthenticated", _UNAUTH_CTX, False, False),
        ("driver_no_pin", _DRV_NO_PIN_CTX, False, False),
        ("driver_wrong_pin_identity", _TAYLOR_DRV_CTX, False, False),
        ("driver_matching_pin", _ALEX_DRV_CTX, True, False),
        ("manager", _MGR_CTX, True, True),
    ],
)
@pytest.mark.asyncio
async def test_swap_routes_role_enforcement_matrix_and_driver_pending_forcing(
    role_label: str,
    ctx: AuthContext,
    can_submit_as_alex: bool,
    can_manage: bool,
    async_db_engine: AsyncEngine,
) -> None:
    """Allowed + denied role checks across submit, approve, list, open-slot, and call-out routes."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess)
        seed_sess.add(
            AssignmentRecordORM(
                day_idx=2,
                week_num=1,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="102",
                shift="Morning",
                driver="Alex",
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "2|102|Morning": "Alex",
                    "3|102|Morning": OPEN_SHIFT_LABEL,
                },
                driver_lookup_serialized={"Alex|2": ["Morning", "102"]},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            SwapRequest(
                id="SWP-900",
                submittedAt="2026-10-25",
                weekOf="2026-10-25",
                driver1="Taylor",
                driver2=TIME_OFF_PARTNER_KEY,
                driver1DayIdx=4,
                driver1Shift="Time Off",
                driver1Vehicle="",
                request_kind="time_off",
                pto_day_indices=[4],
                vacated_slots=[],
                notes="Private medical appointment",
                status="Pending",
            )
        )
        await seed_sess.commit()

    # Attempt to submit with status="Approved" — Drivers MUST be forced to status="Pending"!
    pickup_payload = SwapRequestCreatePayload(
        weekOf="2026-10-25",
        driver1="Alex",
        driver2=OPEN_SHIFTS_KEY,
        driver2DayIdx=3,
        driver2Shift="Morning",
        driver2Vehicle="102",
        status="Approved",
    )

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
        patch.object(
            swap_routes_mod,
            "send_status_notification_email",
            return_value={"sent": False, "recipients": [], "error": None},
        ),
    ):
        async with session_factory() as sess:
            if can_submit_as_alex:
                res = await submit_swap_request_db(
                    pickup_payload,
                    sess,
                    auth_context=ctx,
                    today=date(2026, 10, 25),
                )
                if ctx.is_manager:
                    assert res.status == "Approved"
                    assert res.request.submittedByRole == "manager"
                    assert res.scheduleUpdated is True
                else:
                    assert res.status == "Pending"
                    assert res.request.submittedByRole == "driver"
                    assert res.scheduleUpdated is False
            else:
                with pytest.raises(AuthorizationError):
                    await submit_swap_request_db(
                        pickup_payload,
                        sess,
                        auth_context=ctx,
                        today=date(2026, 10, 25),
                    )

            # List swaps: Unauthenticated denied; Driver gets other drivers' notes redacted
            if ctx.is_unauthenticated:
                with pytest.raises(AuthorizationError):
                    await list_swap_requests_db(sess, auth_context=ctx)
            else:
                listed = await list_swap_requests_db(sess, auth_context=ctx)
                swp900 = next(r for r in listed if r.id == "SWP-900")
                if ctx.is_manager or (
                    ctx.driver_pin_verified and ctx.driver_name == "Taylor"
                ):
                    assert swp900.notes == "Private medical appointment"
                else:
                    assert swp900.notes == ""

        # Manager-only mutations
        if can_manage:
            await _execute_mark_slot_open(2, "102", "Morning", auth_context=ctx)
            co = await _execute_mark_slot_called_out(
                2, "102", "Morning", "Alex", notes="Sick", auth_context=ctx
            )
            assert co.driver == "Alex"
            await _execute_clear_call_out_record(
                "2026-10-27", "Alex", 2, "102", "Morning", auth_context=ctx
            )
            upd = await _execute_swap_status_update(
                "SWP-900", SwapStatusUpdatePayload(status="Declined"), auth_context=ctx
            )
            assert upd.status == "Declined"
        else:
            with pytest.raises(AuthorizationError):
                await _execute_swap_status_update(
                    "SWP-900",
                    SwapStatusUpdatePayload(status="Approved"),
                    auth_context=ctx,
                )
            with pytest.raises(AuthorizationError):
                await _execute_mark_slot_open(2, "102", "Morning", auth_context=ctx)
            with pytest.raises(AuthorizationError):
                await _execute_mark_slot_called_out(
                    2, "102", "Morning", "Alex", auth_context=ctx
                )
            with pytest.raises(AuthorizationError):
                await _execute_clear_call_out_record(
                    "2026-10-27", "Alex", 2, "102", "Morning", auth_context=ctx
                )
            if ctx.is_unauthenticated:
                with pytest.raises(AuthorizationError):
                    await _execute_list_call_out_records(auth_context=ctx)


# ==============================================================================
# 2. GIVEAWAY, PTO STRUCTURED METADATA & MULTI-DAY OFF+WORKED PTO REGRESSION
# ==============================================================================


@pytest.mark.asyncio
async def test_shift_giveaway_submit_apply_and_revert(
    async_db_session: AsyncSession,
) -> None:
    """Verifies 1-way shift giveaway persists structured `request_kind='giveaway'`, applies, and reverts."""
    await _seed_basic_roster(async_db_session, vehicle_ids=("102",))
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=2,
            week_num=1,
            day_label="Tue 27th",
            calendar_date="2026-10-27",
            vehicle="102",
            shift="Morning",
            driver="Alex",
        )
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            objective_value=100.0,
            solve_time_seconds=0.5,
            grid_lookup_serialized={"2|102|Morning": "Alex"},
            driver_lookup_serialized={
                "Alex|2": ["Morning", "102"],
                "Taylor|2": ["OFF", "—"],
            },
        )
    )
    await async_db_session.commit()

    with patch("src.swap_routes.init_db", new=AsyncMock()):
        giveaway_create = SwapRequestCreatePayload(
            submittedAt="2026-10-25",
            weekOf="2026-10-25",
            driver1="Alex",
            driver2="Taylor",
            driver1DayIdx=2,
            driver1Day="Tue 27th (W1)",
            driver1Shift="Morning Shift",
            driver1Vehicle="102",
            driver2DayIdx=None,
            openShiftRequestMode="giveaway",
            notes="Giving shift to Taylor",
        )
        created_resp = await submit_swap_request_db(
            giveaway_create,
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=date(2026, 10, 25),
        )
        assert created_resp.openShiftRequestMode == "giveaway"
        assert created_resp.request.requestKind == "giveaway"
        assert created_resp.request.submittedByRole == "driver"
        assert created_resp.status == "Pending"

    swap_orm = await async_db_session.get(SwapRequest, created_resp.id)
    assert swap_orm is not None

    assert await apply_swap_to_schedule_db(async_db_session, swap_orm) is True
    await async_db_session.commit()

    meta_orm = await async_db_session.get(ActiveScheduleMetadataORM, 1)
    assert meta_orm is not None
    assert meta_orm.grid_lookup_serialized.get("2|102|Morning") == "Taylor"
    assert meta_orm.driver_lookup_serialized.get("Alex|2") == ["OFF", "—"]
    assert meta_orm.driver_lookup_serialized.get("Taylor|2") == ["Morning", "102"]

    assert await revert_swap_from_schedule_db(async_db_session, swap_orm) is True
    await async_db_session.commit()

    await async_db_session.refresh(meta_orm)
    assert meta_orm.grid_lookup_serialized.get("2|102|Morning") == "Alex"
    assert meta_orm.driver_lookup_serialized.get("Alex|2") == ["Morning", "102"]
    assert meta_orm.driver_lookup_serialized.get("Taylor|2") == ["OFF", "—"]


@pytest.mark.asyncio
async def test_multi_day_off_plus_worked_pto_never_vacates_another_drivers_shift(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Regression test for multi-day OFF + worked PTO:
    - Day 1: Alex is OFF; Taylor works Van 102 Morning.
    - Day 2: Alex works Van 102 Morning.
    Approving Alex's multi-day PTO for days [1, 2] MUST vacate ONLY Alex's Day 2 shift and
    NEVER vacate Taylor's Day 1 shift, even if a tampered `vacated_slots` targets Day 1.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet = [VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2)]
    drivers = [d for d in get_default_drivers() if d.name in ("Alex", "Taylor")]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    block_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[
            AssignmentRecord(
                day_idx=1,
                week_num=1,
                day_label="Mon 26th",
                calendar_date="2026-10-26",
                vehicle="102",
                shift="Morning",
                driver="Taylor",
            ),
            AssignmentRecord(
                day_idx=2,
                week_num=1,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="102",
                shift="Morning",
                driver="Alex",
            ),
        ],
        grid_lookup={(1, "102", "Morning"): "Taylor", (2, "102", "Morning"): "Alex"},
        driver_lookup={
            ("Alex", 1): ("OFF", "—"),
            ("Taylor", 1): ("Morning", "102"),
            ("Alex", 2): ("Morning", "102"),
        },
        config=SolverConfig(),
    )

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess, vehicle_ids=("102",))
        seed_sess.add(
            AssignmentRecordORM(
                day_idx=1,
                week_num=1,
                day_label="Mon 26th",
                calendar_date="2026-10-26",
                vehicle="102",
                shift="Morning",
                driver="Taylor",
            )
        )
        seed_sess.add(
            AssignmentRecordORM(
                day_idx=2,
                week_num=1,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="102",
                shift="Morning",
                driver="Alex",
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "1|102|Morning": "Taylor",
                    "2|102|Morning": "Alex",
                },
                driver_lookup_serialized={
                    "Alex|1": ["OFF", "—"],
                    "Taylor|1": ["Morning", "102"],
                    "Alex|2": ["Morning", "102"],
                },
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
        patch.object(
            swap_routes_mod,
            "send_status_notification_email",
            return_value={"sent": False, "recipients": [], "error": None},
        ),
    ):
        pto_resp = await _execute_time_off_submit(
            driver_name="Alex",
            week_of_iso="2026-10-25",
            selected_day_indices=[1, 2],
            block_res=block_res,
            reason_notes="Family trip [VACATED:1:Morning:102]",
            auth_context=_ALEX_DRV_CTX,
            today=date(2026, 10, 25),
        )
        assert pto_resp.requestKind == "time_off"
        assert pto_resp.ptoDayIndices == [1, 2]
        assert pto_resp.vacatedSlots == [
            {"day_idx": 2, "shift": "Morning", "vehicle": "102"}
        ]
        assert pto_resp.driver1Vehicle == ""
        assert pto_resp.submittedByRole == "driver"

        # Approve via manager -> Day 2 vacated, Taylor's Day 1 COMPLETELY untouched!
        approved = await _execute_swap_status_update(
            pto_resp.id,
            SwapStatusUpdatePayload(status="Approved"),
            auth_context=_MGR_CTX,
            today=date(2026, 10, 25),
        )
        assert approved.status == "Approved"
        assert approved.scheduleUpdated is True

    async with session_factory() as verify_sess:
        meta1 = await verify_sess.get(ActiveScheduleMetadataORM, 1)
        assert meta1 is not None
        assert meta1.grid_lookup_serialized.get("1|102|Morning") == "Taylor"
        assert meta1.grid_lookup_serialized.get("2|102|Morning") == OPEN_SHIFT_LABEL
        alex_orm = await verify_sess.get(DriverProfileORM, "Alex")
        assert alex_orm is not None
        assert 1 in alex_orm.to_domain().unavailable_days
        assert 2 in alex_orm.to_domain().unavailable_days

        # Even if a tampered PTO row explicitly lists Taylor's Day 1 slot in `vacated_slots`,
        # occupant verification MUST refuse to vacate Taylor's shift!
        tampered_pto = SwapRequest(
            id="SWP-TAMPER",
            submittedAt="2026-10-25",
            weekOf="2026-10-25",
            driver1="Alex",
            driver2=TIME_OFF_PARTNER_KEY,
            request_kind="time_off",
            pto_day_indices=[1],
            vacated_slots=[{"day_idx": 1, "shift": "Morning", "vehicle": "102"}],
            notes="",
            status="Pending",
        )
        await apply_swap_to_schedule_db(verify_sess, tampered_pto)
        await verify_sess.commit()
        meta1_after = await verify_sess.get(ActiveScheduleMetadataORM, 1)
        assert meta1_after is not None
        assert meta1_after.grid_lookup_serialized.get("1|102|Morning") == "Taylor"


@pytest.mark.asyncio
async def test_pto_approval_and_revert_updates_relational_unavailable_day_rows(
    async_db_session: AsyncSession,
) -> None:
    """Verifies structured PTO apply & revert updates `DriverUnavailableDayORM` rows cleanly."""
    base_driver = next(d for d in get_default_drivers() if d.name == "Alex")
    base_driver.unavailable_days = [0]
    async_db_session.add(
        CycleDateConfigORM(id=1, week1_start=date(2026, 10, 25), cycle_length_days=14)
    )
    async_db_session.add(
        VehicleSpecORM(
            vehicle_id="102", status="Active", shifts_per_day=2, display_order=0
        )
    )
    await async_db_session.flush()
    async_db_session.add(
        DriverProfileORM.from_domain(
            base_driver, roster_order=0, valid_vehicle_ids={"102"}
        )
    )
    await async_db_session.flush()
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=2,
            week_num=1,
            day_label="Tue 27th",
            calendar_date="2026-10-27",
            vehicle="102",
            shift="Morning",
            driver="Alex",
        )
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            objective_value=100.0,
            solve_time_seconds=0.5,
            grid_lookup_serialized={"2|102|Morning": "Alex"},
            driver_lookup_serialized={"Alex|2": ["Morning", "102"]},
        )
    )
    await async_db_session.commit()

    pto_swap = SwapRequest(
        id="SWP-101",
        submittedAt="2026-10-25",
        weekOf="2026-10-25",
        driver1="Alex",
        driver2=TIME_OFF_PARTNER_KEY,
        driver1DayIdx=2,
        driver1Day="Tue 27th (W1)",
        driver1Shift="Drop 1 Shift(s) + PTO",
        driver1Vehicle="102",
        driver2DayIdx=4,
        driver2Day="Vacate 1 Van(s) to OPEN & Lock PTO",
        driver2Shift="PTO / Unavailability",
        driver2Vehicle="",
        openShiftRequestMode="swap",
        request_kind="time_off",
        pto_day_indices=[2, 4],
        vacated_slots=[{"day_idx": 2, "shift": "Morning", "vehicle": "102"}],
        notes="Time Off Request",
        status="Approved",
    )

    assert await apply_swap_to_schedule_db(async_db_session, pto_swap) is True
    await async_db_session.commit()

    drv_orm = await async_db_session.get(DriverProfileORM, "Alex")
    assert drv_orm is not None
    assert all(
        isinstance(r, DriverUnavailableDayORM) for r in drv_orm.unavailable_day_rows
    )
    assert drv_orm.to_domain().unavailable_days == [0, 2, 4]

    meta_orm = await async_db_session.get(ActiveScheduleMetadataORM, 1)
    assert meta_orm is not None
    assert meta_orm.grid_lookup_serialized.get("2|102|Morning") == OPEN_SHIFT_LABEL

    assert await revert_swap_from_schedule_db(async_db_session, pto_swap) is True
    await async_db_session.commit()

    await async_db_session.refresh(drv_orm)
    await _update_driver_unavailable_days_in_db(
        async_db_session, "Alex", [], revert=True
    )
    assert drv_orm.to_domain().unavailable_days == [0]
    assert meta_orm.grid_lookup_serialized.get("2|102|Morning") == "Alex"


# ==============================================================================
# 3. CONCURRENT / DUPLICATE APPROVAL CONFLICTS, TERMINAL REFUSAL & DOUBLE-BOOKING
# ==============================================================================


@pytest.mark.asyncio
async def test_terminal_transitions_concurrent_pickup_conflict_and_double_booking_rejected(
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies:
    1. Duplicate / terminal status transitions (`Approved -> Approved`, `Declined -> Approved`) raise `SwapConflictError`.
    2. Two pending open-shift pickups targeting the same slot: first wins, second raises `SwapConflictError`.
    3. Same-day double-booking (pickup, giveaway, or 2-way swap onto a day the driver already works) raises `SwapConflictError`.
    """
    await _seed_basic_roster(
        async_db_session, driver_names=("Alex", "Taylor", "Jordan")
    )
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=2,
            week_num=1,
            day_label="Tue 27th",
            calendar_date="2026-10-27",
            vehicle="102",
            shift="Morning",
            driver="Alex",
        )
    )
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=4,
            week_num=1,
            day_label="Thu 29th",
            calendar_date="2026-10-29",
            vehicle="103",
            shift="Morning",
            driver="Taylor",
        )
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            grid_lookup_serialized={
                "2|102|Morning": "Alex",
                "2|103|Afternoon": OPEN_SHIFT_LABEL,
                "4|103|Morning": "Taylor",
                "5|102|Morning": OPEN_SHIFT_LABEL,
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    await async_db_session.commit()

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(
            swap_routes_mod,
            "send_status_notification_email",
            return_value={"sent": False, "recipients": [], "error": None},
        ),
    ):
        # 1a. Same-day double-booking pickup rejected at SUBMIT time (0 rows written)
        with pytest.raises(SwapConflictError, match="same-day double-booking"):
            await submit_swap_request_db(
                SwapRequestCreatePayload(
                    weekOf="2026-10-25",
                    driver1="Alex",
                    driver2=OPEN_SHIFTS_KEY,
                    driver2DayIdx=2,
                    driver2Shift="Afternoon",
                    driver2Vehicle="103",
                ),
                async_db_session,
                auth_context=_ALEX_DRV_CTX,
                today=date(2026, 10, 25),
            )
        assert (
            await async_db_session.execute(select(SwapRequest))
        ).scalars().all() == []

        # 1b. Pre-existing Pending double-booking pickup ALSO rejected at APPROVAL time
        async_db_session.add(
            SwapRequest(
                id="SWP-DBL-LEGACY",
                submittedAt="2026-10-25",
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver1DayIdx=None,
                driver2DayIdx=2,
                driver2Shift="Afternoon",
                driver2Vehicle="103",
                openShiftRequestMode="pickup",
                request_kind="pickup",
                status="Pending",
            )
        )
        await async_db_session.flush()
        with pytest.raises(SwapConflictError, match="same-day double-booking"):
            await update_swap_status_db(
                "SWP-DBL-LEGACY",
                SwapStatusUpdatePayload(status="Approved"),
                async_db_session,
                auth_context=_MGR_CTX,
                today=date(2026, 10, 25),
            )
        await async_db_session.rollback()

        # Verify Alex's original day 2 Van 102 AM shift was NOT deleted!
        meta1 = await async_db_session.get(ActiveScheduleMetadataORM, 1)
        assert meta1 is not None
        assert meta1.grid_lookup_serialized.get("2|102|Morning") == "Alex"

        # 2. Competing pickups for OPEN day 5 Van 102 AM: Alex wins, Taylor gets SwapConflictError
        p_alex = await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=5,
                driver2Shift="Morning",
                driver2Vehicle="102",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=date(2026, 10, 25),
        )
        p_taylor = await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Taylor",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=5,
                driver2Shift="Morning",
                driver2Vehicle="102",
            ),
            async_db_session,
            auth_context=_TAYLOR_DRV_CTX,
            today=date(2026, 10, 25),
        )

        win = await update_swap_status_db(
            p_alex.id,
            SwapStatusUpdatePayload(status="Approved"),
            async_db_session,
            auth_context=_MGR_CTX,
            today=date(2026, 10, 25),
        )
        assert win.status == "Approved"
        await async_db_session.commit()

        with pytest.raises(SwapConflictError, match="already occupied"):
            await update_swap_status_db(
                p_taylor.id,
                SwapStatusUpdatePayload(status="Approved"),
                async_db_session,
                auth_context=_MGR_CTX,
                today=date(2026, 10, 25),
            )
        await async_db_session.rollback()

        # 3. Terminal transition refusals: Approved -> Approved & Declined -> Approved
        with pytest.raises(SwapConflictError, match="already 'Approved'"):
            await update_swap_status_db(
                p_alex.id,
                SwapStatusUpdatePayload(status="Approved"),
                async_db_session,
                auth_context=_MGR_CTX,
                today=date(2026, 10, 25),
            )

        dec = await update_swap_status_db(
            p_taylor.id,
            SwapStatusUpdatePayload(status="Declined"),
            async_db_session,
            auth_context=_MGR_CTX,
            today=date(2026, 10, 25),
        )
        assert dec.status == "Declined"

        with pytest.raises(SwapConflictError, match="terminal status 'Declined'"):
            await update_swap_status_db(
                p_taylor.id,
                SwapStatusUpdatePayload(status="Approved"),
                async_db_session,
                auth_context=_MGR_CTX,
                today=date(2026, 10, 25),
            )


# ==============================================================================
# 4. NOTE-TAG INJECTION IMMUNITY, MISSING-BLOCK LOOKUPERROR & CALL-OUT CLEAR FILTER
# ==============================================================================


@pytest.mark.asyncio
async def test_note_tag_injection_immunity_on_swap_submit_and_approve(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `[VACATED:...]` / `[PTO_DAYS:...]` / `[GIVEAWAY]` in swap notes never hijack swap execution."""
    await _seed_basic_roster(
        async_db_session, driver_names=("Alex", "Taylor", "Jordan")
    )
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=1,
            week_num=1,
            day_label="Mon 26th",
            calendar_date="2026-10-26",
            vehicle="102",
            shift="Morning",
            driver="Jordan",
        )
    )
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=2,
            week_num=1,
            day_label="Tue 27th",
            calendar_date="2026-10-27",
            vehicle="102",
            shift="Morning",
            driver="Alex",
        )
    )
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=4,
            week_num=1,
            day_label="Thu 29th",
            calendar_date="2026-10-29",
            vehicle="103",
            shift="Morning",
            driver="Taylor",
        )
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            grid_lookup_serialized={
                "1|102|Morning": "Jordan",
                "2|102|Morning": "Alex",
                "4|103|Morning": "Taylor",
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    await async_db_session.commit()

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(
            swap_routes_mod,
            "send_status_notification_email",
            return_value={"sent": False, "recipients": [], "error": None},
        ),
    ):
        created = await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Alex",
                driver2="Taylor",
                driver1DayIdx=2,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="103",
                notes="[PTO_DAYS:1] [VACATED:1:Morning:102] [GIVEAWAY] normal trade",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=date(2026, 10, 25),
        )
        assert created.openShiftRequestMode == "swap"
        assert created.request.requestKind == "swap"

        approved = await update_swap_status_db(
            created.id,
            SwapStatusUpdatePayload(status="Approved"),
            async_db_session,
            auth_context=_MGR_CTX,
            today=date(2026, 10, 25),
        )
        assert approved.scheduleUpdated is True

    meta1 = await async_db_session.get(ActiveScheduleMetadataORM, 1)
    assert meta1 is not None
    # Jordan's Day 1 shift targeted by injected `[VACATED:1:Morning:102]` MUST remain intact!
    assert meta1.grid_lookup_serialized.get("1|102|Morning") == "Jordan"
    # Normal 2-way swap executed properly
    assert meta1.grid_lookup_serialized.get("2|102|Morning") == "Taylor"
    assert meta1.grid_lookup_serialized.get("4|103|Morning") == "Alex"


@pytest.mark.asyncio
async def test_missing_non_primary_block_raises_lookup_error_and_callout_clear_filters_4_tuple(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Verifies:
    1. Non-primary `weekOf` / `block_week_of` missing from `stacked_blocks` raises `LookupError`
       across swap approval, mark-slot-open, mark-called-out, and clear-call-out.
    2. `_execute_clear_call_out_record` filters strictly by `(calendar_date, driver, vehicle, shift)`
       so clearing one call-out does not delete another call-out on the same date.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess)
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={"2|102|Morning": "Alex"},
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            SwapRequest(
                id="SWP-ARCHIVED",
                submittedAt="2026-09-27",
                weekOf="2026-09-27",
                driver1="Alex",
                driver2="Taylor",
                driver1DayIdx=2,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=3,
                driver2Shift="Morning",
                driver2Vehicle="103",
                openShiftRequestMode="swap",
                request_kind="swap",
                notes="",
                status="Pending",
            )
        )
        # Seed TWO call-out records for Alex on the exact same date (AM Van 102 & PM Van 103)
        seed_sess.add(
            CallOutRecordORM(
                week_of="2026-10-25",
                day_idx=2,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="102",
                shift="Morning",
                driver="Alex",
                vacated_to_open=False,
                notes="AM sick",
                created_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            CallOutRecordORM(
                week_of="2026-10-25",
                day_idx=2,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="103",
                shift="Afternoon",
                driver="Alex",
                vacated_to_open=False,
                notes="PM sick",
                created_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
    ):
        with pytest.raises(LookupError, match="2026-09-27"):
            await _execute_swap_status_update(
                "SWP-ARCHIVED",
                SwapStatusUpdatePayload(status="Approved"),
                auth_context=_MGR_CTX,
            )
        with pytest.raises(LookupError, match="2026-12-20"):
            await _execute_mark_slot_open(
                2, "102", "Morning", block_week_of="2026-12-20", auth_context=_MGR_CTX
            )
        with pytest.raises(LookupError, match="2026-12-20"):
            await _execute_mark_slot_called_out(
                2,
                "102",
                "Morning",
                "Alex",
                block_week_of="2026-12-20",
                auth_context=_MGR_CTX,
            )
        with pytest.raises(LookupError, match="2026-12-20"):
            await _execute_clear_call_out_record(
                "2026-10-27",
                "Alex",
                2,
                "102",
                "Morning",
                block_week_of="2026-12-20",
                restore_driver_to_slot=True,
                auth_context=_MGR_CTX,
            )

        # Clear ONLY Morning Van 102 call-out -> Afternoon Van 103 call-out MUST remain!
        await _execute_clear_call_out_record(
            "2026-10-27",
            "Alex",
            2,
            "102",
            "Morning",
            restore_driver_to_slot=False,
            auth_context=_MGR_CTX,
        )

    async with session_factory() as verify_sess:
        remaining_cos = (
            (await verify_sess.execute(select(CallOutRecordORM))).scalars().all()
        )
        assert len(remaining_cos) == 1
        assert remaining_cos[0].vehicle == "103"
        assert remaining_cos[0].shift == "Afternoon"


# ==============================================================================
# 5. ATOMIC SEQUENCING & POST-COMMIT OFF-LOOP SMTP DISPATCH
# ==============================================================================


@pytest.mark.asyncio
async def test_submit_and_list_swap_requests_atomic_sequencing_and_ordering(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `submit_swap_request_db` uses `session.add`, avoids ID collisions, retries on `IntegrityError`, and sorts by `submitted_at.desc()`."""
    await _seed_primary_and_stacked_blocks(
        async_db_session,
        primary_start=date(2026, 10, 25),
        driver_names=("Alex", "Taylor", "Jordan", "Morgan", "Dana", "Avery"),
        vehicle_ids=("102", "103"),
        primary_assignments=[
            (0, "102", "Morning", "Alex"),
            (1, "103", "Afternoon", "Taylor"),
            (2, "102", "Morning", "Jordan"),
            (3, "103", "Afternoon", "Morgan"),
            (4, "102", "Morning", "Dana"),
            (5, "103", "Afternoon", "Avery"),
        ],
    )
    pinned_today = date(2026, 10, 25)
    with patch("src.swap_routes.init_db", new=AsyncMock()):
        p1 = SwapRequestCreatePayload(
            submittedAt="2026-10-20",
            weekOf="2026-10-25",
            driver1="Alex",
            driver2="Taylor",
            driver1DayIdx=0,
            driver1Shift="Morning Shift",
            driver2DayIdx=1,
            driver2Shift="Afternoon Shift",
        )
        with (
            patch.object(
                async_db_session, "merge", wraps=async_db_session.merge
            ) as spy_merge,
            patch.object(
                async_db_session, "add", wraps=async_db_session.add
            ) as spy_add,
        ):
            res1 = await submit_swap_request_db(
                p1, async_db_session, auth_context=_MGR_CTX, today=pinned_today
            )
            assert res1.id == "SWP-101"
            assert spy_add.called
            assert not spy_merge.called

        p2 = SwapRequestCreatePayload(
            id="SWP-101",
            submittedAt="2026-10-28",
            weekOf="2026-10-25",
            driver1="Jordan",
            driver2="Morgan",
            driver1DayIdx=2,
            driver1Shift="Morning Shift",
            driver2DayIdx=3,
            driver2Shift="Afternoon Shift",
        )
        res2 = await submit_swap_request_db(
            p2, async_db_session, auth_context=_MGR_CTX, today=pinned_today
        )
        assert res2.id == "SWP-102"

        orig_flush = async_db_session.flush
        flush_attempts = 0

        async def _flaky_flush(*args, **kwargs) -> None:
            nonlocal flush_attempts
            flush_attempts += 1
            if flush_attempts == 1:
                raise IntegrityError(
                    "INSERT INTO swap_requests", {}, Exception("duplicate key")
                )
            await orig_flush(*args, **kwargs)

        p3 = SwapRequestCreatePayload(
            submittedAt="2026-10-25",
            weekOf="2026-10-25",
            driver1="Dana",
            driver2="Avery",
            driver1DayIdx=4,
            driver1Shift="Morning Shift",
            driver2DayIdx=5,
            driver2Shift="Afternoon Shift",
        )
        with (
            patch.object(async_db_session, "flush", side_effect=_flaky_flush),
            patch.object(
                async_db_session, "commit", wraps=async_db_session.commit
            ) as spy_commit,
        ):
            res3 = await submit_swap_request_db(
                p3, async_db_session, auth_context=_MGR_CTX, today=pinned_today
            )
            assert res3.id == "SWP-104"
            assert flush_attempts == 2
            # Caller-supplied session must NOT be committed prematurely by submit_swap_request_db
            assert spy_commit.await_count == 0
        await async_db_session.commit()

        listed = await list_swap_requests_db(async_db_session, auth_context=_MGR_CTX)
        assert [r.id for r in listed] == ["SWP-102", "SWP-104", "SWP-101"]


@pytest.mark.asyncio
async def test_update_swap_status_dispatches_single_email_post_commit_off_loop(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `_execute_swap_status_update` dispatches SMTP post-commit off `_bg_loop` and rejects repeat approval."""
    for env_key in (
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USER",
        "SMTP_PASSWORD",
        "SMTP_FROM",
    ):
        monkeypatch.delenv(env_key, raising=False)

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    active_sessions = 0
    loop_thread_id = threading.get_ident()
    smtp_observations: list[dict[str, object]] = []

    @asynccontextmanager
    async def _tracked_db_ctx():
        nonlocal active_sessions
        active_sessions += 1
        try:
            async with session_factory() as sess:
                yield sess
        finally:
            active_sessions -= 1

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess, driver_names=("Taylor", "Jordan"))
        seed_sess.add(
            AssignmentRecordORM(
                day_idx=2,
                week_num=1,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="103",
                shift="Morning",
                driver="Taylor",
            )
        )
        seed_sess.add(
            AssignmentRecordORM(
                day_idx=4,
                week_num=1,
                day_label="Thu 29th",
                calendar_date="2026-10-29",
                vehicle="102",
                shift="Morning",
                driver="Jordan",
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                objective_value=100.0,
                solve_time_seconds=0.5,
                grid_lookup_serialized={
                    "2|103|Morning": "Taylor",
                    "4|102|Morning": "Jordan",
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=EMAIL_SETTINGS_META_ID,
                status="SETTINGS",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "custom_driver_emails": {},
                            "smtp_config": {
                                "host": "smtp.gmail.com",
                                "port": 587,
                                "user": "dispatch@example.com",
                                "from_email": "dispatch@example.com",
                            },
                            "vehicle_crew_sizes": {"103": 1, "102": 1},
                            "driver_two_person_qualified": {},
                        }
                    )
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            SwapRequest(
                id="SWP-500",
                submittedAt="2026-10-25",
                weekOf="2026-10-25",
                driver1="Taylor",
                driver2="Jordan",
                driver1DayIdx=2,
                driver1Day="Tue 27th (W1)",
                driver1Shift="Morning Shift",
                driver1Vehicle="103",
                driver2DayIdx=4,
                driver2Day="Thu 29th (W1)",
                driver2Shift="Morning Shift",
                driver2Vehicle="102",
                openShiftRequestMode="swap",
                request_kind="swap",
                notes="Van 103 (Taylor) ⇄ Van 102 (Jordan)",
                status="Pending",
            )
        )
        await seed_sess.commit()

    def _capture_smtp(cfg, msg) -> None:
        smtp_observations.append(
            {
                "active_sessions": active_sessions,
                "thread_id": threading.get_ident(),
            }
        )

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _tracked_db_ctx),
        patch.object(
            email_service_mod, "_deliver_smtp_message", side_effect=_capture_smtp
        ),
        patch.object(email_service_mod, "_persist_email_dispatch_log_safely"),
    ):
        res = await _execute_swap_status_update(
            "SWP-500",
            SwapStatusUpdatePayload(status="Approved"),
            auth_context=_MGR_CTX,
            ephemeral_smtp_password="test-app-password",
            today=date(2026, 10, 25),
        )
        assert res.success is True
        assert res.scheduleUpdated is True
        assert res.emailSent is True
        assert sorted(res.recipients) == ["jordan@example.com", "taylor@example.com"]
        assert len(smtp_observations) == 1
        assert smtp_observations[0]["active_sessions"] == 0
        assert smtp_observations[0]["thread_id"] != loop_thread_id

        # Re-approving an already Approved swap MUST raise SwapConflictError without sending a 2nd email
        with pytest.raises(SwapConflictError, match="already 'Approved'"):
            await _execute_swap_status_update(
                "SWP-500",
                SwapStatusUpdatePayload(status="Approved"),
                auth_context=_MGR_CTX,
                ephemeral_smtp_password="test-app-password",
                today=date(2026, 10, 25),
            )
        assert len(smtp_observations) == 1

    portal_src = (Path(REPO_ROOT) / "src" / "ui" / "swap_portal_tab.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(portal_src)
    send_hub_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_send_hub_email_notification"
    ]
    assert len(send_hub_calls) == 1


# ==============================================================================
# 6. TASK 27: DB VERSION RE-CHECKS, THREAD SNAPSHOTS, WRONG-CYCLE, REVERT & FLUSH
# ==============================================================================


@pytest.mark.asyncio
async def test_swap_routes_fail_closed_on_stale_passcode_and_pin_versions_across_all_5_entrypoints(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Verifies `B2`: rotating the shared passcode or resetting a Driver PIN causes all 5
    non-manager entrypoints (`submit_swap_request_db`, `list_swap_requests_db`,
    `_execute_swap_submit`, `_execute_time_off_submit`, `_execute_list_call_out_records`)
    to fail closed with `AuthorizationError` even when explicit version args are omitted.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess, driver_names=("Alex", "Taylor"))
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={"3|102|Morning": OPEN_SHIFT_LABEL},
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    fleet = [VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2)]
    drivers = [d for d in get_default_drivers() if d.name in ("Alex", "Taylor")]
    block_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=date(2026, 10, 25)),
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={(3, "102", "Morning"): OPEN_SHIFT_LABEL},
        driver_lookup={("Alex", 3): ("OFF", "—")},
        config=SolverConfig(),
    )
    pickup_payload = SwapRequestCreatePayload(
        weekOf="2026-10-25",
        driver1="Alex",
        driver2=OPEN_SHIFTS_KEY,
        driver2DayIdx=3,
        driver2Shift="Morning",
        driver2Vehicle="102",
    )

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
    ):
        # 1. Rotate shared passcode (v1 -> v2): stale v1 driver context MUST be rejected across all 5 entrypoints
        async with session_factory() as rot_sess:
            await rotate_app_passcode(
                "new-rotated-passcode", updated_by="mgr@example.com", session=rot_sess
            )
            await rot_sess.commit()

        async with session_factory() as check_sess:
            with pytest.raises(AuthorizationError):
                await submit_swap_request_db(
                    pickup_payload, check_sess, auth_context=_ALEX_DRV_CTX
                )
            with pytest.raises(AuthorizationError):
                await list_swap_requests_db(check_sess, auth_context=_ALEX_DRV_CTX)
        with pytest.raises(AuthorizationError):
            await _execute_swap_submit(pickup_payload, auth_context=_ALEX_DRV_CTX)
        with pytest.raises(AuthorizationError):
            await _execute_time_off_submit(
                "Alex", "2026-10-25", [3], block_res, "PTO", auth_context=_ALEX_DRV_CTX
            )
        with pytest.raises(AuthorizationError):
            await _execute_list_call_out_records(auth_context=_ALEX_DRV_CTX)

        # 2. Fresh passcode v2 + stale PIN v1 after Manager PIN reset (v1 -> v2): MUST be rejected across all 5
        async with session_factory() as pin_sess:
            await reset_driver_pin(
                "Alex", reset_by="mgr@example.com", new_pin="7391", session=pin_sess
            )
            await pin_sess.commit()

        stale_pin_ctx = AuthContext.driver(
            passcode_version=2,
            driver_name="Alex",
            driver_pin_verified=True,
            driver_pin_version=1,
        )
        async with session_factory() as check_sess:
            with pytest.raises(AuthorizationError):
                await submit_swap_request_db(
                    pickup_payload, check_sess, auth_context=stale_pin_ctx
                )
            with pytest.raises(AuthorizationError):
                await list_swap_requests_db(check_sess, auth_context=stale_pin_ctx)
        with pytest.raises(AuthorizationError):
            await _execute_swap_submit(pickup_payload, auth_context=stale_pin_ctx)
        with pytest.raises(AuthorizationError):
            await _execute_time_off_submit(
                "Alex", "2026-10-25", [3], block_res, "PTO", auth_context=stale_pin_ctx
            )
        with pytest.raises(AuthorizationError):
            await _execute_list_call_out_records(auth_context=stale_pin_ctx)

        # 3. Matching v2 passcode + v2 PIN succeeds across all 5 entrypoints
        fresh_ctx = AuthContext.driver(
            passcode_version=2,
            driver_name="Alex",
            driver_pin_verified=True,
            driver_pin_version=2,
        )
        sub_res = await _execute_swap_submit(
            pickup_payload, auth_context=fresh_ctx, today=date(2026, 10, 25)
        )
        assert sub_res.status == "Pending"
        pto_res = await _execute_time_off_submit(
            "Alex",
            "2026-10-25",
            [3],
            block_res,
            "PTO",
            auth_context=fresh_ctx,
            today=date(2026, 10, 25),
        )
        assert pto_res.status == "Pending"
        assert await _execute_list_call_out_records(auth_context=fresh_ctx) == []
        async with session_factory() as ok_sess:
            listed = await list_swap_requests_db(ok_sess, auth_context=fresh_ctx)
            assert len(listed) == 2


@pytest.mark.asyncio
async def test_swap_routes_zero_foreign_session_state_reads_on_db_and_email_threads(
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verifies `H6`: `_execute_swap_status_update` resolves 2-crew vehicles from DB `id=5` /
    `VehicleSpec` and delivers emails off-loop using DB `id=5` email/SMTP snapshots with
    ZERO foreign `st.session_state` reads or writes.
    """
    for env_key in (
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USER",
        "SMTP_PASSWORD",
        "SMTP_FROM",
    ):
        monkeypatch.delenv(env_key, raising=False)

    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async with session_factory() as seed_sess:
        await _seed_basic_roster(
            seed_sess, driver_names=("Alex", "Taylor"), vehicle_ids=("101",)
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "2|101|Morning": "Taylor",
                    f"2|101|Morning{SEAT_2_SUFFIX}": OPEN_SHIFT_LABEL,
                },
                driver_lookup_serialized={"Taylor|2": ["Morning", "101"]},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            AssignmentRecordORM(
                day_idx=2,
                week_num=1,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="101",
                shift="Morning",
                driver="Taylor",
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=EMAIL_SETTINGS_META_ID,
                status="SETTINGS",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "custom_driver_emails": {"Alex": "alex.db@fleet.example"},
                            "smtp_config": {
                                "host": "smtp.db.example",
                                "port": 587,
                                "user": "ops@fleet.example",
                                "from_email": "ops@fleet.example",
                            },
                            "vehicle_crew_sizes": {"101": 2},
                            "driver_two_person_qualified": {
                                "Alex": True,
                                "Taylor": True,
                            },
                        }
                    )
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            SwapRequest(
                id="SWP-101",
                submittedAt="2026-10-25",
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver1DayIdx=None,
                driver2DayIdx=2,
                driver2Shift="Morning",
                driver2Vehicle="101",
                openShiftRequestMode="pickup",
                request_kind="pickup",
                notes="Claim open Seat 2",
                status="Pending",
            )
        )
        await seed_sess.commit()

    # Simulate _bg_loop by setting owner thread ID to a DIFFERENT thread!
    isolated = install_thread_isolated_session_state(
        monkeypatch,
        initial={
            "custom_driver_emails": {"Alex": "wrong-thread@example.com"},
            "vehicle_crew_sizes": {"101": 1},
        },
        fail_on_foreign_write=True,
    )
    object.__setattr__(isolated, "_owner_thread_id", threading.get_ident() + 999_999)

    sent_cfg: list[dict[str, object]] = []

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
        patch.object(
            email_service_mod,
            "_deliver_smtp_message",
            side_effect=lambda cfg, msg: sent_cfg.append(dict(cfg)),
        ),
        patch.object(email_service_mod, "_persist_email_dispatch_log_safely"),
    ):
        res = await _execute_swap_status_update(
            "SWP-101",
            SwapStatusUpdatePayload(status="Approved"),
            auth_context=_MGR_CTX,
            ephemeral_smtp_password="ephemeral-pw",
            today=date(2026, 10, 25),
        )

    assert res.scheduleUpdated is True
    assert res.emailSent is True
    assert res.recipients == ["alex.db@fleet.example"]
    assert len(sent_cfg) == 1
    assert sent_cfg[0]["host"] == "smtp.db.example"
    assert isolated.foreign_reads == []
    assert isolated.foreign_writes == []

    # Verify Seat 2 on Van 101 was resolved from DB id=5 (not st.session_state)
    async with session_factory() as verify_sess:
        rows = (await verify_sess.execute(select(AssignmentRecordORM))).scalars().all()
        assert {(r.vehicle, r.shift, r.driver) for r in rows} == {
            ("101", "Morning", "Taylor"),
            ("101", f"Morning{SEAT_2_SUFFIX}", "Alex"),
        }


@pytest.mark.asyncio
async def test_wrong_cycle_refusal_and_effective_week_of_resolution(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Verifies `H9`:
    1. `apply_swap_to_schedule_db` and `revert_swap_from_schedule_db` refuse `weekOf != primary_week_of`.
    2. `_execute_swap_status_update` resolves `effective_week_of` from `payload.request` when
       `swap_orm` does not yet exist, refusing missing blocks and routing stacked blocks cleanly.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    drivers = [d for d in get_default_drivers() if d.name in ("Alex", "Taylor")]
    stacked_cd = CycleDateConfig(week1_start=date(2026, 11, 8))
    stacked_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=stacked_cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={(1, "102", "Morning"): OPEN_SHIFT_LABEL},
        driver_lookup={("Alex", 1): ("OFF", "—")},
        config=SolverConfig(),
    )

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess, driver_names=("Alex", "Taylor"))
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={"1|102|Morning": OPEN_SHIFT_LABEL},
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED_BLOCKS (1)",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "blocks": [
                                _serialize_schedule_result(
                                    stacked_res, block_label="Nov 8"
                                )
                            ]
                        }
                    )
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    wrong_cycle_swap = SwapRequest(
        id="SWP-OLD",
        submittedAt="2026-10-25",
        weekOf="2026-09-01",
        driver1="Alex",
        driver2=OPEN_SHIFTS_KEY,
        driver1DayIdx=None,
        driver2DayIdx=1,
        driver2Shift="Morning",
        driver2Vehicle="102",
        openShiftRequestMode="pickup",
        request_kind="pickup",
        notes="Archived cycle",
        status="Pending",
    )

    async with session_factory() as check_sess:
        with pytest.raises(LookupError, match="does not match the live primary cycle"):
            await apply_swap_to_schedule_db(check_sess, wrong_cycle_swap)
        with pytest.raises(LookupError, match="does not match the live primary cycle"):
            await revert_swap_from_schedule_db(check_sess, wrong_cycle_swap)

    # Create-on-update targeting missing archived weekOf MUST raise LookupError (not mutate primary!)
    missing_payload = SwapStatusUpdatePayload(
        status="Approved",
        request=SwapRequestCreatePayload(
            weekOf="2026-09-01",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver2DayIdx=1,
            driver2Shift="Morning",
            driver2Vehicle="102",
        ),
    )
    stacked_payload = SwapStatusUpdatePayload(
        status="Approved",
        request=SwapRequestCreatePayload(
            weekOf="2026-11-08",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver2DayIdx=1,
            driver2Shift="Morning",
            driver2Vehicle="102",
        ),
    )

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
        patch.object(
            swap_routes_mod,
            "send_status_notification_email",
            return_value={"sent": False, "recipients": [], "error": None},
        ),
    ):
        with pytest.raises(LookupError, match="2026-09-01"):
            await _execute_swap_status_update(
                "SWP-NEW-MISS",
                missing_payload,
                auth_context=_MGR_CTX,
                today=date(2026, 10, 25),
            )

        # Create-on-update targeting existing stacked block (2026-11-08) routes to stacked block cleanly
        stk_out = await _execute_swap_status_update(
            "SWP-NEW-STK",
            stacked_payload,
            auth_context=_MGR_CTX,
            today=date(2026, 10, 25),
        )
        assert stk_out.status == "Approved"
        assert stk_out.scheduleUpdated is True

    # Primary active assignments remain untouched!
    async with session_factory() as verify_sess:
        primary_assigns = (
            (await verify_sess.execute(select(AssignmentRecordORM))).scalars().all()
        )
        assert primary_assigns == []


@pytest.mark.asyncio
async def test_approved_to_pending_revert_enforces_occupant_and_double_booking_guards(
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `D-008` / `H9`:
    1. Clean `Approved -> Pending` revert (`allow_revert=True`) restores original assignments.
    2. Revert refuses occupant conflict (`SwapConflictError`) when another driver now holds the slot.
    3. Revert refuses same-day double-booking (`SwapConflictError`) when original driver took another shift.
    """
    await _seed_basic_roster(
        async_db_session, driver_names=("Alex", "Taylor", "Jordan")
    )
    async_db_session.add_all(
        [
            AssignmentRecordORM(
                day_idx=2,
                week_num=1,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="102",
                shift="Morning",
                driver="Alex",
            ),
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "2|102|Morning": "Alex",
                    "2|103|Morning": OPEN_SHIFT_LABEL,
                },
                driver_lookup_serialized={"Alex|2": ["Morning", "102"]},
                saved_at=datetime.now(UTC),
            ),
        ]
    )
    await async_db_session.commit()

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(
            swap_routes_mod,
            "send_status_notification_email",
            return_value={"sent": False, "recipients": [], "error": None},
        ),
    ):
        # 1. Submit & approve 1-way giveaway (Alex -> Taylor on day 2 Van 102 Morning)
        created = await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Alex",
                driver2="Taylor",
                driver1DayIdx=2,
                driver1Shift="Morning",
                driver1Vehicle="102",
                openShiftRequestMode="giveaway",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=date(2026, 10, 25),
        )
        await update_swap_status_db(
            created.id,
            SwapStatusUpdatePayload(status="Approved"),
            async_db_session,
            auth_context=_MGR_CTX,
            today=date(2026, 10, 25),
        )
        await async_db_session.commit()

        # 2. If Alex picked up Van 103 on day 2 in the meantime -> reverting giveaway MUST raise double-booking conflict!
        async_db_session.add(
            AssignmentRecordORM(
                day_idx=2,
                week_num=1,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="103",
                shift="Morning",
                driver="Alex",
            )
        )
        await async_db_session.commit()

        with pytest.raises(SwapConflictError, match="same-day double-booking"):
            await update_swap_status_db(
                created.id,
                SwapStatusUpdatePayload(status="Pending"),
                async_db_session,
                auth_context=_MGR_CTX,
                allow_revert=True,
            )
        await async_db_session.rollback()

        # Remove Alex's extra shift, then replace Taylor on Van 102 with Jordan -> occupant conflict!
        extra_745 = (
            await async_db_session.execute(
                select(AssignmentRecordORM).where(AssignmentRecordORM.vehicle == "103")
            )
        ).scalar_one()
        await async_db_session.delete(extra_745)
        slot_731 = (
            await async_db_session.execute(
                select(AssignmentRecordORM).where(AssignmentRecordORM.vehicle == "102")
            )
        ).scalar_one()
        slot_731.driver = "Jordan"
        await async_db_session.commit()

        with pytest.raises(SwapConflictError, match="occupied by 'Jordan'"):
            await update_swap_status_db(
                created.id,
                SwapStatusUpdatePayload(status="Pending"),
                async_db_session,
                auth_context=_MGR_CTX,
                allow_revert=True,
            )
        await async_db_session.rollback()

        # 3. Restore Taylor on Van 102 -> clean Approved -> Pending revert succeeds and restores Alex
        slot_731 = (
            await async_db_session.execute(
                select(AssignmentRecordORM).where(AssignmentRecordORM.vehicle == "102")
            )
        ).scalar_one()
        slot_731.driver = "Taylor"
        await async_db_session.commit()

        reverted = await update_swap_status_db(
            created.id,
            SwapStatusUpdatePayload(status="Pending"),
            async_db_session,
            auth_context=_MGR_CTX,
            allow_revert=True,
        )
        await async_db_session.commit()
        assert reverted.status == "Pending"
        assert reverted.scheduleUpdated is True
        slot_731_after = (
            await async_db_session.execute(
                select(AssignmentRecordORM).where(AssignmentRecordORM.vehicle == "102")
            )
        ).scalar_one()
        assert slot_731_after.driver == "Alex"


@pytest.mark.asyncio
async def test_caller_owned_session_never_commits_prematurely_across_submit_and_update(
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `M9`: `submit_swap_request_db` and `update_swap_status_db` flush rather than
    commit when given a caller-owned `AsyncSession`, allowing atomic rollback or single commit.
    """
    await _seed_basic_roster(async_db_session, driver_names=("Alex", "Taylor"))
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            grid_lookup_serialized={"4|102|Morning": OPEN_SHIFT_LABEL},
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    await async_db_session.commit()

    payload = SwapRequestCreatePayload(
        weekOf="2026-10-25",
        driver1="Alex",
        driver2=OPEN_SHIFTS_KEY,
        driver2DayIdx=4,
        driver2Shift="Morning",
        driver2Vehicle="102",
    )

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(
            async_db_session, "commit", wraps=async_db_session.commit
        ) as spy_commit,
    ):
        created = await submit_swap_request_db(
            payload,
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=date(2026, 10, 25),
        )
        approved = await update_swap_status_db(
            created.id,
            SwapStatusUpdatePayload(status="Approved"),
            async_db_session,
            auth_context=_MGR_CTX,
            dispatch_email=False,
            today=date(2026, 10, 25),
        )
        assert approved.status == "Approved"
        assert spy_commit.await_count == 0

        # Caller rollback undoes BOTH the swap row AND the schedule assignment atomically!
        await async_db_session.rollback()

    assert await async_db_session.get(SwapRequest, created.id) is None
    assert (
        await async_db_session.execute(select(AssignmentRecordORM))
    ).scalars().all() == []


@pytest.mark.asyncio
async def test_update_swap_status_db_defaults_to_no_smtp_and_rejects_in_transaction_dispatch(
    async_db_session: AsyncSession,
) -> None:
    """
    Verifies `update_swap_status_db()` defaults to `dispatch_email=False` (performing zero
    SMTP network I/O or `EmailDispatchLogORM` commits inside an uncommitted caller transaction)
    and rejects explicit `dispatch_email=True` while `session.in_transaction()` is active.
    """
    await _seed_basic_roster(async_db_session, driver_names=("Alex", "Taylor"))
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            grid_lookup_serialized={"4|102|Morning": OPEN_SHIFT_LABEL},
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    await async_db_session.commit()

    payload = SwapRequestCreatePayload(
        weekOf="2026-10-25",
        driver1="Alex",
        driver2=OPEN_SHIFTS_KEY,
        driver2DayIdx=4,
        driver2Shift="Morning",
        driver2Vehicle="102",
    )

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(
            swap_routes_mod,
            "send_status_notification_email",
            side_effect=AssertionError(
                "SMTP must not execute inside an uncommitted transaction"
            ),
        ) as spy_smtp,
    ):
        created = await submit_swap_request_db(
            payload,
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=date(2026, 10, 25),
        )
        # Default dispatch_email (omitted) MUST NOT trigger SMTP or commit email logs
        approved = await update_swap_status_db(
            created.id,
            SwapStatusUpdatePayload(status="Approved"),
            async_db_session,
            auth_context=_MGR_CTX,
            today=date(2026, 10, 25),
        )
        assert approved.status == "Approved"
        assert approved.emailSent is False
        assert async_db_session.in_transaction() is True
        assert spy_smtp.call_count == 0
        assert (
            await async_db_session.execute(select(EmailDispatchLogORM))
        ).scalars().all() == []

        # Caller rollback undoes everything cleanly with zero emails dispatched
        await async_db_session.rollback()

        # Re-create and explicitly pass dispatch_email=True while transaction is open -> RuntimeError
        created_again = await submit_swap_request_db(
            payload,
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=date(2026, 10, 25),
        )
        assert async_db_session.in_transaction() is True
        with pytest.raises(RuntimeError, match="uncommitted caller transaction"):
            await update_swap_status_db(
                created_again.id,
                SwapStatusUpdatePayload(status="Approved"),
                async_db_session,
                auth_context=_MGR_CTX,
                dispatch_email=True,
                today=date(2026, 10, 25),
            )
        assert spy_smtp.call_count == 0
        await async_db_session.rollback()


@pytest.mark.asyncio
async def test_execute_swap_status_update_case2_locks_meta1_before_meta3_and_syncs_mirror(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Verifies `D-008` canonical lock order in `_execute_swap_status_update()` Case 2 (primary cycle):
    `ActiveScheduleMetadataORM(id=1)` is queried/locked strictly BEFORE `ActiveScheduleMetadataORM(id=3)`
    on both approval and revert, while keeping the stacked mirror block synchronized.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    cycle_dates = CycleDateConfig(week1_start=date(2026, 10, 25))
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=1, crew_size=1),
        VehicleSpec(vehicle_id="103", status="Active", shifts_per_day=1, crew_size=1),
    ]
    drivers = [d for d in get_default_drivers() if d.name in ("Alex", "Taylor")]
    mirror_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=10.0,
        solve_time_seconds=0.1,
        assignments=[
            AssignmentRecord(
                day_idx=2,
                week_num=1,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="102",
                shift="Morning",
                driver="Alex",
            ),
            AssignmentRecord(
                day_idx=4,
                week_num=1,
                day_label="Thu 29th",
                calendar_date="2026-10-29",
                vehicle="103",
                shift="Morning",
                driver="Taylor",
            ),
        ],
        grid_lookup={(2, "102", "Morning"): "Alex", (4, "103", "Morning"): "Taylor"},
        driver_lookup={},
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cycle_dates,
        config=SolverConfig(),
    )
    mirror_block = _serialize_schedule_result(mirror_res, block_label="Primary Mirror")

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess, driver_names=("Alex", "Taylor"))
        seed_sess.add(
            AssignmentRecordORM(
                day_idx=2,
                week_num=1,
                day_label="Tue 27th",
                calendar_date="2026-10-27",
                vehicle="102",
                shift="Morning",
                driver="Alex",
            )
        )
        seed_sess.add(
            AssignmentRecordORM(
                day_idx=4,
                week_num=1,
                day_label="Thu 29th",
                calendar_date="2026-10-29",
                vehicle="103",
                shift="Morning",
                driver="Taylor",
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "2|102|Morning": "Alex",
                    "4|103|Morning": "Taylor",
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED_BLOCKS (1)",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps({"blocks": [mirror_block]})
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            SwapRequest(
                id="SWP-LOCK-1",
                submittedAt="2026-10-25",
                weekOf="2026-10-25",
                driver1="Alex",
                driver2="Taylor",
                driver1Day="Tue 27th",
                driver2Day="Thu 29th",
                driver1DayIdx=2,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="103",
                request_kind="swap",
                openShiftRequestMode="swap",
                status="Pending",
            )
        )
        await seed_sess.commit()

    meta_access_order: list[int] = []

    def _trace_meta_queries(
        _conn: object,
        _cursor: object,
        statement: str,
        parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        sql_up = " ".join(statement.upper().split())
        if "ACTIVE_SCHEDULE_METADATA" not in sql_up or not sql_up.startswith("SELECT "):
            return
        param_vals = (
            list(parameters.values())
            if isinstance(parameters, dict)
            else list(parameters)
            if isinstance(parameters, (list, tuple))
            else []
        )
        for val in param_vals:
            if val in (1, STACKED_BLOCKS_META_ID):
                meta_access_order.append(int(val))
                break

    event.listen(
        async_db_engine.sync_engine, "before_cursor_execute", _trace_meta_queries
    )
    try:
        with (
            patch.object(swap_routes_mod, "init_db", AsyncMock()),
            patch.object(swap_routes_mod, "get_db_session", _db_ctx),
            patch.object(
                swap_routes_mod,
                "send_status_notification_email",
                return_value={"sent": False, "recipients": [], "error": None},
            ),
        ):
            # 1. Primary approval: meta:1 strictly before meta:3
            meta_access_order.clear()
            approved = await _execute_swap_status_update(
                "SWP-LOCK-1",
                SwapStatusUpdatePayload(status="Approved"),
                auth_context=_MGR_CTX,
                today=date(2026, 10, 25),
            )
            assert approved.status == "Approved"
            assert approved.scheduleUpdated is True
            assert meta_access_order[0] == 1
            assert set(meta_access_order[1:]) == {STACKED_BLOCKS_META_ID}

            # 2. Primary revert: meta:1 strictly before meta:3
            meta_access_order.clear()
            reverted = await _execute_swap_status_update(
                "SWP-LOCK-1",
                SwapStatusUpdatePayload(status="Pending"),
                auth_context=_MGR_CTX,
                allow_revert=True,
                today=date(2026, 10, 25),
            )
            assert reverted.status == "Pending"
            assert reverted.scheduleUpdated is True
            assert meta_access_order[0] == 1
            assert set(meta_access_order[1:]) == {STACKED_BLOCKS_META_ID}
    finally:
        event.remove(
            async_db_engine.sync_engine, "before_cursor_execute", _trace_meta_queries
        )

    # Confirm both primary (id=1) and mirror (id=3) are back to original occupants after revert
    async with session_factory() as verify_sess:
        meta1 = await verify_sess.get(ActiveScheduleMetadataORM, 1)
        meta3 = await verify_sess.get(ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID)
        assert meta1 is not None and meta3 is not None
        assert meta1.grid_lookup_serialized.get("2|102|Morning") == "Alex"
        assert meta1.grid_lookup_serialized.get("4|103|Morning") == "Taylor"
        raw_blocks = json.loads(meta3.grid_lookup_serialized[PAYLOAD_JSON_KEY])[
            "blocks"
        ]
        mirror_after = _deserialize_schedule_result(raw_blocks[0])
        assert mirror_after.grid_lookup[(2, "102", "Morning")] == "Alex"
        assert mirror_after.grid_lookup[(4, "103", "Morning")] == "Taylor"


@pytest.mark.asyncio
async def test_slot_vehicle_fallback_uses_live_custom_fleet_not_hardcoded_731(
    async_db_session: AsyncSession,
) -> None:
    """Task 3: Slot vehicle fallback derives from live DB/schedule fleet instead of hardcoded '102'."""
    async_db_session.add_all(
        [
            VehicleSpecORM(
                vehicle_id="801", status="Grounded", shifts_per_day=2, display_order=0
            ),
            VehicleSpecORM(
                vehicle_id="802", status="Active", shifts_per_day=2, display_order=1
            ),
            DriverProfileORM.from_domain(
                DriverProfile(
                    name="Alex",
                    shift_type="Morning",
                    status="Active",
                    avail_days_per_wk=7,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    preferred_vehicles=["802"],
                    available_weekdays=[0, 1, 2, 3, 4, 5, 6],
                    unavailable_days=[],
                )
            ),
        ]
    )
    await async_db_session.flush()
    async_db_session.add_all(
        [
            AssignmentRecordORM(
                day_idx=0,
                week_num=1,
                day_label="Sun 25th",
                calendar_date="2026-10-25",
                vehicle="802",
                shift="Morning",
                driver="Alex",
            ),
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={"0|802|Morning": "Alex"},
                driver_lookup_serialized={"Alex|0": ["Morning", "802"]},
                saved_at=datetime.now(UTC),
            ),
        ]
    )
    await async_db_session.commit()

    meta1 = await async_db_session.get(ActiveScheduleMetadataORM, 1)
    resolved_db = await swap_routes_mod._resolve_slot_vehicle(
        async_db_session,
        day_idx=0,
        raw_shift="Morning",
        entity_name="OPEN SHIFTS",
        explicit_vehicle="",
        meta_orm=meta1,
    )
    assert resolved_db == "802"

    custom_fleet = [
        VehicleSpec(vehicle_id="801", status="Grounded", shifts_per_day=2),
        VehicleSpec(vehicle_id="802", status="Active", shifts_per_day=2),
    ]
    resolved_grid_veh, resolved_grid_shift = (
        swap_routes_mod._resolve_slot_veh_and_shift_key(
            grid_mut={(0, "802", "Morning"): "Alex"},
            fleet=custom_fleet,
            day_idx=0,
            shift_label_str="Morning",
            ent_name="OPEN SHIFTS",
            explicit_v="",
        )
    )
    assert (resolved_grid_veh, resolved_grid_shift) == ("802", "Morning")

    with pytest.raises(ValueError, match="no vehicles exist in the live fleet"):
        swap_routes_mod._resolve_slot_veh_and_shift_key(
            grid_mut={},
            fleet=[],
            day_idx=0,
            shift_label_str="Morning",
            ent_name="OPEN SHIFTS",
            explicit_v="",
        )


@pytest.mark.asyncio
async def test_mark_slot_called_out_excused_categories_and_parity_validation(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies `_execute_mark_slot_called_out` persists excused categories and enforces parity."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess)
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "1|102|Morning": "Alex",
                    "2|102|Morning": "Alex",
                    "3|103|Afternoon": "Taylor",
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
    ):
        # 1. Default unexcused call-out
        unexcused_res = await _execute_mark_slot_called_out(
            1,
            "102",
            "Morning",
            "Alex",
            notes="No-show",
            auth_context=_MGR_CTX,
        )
        assert unexcused_res.isExcused is False
        assert unexcused_res.incidentCategory == "unexcused_callout"

        # 2. Explicit excused sick call-out
        excused_sick_res = await _execute_mark_slot_called_out(
            2,
            "102",
            "Morning",
            "Alex",
            is_excused=True,
            incident_category="excused_sick",
            notes="Doctor note",
            auth_context=_MGR_CTX,
        )
        assert excused_sick_res.isExcused is True
        assert excused_sick_res.incidentCategory == "excused_sick"

        # 3. Excused without explicit category defaults to excused_other
        excused_default_res = await _execute_mark_slot_called_out(
            3,
            "103",
            "Afternoon",
            "Taylor",
            is_excused=True,
            notes="Approved emergency",
            auth_context=_MGR_CTX,
        )
        assert excused_default_res.isExcused is True
        assert excused_default_res.incidentCategory == "excused_other"

        # 4. Parity violations must raise ValueError before touching DB
        with pytest.raises(ValueError, match="unexcused_callout"):
            await _execute_mark_slot_called_out(
                1,
                "102",
                "Morning",
                "Alex",
                is_excused=False,
                incident_category="excused_sick",
                auth_context=_MGR_CTX,
            )
        with pytest.raises(ValueError, match="excused"):
            await _execute_mark_slot_called_out(
                1,
                "102",
                "Morning",
                "Alex",
                is_excused=True,
                incident_category="unexcused_callout",
                auth_context=_MGR_CTX,
            )
        with pytest.raises(ValueError, match="excused"):
            await _execute_mark_slot_called_out(
                1,
                "102",
                "Morning",
                "Alex",
                is_excused=True,
                incident_category="excused_tardy",
                auth_context=_MGR_CTX,
            )


@pytest.mark.asyncio
async def test_update_call_out_excused_one_click_toggle_and_grid_only_upsert(
    async_db_engine: AsyncEngine,
) -> None:
    """Verifies row-locked 1-click excused toggle by ID and grid-only natural-key upsert fallback."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess)
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={"1|102|Morning": "Alex"},
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
    ):
        created = await _execute_mark_slot_called_out(
            1,
            "102",
            "Morning",
            "Alex",
            notes="Initial unexcused",
            auth_context=_MGR_CTX,
        )
        assert created.isExcused is False
        assert created.incidentCategory == "unexcused_callout"

        # 1-click reclassify to excused_sick by ID
        toggled_on = await swap_routes_mod._execute_update_call_out_excused(
            created.id,
            is_excused=True,
            incident_category="excused_sick",
            auth_context=_MGR_CTX,
        )
        assert toggled_on.id == created.id
        assert toggled_on.isExcused is True
        assert toggled_on.incidentCategory == "excused_sick"
        assert toggled_on.notes == "Initial unexcused"

        # 1-click reclassify back to unexcused via public wrapper
        toggled_off = await swap_routes_mod.update_call_out_excused(
            created.id,
            is_excused=False,
            auth_context=_MGR_CTX,
        )
        assert toggled_off.id == created.id
        assert toggled_off.isExcused is False
        assert toggled_off.incidentCategory == "unexcused_callout"

        # Missing record_id raises LookupError
        with pytest.raises(LookupError, match="999999"):
            await swap_routes_mod._execute_update_call_out_excused(
                999999,
                is_excused=True,
                incident_category="excused_other",
                auth_context=_MGR_CTX,
            )

        # Grid-only call-out upsert fallback (id=None) materializes a new DB row cleanly
        upserted = await swap_routes_mod._execute_update_call_out_excused(
            None,
            is_excused=True,
            incident_category="excused_pto",
            calendar_date="2026-10-28",
            driver_name="Taylor",
            vehicle_id="103",
            shift="Afternoon",
            day_idx=3,
            day_label="Wed 28th",
            week_of="2026-10-25",
            notes="Grid-only call-out reclassified",
            auth_context=_MGR_CTX,
        )
        assert upserted.id > 0
        assert upserted.driver == "Taylor"
        assert upserted.isExcused is True
        assert upserted.incidentCategory == "excused_pto"

        # Repeating natural-key upsert updates existing row without creating duplicate
        updated_again = await swap_routes_mod._execute_update_call_out_excused(
            None,
            is_excused=False,
            calendar_date="2026-10-28",
            driver_name="taylor",
            vehicle_id="103",
            shift="Afternoon",
            auth_context=_MGR_CTX,
        )
        assert updated_again.id == upserted.id
        assert updated_again.isExcused is False
        assert updated_again.incidentCategory == "unexcused_callout"

    async with session_factory() as verify_sess:
        all_rows = (await verify_sess.execute(select(CallOutRecordORM))).scalars().all()
        assert len(all_rows) == 2


@pytest.mark.asyncio
async def test_mark_slot_called_out_rejects_stale_overwrite_and_reclassify_guards_expected_state(
    async_db_engine: AsyncEngine,
) -> None:
    """Rejects repeat/conflicting call-out writes by default and checks expected state on reclassification."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess)
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "1|102|Morning": "Alex",
                    "2|103|Afternoon": "Taylor",
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
    ):
        # 1. Retained excused call-out cannot be silently overwritten by stale Unexcused submit
        retained = await _execute_mark_slot_called_out(
            1,
            "102",
            "Morning",
            "Alex",
            vacate_to_open=False,
            is_excused=True,
            incident_category="excused_sick",
            notes="Doctor note",
            auth_context=_MGR_CTX,
        )
        with pytest.raises(ValueError, match="already logged"):
            await _execute_mark_slot_called_out(
                1,
                "102",
                "Morning",
                "Alex",
                vacate_to_open=False,
                is_excused=False,
                auth_context=_MGR_CTX,
            )

        # 2. Vacated excused call-out also rejects stale repeat submit
        vacated = await _execute_mark_slot_called_out(
            2,
            "103",
            "Afternoon",
            "Taylor",
            vacate_to_open=True,
            is_excused=True,
            incident_category="excused_pto",
            auth_context=_MGR_CTX,
        )
        with pytest.raises(ValueError, match="already logged"):
            await _execute_mark_slot_called_out(
                2,
                "103",
                "Afternoon",
                "Taylor",
                vacate_to_open=True,
                is_excused=False,
                auth_context=_MGR_CTX,
            )

        # Verify DB rows were untouched by both rejected submits
        async with session_factory() as check_sess:
            co1 = await check_sess.get(CallOutRecordORM, retained.id)
            co2 = await check_sess.get(CallOutRecordORM, vacated.id)
            assert co1 is not None
            assert co1.is_excused is True
            assert co1.incident_category == "excused_sick"
            assert co1.vacated_to_open is False
            assert co2 is not None
            assert co2.is_excused is True
            assert co2.incident_category == "excused_pto"
            assert co2.vacated_to_open is True

        # 3. Deliberate reclassification with matching expected_is_excused succeeds; stale second session fails
        reclassified = await swap_routes_mod._execute_update_call_out_excused(
            retained.id,
            is_excused=False,
            incident_category="unexcused_callout",
            expected_is_excused=True,
            auth_context=_MGR_CTX,
        )
        assert reclassified.isExcused is False
        assert reclassified.incidentCategory == "unexcused_callout"

        with pytest.raises(ValueError, match="already updated|changed"):
            await swap_routes_mod._execute_update_call_out_excused(
                retained.id,
                is_excused=False,
                incident_category="unexcused_callout",
                expected_is_excused=True,
                auth_context=_MGR_CTX,
            )


@pytest.mark.asyncio
async def test_callout_optional_cancellation_details_validation_persistence_and_reclassify(
    async_db_engine: AsyncEngine,
) -> None:
    """Task 14: Validates optional scheduled_start_time, cancelled_at, and notice_minutes on call-outs."""
    from zoneinfo import ZoneInfo

    pt_tz = ZoneInfo("America/Los_Angeles")
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async with session_factory() as seed_sess:
        await _seed_basic_roster(seed_sess)
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "1|102|Morning": "Alex",
                    "2|102|Morning": "Alex",
                    "3|103|Afternoon": "Taylor",
                    "4|103|Afternoon": "Taylor",
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    sched_pt = datetime(2026, 10, 27, 6, 0, tzinfo=pt_tz)
    canc_pt = datetime(2026, 10, 27, 5, 15, tzinfo=pt_tz)
    sched_utc = sched_pt.astimezone(UTC)
    canc_utc = canc_pt.astimezone(UTC)

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
    ):
        # 1. Legacy positional call without details -> all optional timing fields remain None (unknown != 0)
        legacy_co = await _execute_mark_slot_called_out(
            1,
            "102",
            "Morning",
            "Alex",
            None,
            False,
            "Legacy quick log",
            auth_context=_MGR_CTX,
        )
        assert legacy_co.scheduledStartTime is None
        assert legacy_co.cancelledAt is None
        assert legacy_co.noticeMinutes is None
        assert legacy_co.vacatedToOpen is False

        # 2. Explicit zero notice (0 != None) with retained attribution
        zero_notice_co = await _execute_mark_slot_called_out(
            2,
            "102",
            "Morning",
            "Alex",
            vacate_to_open=False,
            notes="Called at shift start",
            scheduled_start_time=sched_pt,
            cancelled_at=sched_pt,
            notice_minutes=0,
            auth_context=_MGR_CTX,
        )
        assert zero_notice_co.noticeMinutes == 0
        assert zero_notice_co.scheduledStartTime == sched_utc
        assert zero_notice_co.cancelledAt == sched_utc
        assert zero_notice_co.vacatedToOpen is False

        # 3. Positive notice + PT-aware instants normalized to UTC with vacated attribution
        vacated_co = await _execute_mark_slot_called_out(
            3,
            "103",
            "Afternoon",
            "Taylor",
            vacate_to_open=True,
            is_excused=True,
            incident_category="excused_sick",
            notes="Called 45m early",
            scheduled_start_time=sched_pt,
            cancelled_at=canc_pt,
            notice_minutes=45,
            auth_context=_MGR_CTX,
        )
        assert vacated_co.vacatedToOpen is True
        assert vacated_co.scheduledStartTime == sched_utc
        assert vacated_co.cancelledAt == canc_utc
        assert vacated_co.noticeMinutes == 45
        assert vacated_co.isExcused is True
        assert vacated_co.incidentCategory == "excused_sick"

        # 4. Auto-derive notice_minutes when both timestamps are provided and notice_minutes is omitted
        derived_co = await _execute_mark_slot_called_out(
            4,
            "103",
            "Afternoon",
            "Taylor",
            vacate_to_open=True,
            scheduled_start_time=sched_pt,
            cancelled_at=canc_pt,
            auth_context=_MGR_CTX,
        )
        assert derived_co.noticeMinutes == 45
        assert derived_co.scheduledStartTime == sched_utc
        assert derived_co.cancelledAt == canc_utc

        # 5. Reject negative notice_minutes and naive datetimes with ValueError
        with pytest.raises(ValueError, match="notice_minutes"):
            await _execute_mark_slot_called_out(
                1,
                "102",
                "Morning",
                "Alex",
                notice_minutes=-5,
                auth_context=_MGR_CTX,
            )
        with pytest.raises(ValueError, match="timezone-aware"):
            await _execute_mark_slot_called_out(
                1,
                "102",
                "Morning",
                "Alex",
                scheduled_start_time=datetime(2026, 10, 27, 6, 0),
                auth_context=_MGR_CTX,
            )
        with pytest.raises(ValueError, match="timezone-aware"):
            await _execute_mark_slot_called_out(
                1,
                "102",
                "Morning",
                "Alex",
                cancelled_at=datetime(2026, 10, 27, 5, 30),
                auth_context=_MGR_CTX,
            )

        # 6. 1-click reclassification without timing args MUST preserve existing timing details
        reclassified = await swap_routes_mod.update_call_out_excused(
            vacated_co.id,
            is_excused=False,
            expected_is_excused=True,
            auth_context=_MGR_CTX,
        )
        assert reclassified.isExcused is False
        assert reclassified.incidentCategory == "unexcused_callout"
        assert reclassified.scheduledStartTime == sched_utc
        assert reclassified.cancelledAt == canc_utc
        assert reclassified.noticeMinutes == 45

        # Reclassification with stale expected_is_excused still raises AttendanceConflictError
        with pytest.raises(swap_routes_mod.AttendanceConflictError):
            await swap_routes_mod.update_call_out_excused(
                vacated_co.id,
                is_excused=True,
                incident_category="excused_pto",
                expected_is_excused=True,
                auth_context=_MGR_CTX,
            )

        # Updating optional timing details via update_call_out_excused works and validates negative values
        with pytest.raises(ValueError, match="notice_minutes"):
            await swap_routes_mod.update_call_out_excused(
                legacy_co.id,
                is_excused=False,
                notice_minutes=-1,
                auth_context=_MGR_CTX,
            )
        enriched = await swap_routes_mod.update_call_out_excused(
            legacy_co.id,
            is_excused=True,
            incident_category="excused_other",
            scheduled_start_time=sched_pt,
            cancelled_at=canc_pt,
            notice_minutes=30,
            auth_context=_MGR_CTX,
        )
        assert enriched.scheduledStartTime == sched_utc
        assert enriched.cancelledAt == canc_utc
        assert enriched.noticeMinutes == 30

        # 7. Manager listing round-trips all fields cleanly from DB
        mgr_list = await swap_routes_mod._execute_list_call_out_records(
            auth_context=_MGR_CTX
        )
        by_id = {r.id: r for r in mgr_list}
        assert by_id[zero_notice_co.id].noticeMinutes == 0
        assert by_id[vacated_co.id].noticeMinutes == 45
        assert by_id[vacated_co.id].scheduledStartTime == sched_utc
        assert by_id[vacated_co.id].cancelledAt == canc_utc
        assert by_id[enriched.id].noticeMinutes == 30


# ---------------------------------------------------------------------------
# REM-03 High #3 (AB-BA row-lock order) + Nit #2 (category-aware superseded edits)
# ---------------------------------------------------------------------------

_SIB_DATE = "2026-10-26"
_SIB_OLD_TS = datetime(2020, 1, 6, 10, 0, tzinfo=UTC)
_SIB_WIN_TS = datetime(2020, 1, 6, 11, 0, tzinfo=UTC)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _sibling_row_values(
    *, row_id: int, vehicle: str, is_excused: bool, category: str, ts: datetime
) -> dict[str, Any]:
    return {
        "id": row_id,
        "week_of": "2026-10-25",
        "day_idx": 1,
        "day_label": "Mon 26th",
        "calendar_date": _SIB_DATE,
        "vehicle": vehicle,
        "shift": "Morning",
        "driver": "Alex",
        "is_excused": is_excused,
        "incident_category": category,
        "notes": "",
        "created_at": ts,
    }


async def _seed_slot_siblings(
    engine: AsyncEngine,
    table: Any,
    *,
    superseded: tuple[bool, str],
    winner: tuple[bool, str],
    bypass_check_constraints: bool = False,
) -> None:
    """Seeds superseded `id=1` (veh 102, older) and slot winner `id=2` (veh 103, newer)."""
    rows = [
        _sibling_row_values(
            row_id=1,
            vehicle="102",
            is_excused=superseded[0],
            category=superseded[1],
            ts=_SIB_OLD_TS,
        ),
        _sibling_row_values(
            row_id=2,
            vehicle="103",
            is_excused=winner[0],
            category=winner[1],
            ts=_SIB_WIN_TS,
        ),
    ]
    if table is CallOutRecordORM:
        for row in rows:
            row["vacated_to_open"] = False
    async with engine.begin() as conn:
        if bypass_check_constraints:
            # Simulates legacy rows written before the category CHECK constraint existed.
            await conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
        await conn.execute(insert(table), rows)
        if bypass_check_constraints:
            await conn.exec_driver_sql("PRAGMA ignore_check_constraints = OFF")


def _make_traced_db_ctx(
    session_factory: async_sessionmaker[AsyncSession],
    pg_trace: list[tuple[str, bool]],
    after_execute: Any = None,
) -> Any:
    """Session ctx recording each ORM statement compiled for PostgreSQL (+ FOR UPDATE flag)."""

    @asynccontextmanager
    async def _ctx() -> Any:
        async with session_factory() as sess:
            orig_execute = sess.execute

            async def _wrapped_execute(
                statement: Any, *args: Any, **kwargs: Any
            ) -> Any:
                pg_sql = " ".join(
                    str(statement.compile(dialect=postgresql.dialect())).upper().split()
                )
                is_for_update = getattr(statement, "_for_update_arg", None) is not None
                pg_trace.append((pg_sql, is_for_update))
                result = await orig_execute(statement, *args, **kwargs)
                if after_execute is not None:
                    await after_execute(orig_execute, pg_sql, is_for_update)
                return result

            sess.execute = _wrapped_execute  # type: ignore[method-assign]
            yield sess

    return _ctx


def _assert_single_ascending_sibling_lock(
    pg_trace: list[tuple[str, bool]], cursor_trace: list[str], table_name: str
) -> None:
    tbl = table_name.upper()
    table_stmts = [(sql, fu) for sql, fu in pg_trace if f"FROM {tbl}" in sql]
    locked = [sql for sql, fu in table_stmts if fu]
    # Exactly ONE row-locking statement, and it is the ascending sibling query
    # (slot predicate, optionally OR-ing in the target id), never a single-row lock.
    assert len(locked) == 1, locked
    assert f"ORDER BY {tbl}.ID ASC" in locked[0]
    assert "FOR UPDATE" in locked[0]
    assert f"LOWER({tbl}.DRIVER) =" in locked[0]
    assert f"WHERE {tbl}.ID =" not in locked[0]
    first_lock_idx = next(i for i, (_sql, fu) in enumerate(table_stmts) if fu)
    # No single-row `WHERE id = ... FOR UPDATE` precedes the sibling lock; the only
    # preceding statement is the plain unlocked slot-key lookup.
    preceding = table_stmts[:first_lock_idx]
    assert len(preceding) == 1
    assert f"WHERE {tbl}.ID =" in preceding[0][0]
    assert not preceding[0][1]
    assert "FOR UPDATE" not in preceding[0][0]
    # Cursor-level order (before_cursor_execute) matches: unlocked id lookup first,
    # then the `ORDER BY id ASC` sibling fetch.
    cursor_selects = [
        s.upper()
        for s in cursor_trace
        if s.lstrip().upper().startswith("SELECT") and f"FROM {tbl}" in s.upper()
    ]
    assert len(cursor_selects) >= 2
    assert f"WHERE {tbl}.ID =" in cursor_selects[0]
    assert "ORDER BY" not in cursor_selects[0]
    assert f"ORDER BY {tbl}.ID ASC" in cursor_selects[1]


@pytest.mark.asyncio
async def test_rem03_callout_update_by_record_id_locks_siblings_once_ascending(
    async_db_engine: AsyncEngine,
) -> None:
    """High #3: `record_id=2` (higher id) direct call never locks `id=2` before `id=1`."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_slot_siblings(
        async_db_engine,
        CallOutRecordORM,
        superseded=(False, "unexcused_callout"),
        winner=(False, "unexcused_callout"),
    )
    pg_trace: list[tuple[str, bool]] = []
    cursor_trace: list[str] = []

    def _on_cursor(
        _conn: Any, _cursor: Any, statement: str, *_a: Any, **_k: Any
    ) -> None:
        cursor_trace.append(statement)

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _on_cursor)
    try:
        with (
            patch.object(swap_routes_mod, "init_db", AsyncMock()),
            patch.object(
                swap_routes_mod,
                "get_db_session",
                _make_traced_db_ctx(session_factory, pg_trace),
            ),
        ):
            resp = await swap_routes_mod._execute_update_call_out_excused(
                2,
                is_excused=True,
                incident_category="excused_sick",
                auth_context=_MGR_CTX,
            )
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _on_cursor)

    assert resp.id == 2
    assert resp.isExcused is True
    assert resp.incidentCategory == "excused_sick"
    _assert_single_ascending_sibling_lock(pg_trace, cursor_trace, "call_out_records")

    async with session_factory() as verify:
        rows = {
            r.id: r
            for r in (await verify.execute(select(CallOutRecordORM))).scalars().all()
        }
        assert rows[1].is_excused is True
        assert rows[1].incident_category == "excused_sick"
        assert rows[2].is_excused is True


@pytest.mark.asyncio
async def test_rem03_tardiness_update_by_record_id_locks_siblings_once_ascending(
    async_db_engine: AsyncEngine,
) -> None:
    """High #3: tardiness `record_id=2` direct call never locks `id=2` before `id=1`."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_slot_siblings(
        async_db_engine,
        TardinessRecordORM,
        superseded=(False, "unexcused_tardy"),
        winner=(False, "unexcused_tardy"),
    )
    pg_trace: list[tuple[str, bool]] = []
    cursor_trace: list[str] = []

    def _on_cursor(
        _conn: Any, _cursor: Any, statement: str, *_a: Any, **_k: Any
    ) -> None:
        cursor_trace.append(statement)

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _on_cursor)
    try:
        with (
            patch.object(att_mod, "init_db", AsyncMock()),
            patch.object(
                att_mod,
                "get_db_session",
                _make_traced_db_ctx(session_factory, pg_trace),
            ),
        ):
            resp = await att_mod._db_update_tardiness_excused(
                2,
                is_excused=True,
                auth_context=_MGR_CTX,
            )
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _on_cursor)

    assert resp["id"] == 2
    assert resp["isExcused"] is True
    _assert_single_ascending_sibling_lock(pg_trace, cursor_trace, "tardiness_records")

    async with session_factory() as verify:
        rows = {
            r.id: r
            for r in (await verify.execute(select(TardinessRecordORM))).scalars().all()
        }
        assert rows[1].is_excused is True
        assert rows[1].incident_category == "excused_tardy"


@pytest.mark.asyncio
async def test_rem03_update_by_missing_record_id_raises_clean_lookup_error(
    async_db_engine: AsyncEngine,
) -> None:
    """High #3: missing `record_id` raises clean `LookupError` without locking anything."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    pg_trace: list[tuple[str, bool]] = []
    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(
            swap_routes_mod,
            "get_db_session",
            _make_traced_db_ctx(session_factory, pg_trace),
        ),
        patch.object(att_mod, "init_db", AsyncMock()),
        patch.object(
            att_mod, "get_db_session", _make_traced_db_ctx(session_factory, pg_trace)
        ),
    ):
        with pytest.raises(LookupError, match="id=424242 not found"):
            await swap_routes_mod._execute_update_call_out_excused(
                424242,
                is_excused=True,
                incident_category="excused_other",
                auth_context=_MGR_CTX,
            )
        with pytest.raises(LookupError, match="id=424242 not found"):
            await att_mod._db_update_tardiness_excused(
                424242, is_excused=True, auth_context=_MGR_CTX
            )
    assert not any(fu for _sql, fu in pg_trace)


@pytest.mark.asyncio
@pytest.mark.parametrize("race_kind", ["deleted", "slot_moved"])
async def test_rem03_record_id_race_between_lookup_and_sibling_lock_fails_cleanly(
    async_db_engine: AsyncEngine, race_kind: str
) -> None:
    """High #3: a row deleted/moved between the unlocked lookup and locked fetch fails cleanly."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_slot_siblings(
        async_db_engine,
        CallOutRecordORM,
        superseded=(False, "unexcused_callout"),
        winner=(False, "unexcused_callout"),
    )
    await _seed_slot_siblings(
        async_db_engine,
        TardinessRecordORM,
        superseded=(False, "unexcused_tardy"),
        winner=(False, "unexcused_tardy"),
    )

    def _racer(table: Any) -> Any:
        fired = {"done": False}
        tbl = str(table.__tablename__).upper()

        async def _after(orig_execute: Any, pg_sql: str, is_for_update: bool) -> None:
            if fired["done"] or is_for_update:
                return
            if f"FROM {tbl}" in pg_sql and f"WHERE {tbl}.ID =" in pg_sql:
                fired["done"] = True
                if race_kind == "deleted":
                    await orig_execute(delete(table).where(table.id == 2))
                else:
                    await orig_execute(
                        update(table)
                        .where(table.id == 2)
                        .values(calendar_date="2026-10-30")
                    )

        return _after

    expected_exc: type[Exception] = (
        LookupError
        if race_kind == "deleted"
        else swap_routes_mod.AttendanceConflictError
    )
    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(
            swap_routes_mod,
            "get_db_session",
            _make_traced_db_ctx(session_factory, [], _racer(CallOutRecordORM)),
        ),
        patch.object(att_mod, "init_db", AsyncMock()),
        patch.object(
            att_mod,
            "get_db_session",
            _make_traced_db_ctx(session_factory, [], _racer(TardinessRecordORM)),
        ),
    ):
        with pytest.raises(expected_exc, match="id=2"):
            await swap_routes_mod._execute_update_call_out_excused(
                2,
                is_excused=True,
                incident_category="excused_sick",
                auth_context=_MGR_CTX,
            )
        with pytest.raises(expected_exc, match="id=2"):
            await att_mod._db_update_tardiness_excused(
                2, is_excused=True, auth_context=_MGR_CTX
            )

    # Failed attempts never committed: sibling id=1 keeps its original classification.
    async with session_factory() as verify:
        co1 = await verify.get(CallOutRecordORM, 1)
        td1 = await verify.get(TardinessRecordORM, 1)
        assert co1 is not None and co1.is_excused is False
        assert td1 is not None and td1.is_excused is False


@pytest.mark.asyncio
async def test_rem03_nit2_callout_superseded_category_change_promotes_and_aligns(
    async_db_engine: AsyncEngine,
) -> None:
    """Nit #2: `excused_sick` -> `excused_pto` (same is_excused) + notes on a superseded row
    promotes it and aligns the slot sibling rather than being treated as metadata-only."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_slot_siblings(
        async_db_engine,
        CallOutRecordORM,
        superseded=(True, "excused_sick"),
        winner=(True, "excused_sick"),
    )
    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(
            swap_routes_mod,
            "get_db_session",
            _make_traced_db_ctx(session_factory, []),
        ),
    ):
        resp = await swap_routes_mod._execute_update_call_out_excused(
            1,
            is_excused=True,
            incident_category="excused_pto",
            notes="PTO approved retroactively",
            auth_context=_MGR_CTX,
        )
    assert resp.incidentCategory == "excused_pto"
    assert resp.notes == "PTO approved retroactively"

    async with session_factory() as verify:
        row1 = await verify.get(CallOutRecordORM, 1)
        row2 = await verify.get(CallOutRecordORM, 2)
        assert row1 is not None and row2 is not None
        assert row1.incident_category == "excused_pto"
        assert row2.is_excused is True
        assert row2.incident_category == "excused_pto"
        # Edited row is promoted to slot winner; sibling keeps its own created_at.
        row1_ts = _as_utc(row1.created_at)
        assert row1_ts is not None and row1_ts > _SIB_WIN_TS
        assert _as_utc(row2.created_at) == _SIB_WIN_TS


@pytest.mark.asyncio
@pytest.mark.parametrize("category_arg", ["excused_sick", None])
async def test_rem03_nit2_callout_superseded_notes_only_edit_stays_metadata_only(
    async_db_engine: AsyncEngine, category_arg: str | None
) -> None:
    """Nit #2 negative control: same (is_excused, category) + notes on a superseded row
    keeps `superseded_metadata_only` (no created_at bump, winner untouched)."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_slot_siblings(
        async_db_engine,
        CallOutRecordORM,
        superseded=(True, "excused_sick"),
        winner=(True, "excused_other"),
    )
    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(
            swap_routes_mod,
            "get_db_session",
            _make_traced_db_ctx(session_factory, []),
        ),
    ):
        resp = await swap_routes_mod._execute_update_call_out_excused(
            1,
            is_excused=True,
            incident_category=category_arg,
            notes="Doctor note attached",
            auth_context=_MGR_CTX,
        )
    assert resp.notes == "Doctor note attached"
    assert resp.incidentCategory == "excused_sick"

    async with session_factory() as verify:
        row1 = await verify.get(CallOutRecordORM, 1)
        row2 = await verify.get(CallOutRecordORM, 2)
        assert row1 is not None and row2 is not None
        assert row1.incident_category == "excused_sick"
        assert _as_utc(row1.created_at) == _SIB_OLD_TS
        assert row2.is_excused is True
        assert row2.incident_category == "excused_other"
        assert _as_utc(row2.created_at) == _SIB_WIN_TS


@pytest.mark.asyncio
async def test_rem03_nit2_tardiness_superseded_category_change_promotes_and_aligns(
    async_db_engine: AsyncEngine,
) -> None:
    """Nit #2 (tardiness): a superseded legacy-category excused row re-saved with the
    canonical `excused_tardy` category + notes promotes and aligns its sibling."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_slot_siblings(
        async_db_engine,
        TardinessRecordORM,
        superseded=(True, "excused_legacy"),
        winner=(True, "excused_legacy"),
        bypass_check_constraints=True,
    )
    with (
        patch.object(att_mod, "init_db", AsyncMock()),
        patch.object(
            att_mod, "get_db_session", _make_traced_db_ctx(session_factory, [])
        ),
    ):
        resp = await att_mod._db_update_tardiness_excused(
            1,
            is_excused=True,
            incident_category="excused_tardy",
            notes="Traffic incident verified",
            auth_context=_MGR_CTX,
        )
    assert resp["incidentCategory"] == "excused_tardy"

    async with session_factory() as verify:
        row1 = await verify.get(TardinessRecordORM, 1)
        row2 = await verify.get(TardinessRecordORM, 2)
        assert row1 is not None and row2 is not None
        assert row1.incident_category == "excused_tardy"
        assert row2.incident_category == "excused_tardy"
        row1_ts = _as_utc(row1.created_at)
        assert row1_ts is not None and row1_ts > _SIB_WIN_TS
        assert _as_utc(row2.created_at) == _SIB_WIN_TS


@pytest.mark.asyncio
@pytest.mark.parametrize("category_arg", ["excused_tardy", None])
async def test_rem03_nit2_tardiness_superseded_notes_only_edit_stays_metadata_only(
    async_db_engine: AsyncEngine, category_arg: str | None
) -> None:
    """Nit #2 negative control (tardiness): notes-only edit on a superseded row with the
    same (is_excused, category) suppresses the created_at bump and leaves the winner intact."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    await _seed_slot_siblings(
        async_db_engine,
        TardinessRecordORM,
        superseded=(True, "excused_tardy"),
        winner=(False, "unexcused_tardy"),
    )
    # Superseded row is excused but the newer winner is unexcused: a metadata-only
    # edit with the same (True, excused_tardy) must NOT flip the slot winner.
    with (
        patch.object(att_mod, "init_db", AsyncMock()),
        patch.object(
            att_mod, "get_db_session", _make_traced_db_ctx(session_factory, [])
        ),
    ):
        resp = await att_mod._db_update_tardiness_excused(
            1,
            is_excused=True,
            incident_category=category_arg,
            notes="Dispatcher note",
            auth_context=_MGR_CTX,
        )
    assert resp["notes"] == "Dispatcher note"

    async with session_factory() as verify:
        row1 = await verify.get(TardinessRecordORM, 1)
        row2 = await verify.get(TardinessRecordORM, 2)
        assert row1 is not None and row2 is not None
        assert row1.is_excused is True
        assert row1.incident_category == "excused_tardy"
        assert _as_utc(row1.created_at) == _SIB_OLD_TS
        assert row2.is_excused is False
        assert row2.incident_category == "unexcused_tardy"
        assert _as_utc(row2.created_at) == _SIB_WIN_TS


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_driver", ["Avry", " Alex "])
async def test_rem03_record_id_update_with_unnormalized_stored_driver_succeeds(
    async_db_engine: AsyncEngine, stored_driver: str
) -> None:
    """High #3 follow-up: a target row whose stored `driver` is a legacy alias or carries
    stray whitespace is still locked (via the OR-ed `id` predicate in the single ascending
    lock) and updated by `record_id`, and its normalized-name sibling is aligned."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    canonical = models_mod.normalize_driver_name(stored_driver).strip()
    assert canonical != stored_driver
    for table, unexcused_cat in (
        (CallOutRecordORM, "unexcused_callout"),
        (TardinessRecordORM, "unexcused_tardy"),
    ):
        rows = [
            _sibling_row_values(
                row_id=1,
                vehicle="102",
                is_excused=False,
                category=unexcused_cat,
                ts=_SIB_OLD_TS,
            )
            | {"driver": canonical},
            _sibling_row_values(
                row_id=2,
                vehicle="103",
                is_excused=False,
                category=unexcused_cat,
                ts=_SIB_WIN_TS,
            )
            | {"driver": stored_driver},
        ]
        if table is CallOutRecordORM:
            for row in rows:
                row["vacated_to_open"] = False
        async with async_db_engine.begin() as conn:
            await conn.execute(insert(table), rows)

    pg_trace: list[tuple[str, bool]] = []
    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(
            swap_routes_mod,
            "get_db_session",
            _make_traced_db_ctx(session_factory, pg_trace),
        ),
        patch.object(att_mod, "init_db", AsyncMock()),
        patch.object(
            att_mod, "get_db_session", _make_traced_db_ctx(session_factory, pg_trace)
        ),
    ):
        co_resp = await swap_routes_mod._execute_update_call_out_excused(
            2,
            is_excused=True,
            incident_category="excused_sick",
            auth_context=_MGR_CTX,
        )
        td_resp = await att_mod._db_update_tardiness_excused(
            2, is_excused=True, auth_context=_MGR_CTX
        )
    assert co_resp.id == 2 and co_resp.isExcused is True
    assert co_resp.incidentCategory == "excused_sick"
    assert td_resp["id"] == 2 and td_resp["isExcused"] is True
    # Still exactly one ascending lock per table.
    for tbl in ("CALL_OUT_RECORDS", "TARDINESS_RECORDS"):
        locked = [sql for sql, fu in pg_trace if fu and f"FROM {tbl}" in sql]
        assert len(locked) == 1
        assert f"ORDER BY {tbl}.ID ASC FOR UPDATE" in locked[0]

    async with session_factory() as verify:
        co1 = await verify.get(CallOutRecordORM, 1)
        co2 = await verify.get(CallOutRecordORM, 2)
        td1 = await verify.get(TardinessRecordORM, 1)
        td2 = await verify.get(TardinessRecordORM, 2)
        assert co1 is not None and co2 is not None
        assert td1 is not None and td2 is not None
        assert co2.is_excused is True and co2.driver == stored_driver
        assert co1.is_excused is True and co1.incident_category == "excused_sick"
        assert td2.is_excused is True and td2.driver == stored_driver
        assert td1.is_excused is True and td1.incident_category == "excused_tardy"


# ==============================================================================
# TASK 5: FAIL-CLOSED SUBMIT & APPROVAL GUARDS, CROSS-BLOCK & DUPLICATE PENDING
# ==============================================================================


async def _seed_primary_and_stacked_blocks(
    session: AsyncSession,
    *,
    primary_start: date = date(2026, 12, 9),
    primary_grid: dict[str, str] | None = None,
    primary_assignments: list[tuple[int, str, str, str]] | None = None,
    stacked_blocks: list[ScheduleResult] | None = None,
    driver_names: tuple[str, ...] = ("Alex", "Taylor", "Jordan", "Avery"),
    vehicle_ids: tuple[str, ...] = ("102", "103", "104"),
) -> None:
    """Seeds roster + live Primary (Meta 1) + optional live Stacked blocks (Meta 3)."""
    await _seed_basic_roster(
        session,
        driver_names=driver_names,
        vehicle_ids=vehicle_ids,
        week1_start=primary_start,
    )
    day_labels = models_mod.generate_day_labels(primary_start, 14)
    day_map = {d[0]: d for d in day_labels}
    grid_ser = dict(primary_grid or {})
    for day_idx, veh, shf, drv in primary_assignments or []:
        _, wk_num, short_lbl, iso_dt = day_map[day_idx]
        session.add(
            AssignmentRecordORM(
                day_idx=day_idx,
                week_num=wk_num,
                day_label=short_lbl,
                calendar_date=iso_dt,
                vehicle=veh,
                shift=shf,
                driver=drv,
            )
        )
        grid_ser[f"{day_idx}|{veh}|{shf}"] = drv
    session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            grid_lookup_serialized=grid_ser,
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    if stacked_blocks is not None:
        raw_blocks = [
            _serialize_schedule_result(
                blk, block_label=f"Stacked {blk.cycle_dates.week1_start.isoformat()}"
            )
            for blk in stacked_blocks
        ]
        session.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status=f"STACKED_BLOCKS ({len(raw_blocks)})",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps({"blocks": raw_blocks})
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
    await session.commit()


def _build_stacked_schedule_result(
    *,
    week1_start: date,
    grid_lookup: dict[tuple[int, str, str], str],
    driver_names: tuple[str, ...] = ("Alex", "Taylor", "Jordan", "Avery"),
    vehicle_ids: tuple[str, ...] = ("102", "103", "104"),
) -> ScheduleResult:
    fleet = [
        VehicleSpec(vehicle_id=vid, status="Active", shifts_per_day=2, crew_size=1)
        for vid in vehicle_ids
    ]
    drivers = [d for d in get_default_drivers() if d.name in driver_names]
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    day_map = {d[0]: d for d in cd.day_labels}
    assignments: list[AssignmentRecord] = []
    for (d_idx, veh, shf), occ in grid_lookup.items():
        if occ and not models_mod.is_open_shift_entity(occ) and occ != OPEN_SHIFT_LABEL:
            _, wk_num, short_lbl, iso_dt = day_map[d_idx]
            assignments.append(
                AssignmentRecord(
                    day_idx=d_idx,
                    week_num=wk_num,
                    day_label=short_lbl,
                    calendar_date=iso_dt,
                    vehicle=veh,
                    shift=shf,
                    driver=occ,
                )
            )
    return ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=assignments,
        grid_lookup=dict(grid_lookup),
        driver_lookup={},
        config=SolverConfig(),
    )


@pytest.mark.asyncio
async def test_submit_swap_fail_closed_on_missing_or_archived_block_writes_zero_rows(
    async_db_engine: AsyncEngine,
) -> None:
    """Task 5: Submitting against a missing/archived weekOf or when no live block exists raises LookupError with 0 rows."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    async with session_factory() as seed_sess:
        await _seed_primary_and_stacked_blocks(
            seed_sess,
            primary_start=date(2026, 12, 9),
            primary_assignments=[
                (2, "102", "Morning", "Alex"),
                (3, "103", "Morning", "Taylor"),
            ],
            primary_grid={"4|102|Morning": OPEN_SHIFT_LABEL},
        )

    archived_week = "2026-10-25"
    archived_payloads = [
        SwapRequestCreatePayload(
            weekOf=archived_week,
            driver1="Alex",
            driver2="Taylor",
            driver1DayIdx=2,
            driver1Shift="Morning",
            driver1Vehicle="102",
            driver2DayIdx=3,
            driver2Shift="Morning",
            driver2Vehicle="103",
        ),
        SwapRequestCreatePayload(
            weekOf=archived_week,
            driver1="Alex",
            driver2="Taylor",
            driver1DayIdx=2,
            driver1Shift="Morning",
            driver1Vehicle="102",
            openShiftRequestMode="giveaway",
        ),
        SwapRequestCreatePayload(
            weekOf=archived_week,
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver2DayIdx=4,
            driver2Shift="Morning",
            driver2Vehicle="102",
        ),
        SwapRequestCreatePayload(
            weekOf=archived_week,
            driver1="Alex",
            driver2=TIME_OFF_PARTNER_KEY,
            requestKind="time_off",
            ptoDayIndices=[2],
            vacatedSlots=[{"day_idx": 2, "shift": "Morning", "vehicle": "102"}],
        ),
    ]

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
    ):
        for payload in archived_payloads:
            with pytest.raises(LookupError, match=archived_week):
                await _execute_swap_submit(
                    payload,
                    auth_context=_ALEX_DRV_CTX,
                    today=date(2026, 10, 25),
                )

        stale_block_res = _build_stacked_schedule_result(
            week1_start=date(2026, 10, 25),
            grid_lookup={(2, "102", "Morning"): "Alex"},
        )
        with pytest.raises(LookupError, match=archived_week):
            await _execute_time_off_submit(
                "Alex",
                archived_week,
                [2],
                stale_block_res,
                "Archived cycle PTO",
                auth_context=_ALEX_DRV_CTX,
                today=date(2026, 10, 25),
            )

    async with session_factory() as verify_sess:
        rows = (await verify_sess.execute(select(SwapRequest))).scalars().all()
        assert rows == []


@pytest.mark.asyncio
async def test_submit_swap_all_kinds_reject_past_dates_bad_ownership_and_self_slots_zero_rows(
    async_db_session: AsyncSession,
) -> None:
    """Task 5: Every request kind validates every date (>= today), ownership, self/same-slot, and writes 0 rows on rejection."""
    # Primary block: 2026-12-09 (day 0=Dec 9, day 1=Dec 10, day 2=Dec 11, day 3=Dec 12, day 4=Dec 13)
    # Pinned today: 2026-12-11 (day 2) -> days 0 & 1 are PAST; days 2+ are TODAY/FUTURE.
    pinned_today = date(2026, 12, 11)
    await _seed_primary_and_stacked_blocks(
        async_db_session,
        primary_start=date(2026, 12, 9),
        primary_assignments=[
            (1, "102", "Morning", "Alex"),  # Past (Dec 10)
            (1, "103", "Morning", "Taylor"),  # Past (Dec 10)
            (2, "102", "Morning", "Alex"),  # Today (Dec 11)
            (2, "103", "Afternoon", "Taylor"),  # Today (Dec 11)
            (3, "102", "Morning", "Alex"),  # Future (Dec 12)
            (3, "103", "Morning", "Taylor"),  # Future (Dec 12)
            (4, "103", "Morning", "Jordan"),  # Future (Dec 13)
        ],
        primary_grid={
            "1|104|Morning": OPEN_SHIFT_LABEL,  # Past OPEN (Dec 10)
            "4|102|Morning": OPEN_SHIFT_LABEL,  # Future OPEN (Dec 13)
            "4|104|Morning": "GROUNDED",  # Future GROUNDED
        },
    )

    rejected_payloads: list[tuple[str, SwapRequestCreatePayload, str]] = [
        # --- SWAP rejections ---
        (
            "swap_d1_past",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=1,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="103",
            ),
            "past",
        ),
        (
            "swap_d2_past",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Taylor",
                driver1DayIdx=3,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=1,
                driver2Shift="Morning",
                driver2Vehicle="103",
            ),
            "past",
        ),
        (
            "swap_d1_not_owner",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=3,
                driver1Shift="Morning",
                driver1Vehicle="103",  # Taylor owns this, not Alex!
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="103",
            ),
            "occupied by 'Taylor'",
        ),
        (
            "swap_d2_not_owner",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=2,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="102",  # OPEN, not Jordan!
            ),
            "expected 'Jordan'",
        ),
        (
            "swap_identical_slot",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Taylor",
                driver1DayIdx=2,
                driver1Shift="Morning Shift",
                driver1Vehicle="102",
                driver2DayIdx=2,
                driver2Shift="Morning",
                driver2Vehicle="102",
            ),
            "same slot|identical|itself",
        ),
        (
            "swap_alias_self_trade",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Avery",
                driver2="Avry",  # Alias for Avery!
                driver1DayIdx=2,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=3,
                driver2Shift="Morning",
                driver2Vehicle="103",
            ),
            "identical|same driver|yourself",
        ),
        # --- GIVEAWAY rejections ---
        (
            "giveaway_past_date",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=1,
                driver1Shift="Morning",
                driver1Vehicle="102",
                openShiftRequestMode="giveaway",
            ),
            "past",
        ),
        (
            "giveaway_not_owner",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=3,
                driver1Shift="Morning",
                driver1Vehicle="103",  # Taylor owns Van 103
                openShiftRequestMode="giveaway",
            ),
            "occupied by 'Taylor'",
        ),
        (
            "giveaway_recipient_double_booked",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Taylor",  # Taylor already works day 3
                driver1DayIdx=3,
                driver1Shift="Morning",
                driver1Vehicle="102",
                openShiftRequestMode="giveaway",
            ),
            "same-day double-booking",
        ),
        # --- PICKUP rejections ---
        (
            "pickup_past_date",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=1,
                driver2Shift="Morning",
                driver2Vehicle="104",
            ),
            "past",
        ),
        (
            "pickup_occupied_slot",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="103",  # Jordan owns this
            ),
            "occupied|not open",
        ),
        (
            "pickup_grounded_slot",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="104",  # GROUNDED
            ),
            "GROUNDED|not open",
        ),
        (
            "pickup_double_booked",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Jordan",  # Jordan already works day 4
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="102",
            ),
            "same-day double-booking",
        ),
        # --- TIME_OFF rejections ---
        (
            "pto_past_day_in_list",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2=TIME_OFF_PARTNER_KEY,
                requestKind="time_off",
                ptoDayIndices=[1, 2],  # Day 1 is past!
                vacatedSlots=[{"day_idx": 2, "shift": "Morning", "vehicle": "102"}],
            ),
            "past",
        ),
        (
            "pto_out_of_horizon",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2=TIME_OFF_PARTNER_KEY,
                requestKind="time_off",
                ptoDayIndices=[14],
                vacatedSlots=[],
            ),
            "horizon|range|valid",
        ),
        (
            "pto_vacated_slot_not_owned",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2=TIME_OFF_PARTNER_KEY,
                requestKind="time_off",
                ptoDayIndices=[3],
                vacatedSlots=[
                    {"day_idx": 3, "shift": "Morning", "vehicle": "103"}
                ],  # Taylor owns Van 103!
            ),
            "occupied by 'Taylor'",
        ),
        (
            "pto_vacated_slot_past_date",
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2=TIME_OFF_PARTNER_KEY,
                requestKind="time_off",
                ptoDayIndices=[2],
                vacatedSlots=[
                    {"day_idx": 1, "shift": "Morning", "vehicle": "102"}
                ],  # Day 1 is past!
            ),
            "past",
        ),
    ]

    for label, payload, err_pat in rejected_payloads:
        with pytest.raises(SwapConflictError, match=err_pat):
            await submit_swap_request_db(
                payload,
                async_db_session,
                auth_context=_MGR_CTX,
                today=pinned_today,
            )
        rows = (await async_db_session.execute(select(SwapRequest))).scalars().all()
        assert rows == [], f"Case {label} wrote unexpected SwapRequest rows!"

    # Positive control: Same-day 2-way swap on TODAY (Dec 11): Alex (102 AM) <-> Taylor (103 PM)
    same_day_res = await submit_swap_request_db(
        SwapRequestCreatePayload(
            weekOf="2026-12-09",
            driver1="Alex",
            driver2="Taylor",
            driver1DayIdx=2,
            driver1Shift="Morning",
            driver1Vehicle="102",
            driver2DayIdx=2,
            driver2Shift="Afternoon",
            driver2Vehicle="103",
        ),
        async_db_session,
        auth_context=_ALEX_DRV_CTX,
        today=pinned_today,
    )
    assert same_day_res.status == "Pending"
    approved_same_day = await update_swap_status_db(
        same_day_res.id,
        SwapStatusUpdatePayload(status="Approved"),
        async_db_session,
        auth_context=_MGR_CTX,
        today=pinned_today,
    )
    assert approved_same_day.status == "Approved"
    assert approved_same_day.scheduleUpdated is True
    await async_db_session.commit()


@pytest.mark.asyncio
async def test_submit_swap_cross_block_double_booking_and_same_day_third_shift_rejected(
    async_db_session: AsyncSession,
) -> None:
    """Task 5: Cross-block ISO-date double-booking rejected for pickup, giveaway, swap, and same-day 3rd shift."""
    # Primary block: 2026-12-09 (day 2 = 2026-12-11)
    # Overlapping Stacked block: 2026-12-10 (day 1 = 2026-12-11, day 2 = 2026-12-12)
    stacked_overlap = _build_stacked_schedule_result(
        week1_start=date(2026, 12, 10),
        grid_lookup={
            (1, "104", "Morning"): OPEN_SHIFT_LABEL,  # Fri Dec 11 OPEN
            (1, "103", "Afternoon"): "Jordan",  # Fri Dec 11 Jordan
            (2, "102", "Morning"): "Taylor",  # Sat Dec 12 Taylor
        },
    )
    await _seed_primary_and_stacked_blocks(
        async_db_session,
        primary_start=date(2026, 12, 9),
        primary_assignments=[
            (2, "102", "Morning", "Alex"),  # Fri Dec 11 Alex (Primary)
            (2, "103", "Afternoon", "Taylor"),  # Fri Dec 11 Taylor (Primary)
            (3, "104", "Morning", "Avery"),  # Sat Dec 12 Avery (Primary)
        ],
        stacked_blocks=[stacked_overlap],
    )
    pinned_today = date(2026, 12, 9)

    # 1. Cross-block PICKUP: Alex already works Dec 11 in Primary -> picking up Dec 11 OPEN in Stacked fails
    with pytest.raises(SwapConflictError, match="same-day double-booking"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-12-10",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=1,
                driver2Shift="Morning",
                driver2Vehicle="104",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=pinned_today,
        )

    # 2. Cross-block GIVEAWAY: Jordan gives Dec 11 (Stacked) to Alex (who already works Dec 11 in Primary) -> fails
    with pytest.raises(SwapConflictError, match="same-day double-booking"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-12-10",
                driver1="Jordan",
                driver2="Alex",
                driver1DayIdx=1,
                driver1Shift="Afternoon",
                driver1Vehicle="103",
                openShiftRequestMode="giveaway",
            ),
            async_db_session,
            auth_context=_MGR_CTX,
            today=pinned_today,
        )

    # 3. Cross-block SWAP: Taylor (Stacked Dec 12) <-> Jordan (Stacked Dec 11) fails because Taylor works Dec 11 in Primary!
    with pytest.raises(SwapConflictError, match="same-day double-booking"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-12-10",
                driver1="Taylor",
                driver2="Jordan",
                driver1DayIdx=2,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=1,
                driver2Shift="Afternoon",
                driver2Vehicle="103",
            ),
            async_db_session,
            auth_context=_MGR_CTX,
            today=pinned_today,
        )

    # 4. Same-day 2-way swap on Primary Dec 11 (Alex 102 AM <-> Taylor 103 PM) when Alex ALSO has a 3rd shift
    #    on Dec 11 in Stacked -> MUST be rejected!
    meta3 = await async_db_session.get(
        ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID
    )
    assert meta3 is not None
    stacked_with_alex_third = _build_stacked_schedule_result(
        week1_start=date(2026, 12, 10),
        grid_lookup={(1, "104", "Morning"): "Alex"},
    )
    meta3.grid_lookup_serialized = {
        PAYLOAD_JSON_KEY: json.dumps(
            {
                "blocks": [
                    _serialize_schedule_result(
                        stacked_with_alex_third, block_label="Stacked 3rd"
                    )
                ]
            }
        )
    }
    await async_db_session.commit()

    with pytest.raises(SwapConflictError, match="same-day double-booking"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Taylor",
                driver1DayIdx=2,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=2,
                driver2Shift="Afternoon",
                driver2Vehicle="103",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=pinned_today,
        )

    rows = (await async_db_session.execute(select(SwapRequest))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_submit_swap_duplicate_pending_guard_and_d008_lock_order(
    async_db_engine: AsyncEngine,
) -> None:
    """Task 5: Duplicate Pending rejected across all kinds with 0 extra rows; locks Meta(1) strictly before Meta(3)."""
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    pinned_today = date(2026, 12, 9)

    async with session_factory() as seed_sess:
        await _seed_primary_and_stacked_blocks(
            seed_sess,
            primary_start=date(2026, 12, 9),
            primary_assignments=[
                (2, "102", "Morning", "Alex"),
                (3, "103", "Morning", "Taylor"),
            ],
            primary_grid={"4|102|Morning": OPEN_SHIFT_LABEL},
            stacked_blocks=[],
        )

    meta_order: list[int] = []

    def _trace(
        _conn: object,
        _cursor: object,
        statement: str,
        parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        sql_up = " ".join(statement.upper().split())
        if "ACTIVE_SCHEDULE_METADATA" not in sql_up or not sql_up.startswith("SELECT "):
            return
        pvals = (
            list(parameters.values())
            if isinstance(parameters, dict)
            else list(parameters)
            if isinstance(parameters, (list, tuple))
            else []
        )
        for v in pvals:
            if v in (1, STACKED_BLOCKS_META_ID):
                meta_order.append(int(v))
                break

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _trace)
    try:
        async with session_factory() as sess:
            # 1. Swap submit -> locks Meta(1) then Meta(3); duplicate with "Morning Shift" & lowercase name rejected
            swap_p1 = SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Taylor",
                driver1DayIdx=2,
                driver1Shift="Morning",
                driver1Vehicle="102",
                driver2DayIdx=3,
                driver2Shift="Morning",
                driver2Vehicle="103",
            )
            swap_p1_variant = SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="alex",
                driver2="taylor",
                driver1DayIdx=2,
                driver1Shift="Morning Shift",
                driver1Vehicle="102",
                driver2DayIdx=3,
                driver2Shift="Morning Shift",
                driver2Vehicle="103",
            )
            meta_order.clear()
            first_swap = await submit_swap_request_db(
                swap_p1, sess, auth_context=_ALEX_DRV_CTX, today=pinned_today
            )
            assert meta_order == [1, STACKED_BLOCKS_META_ID]
            await sess.commit()

            with pytest.raises(SwapConflictError, match="pending|duplicate"):
                await submit_swap_request_db(
                    swap_p1_variant, sess, auth_context=_MGR_CTX, today=pinned_today
                )

            # 2. Giveaway duplicate
            give_p = SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2="Jordan",
                driver1DayIdx=2,
                driver1Shift="Morning",
                driver1Vehicle="102",
                openShiftRequestMode="giveaway",
            )
            await submit_swap_request_db(
                give_p, sess, auth_context=_ALEX_DRV_CTX, today=pinned_today
            )
            await sess.commit()
            with pytest.raises(SwapConflictError, match="pending|duplicate"):
                await submit_swap_request_db(
                    give_p, sess, auth_context=_ALEX_DRV_CTX, today=pinned_today
                )

            # 3. Pickup duplicate
            pick_p = SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="102",
            )
            await submit_swap_request_db(
                pick_p, sess, auth_context=_ALEX_DRV_CTX, today=pinned_today
            )
            await sess.commit()
            with pytest.raises(SwapConflictError, match="pending|duplicate"):
                await submit_swap_request_db(
                    pick_p, sess, auth_context=_ALEX_DRV_CTX, today=pinned_today
                )

            # 4. Time-off duplicate
            pto_p = SwapRequestCreatePayload(
                weekOf="2026-12-09",
                driver1="Alex",
                driver2=TIME_OFF_PARTNER_KEY,
                requestKind="time_off",
                ptoDayIndices=[2, 5],
                vacatedSlots=[{"day_idx": 2, "shift": "Morning", "vehicle": "102"}],
            )
            await submit_swap_request_db(
                pto_p, sess, auth_context=_ALEX_DRV_CTX, today=pinned_today
            )
            await sess.commit()
            with pytest.raises(SwapConflictError, match="pending|duplicate"):
                await submit_swap_request_db(
                    pto_p, sess, auth_context=_ALEX_DRV_CTX, today=pinned_today
                )

            # Total rows should be strictly 4 (1 per kind, 0 duplicate inserts)
            all_rows = (await sess.execute(select(SwapRequest))).scalars().all()
            assert len(all_rows) == 4

            # Declining first_swap allows re-submitting the same swap cleanly
            await update_swap_status_db(
                first_swap.id,
                SwapStatusUpdatePayload(status="Declined"),
                sess,
                auth_context=_MGR_CTX,
                today=pinned_today,
            )
            await sess.commit()
            resubmitted = await submit_swap_request_db(
                swap_p1, sess, auth_context=_ALEX_DRV_CTX, today=pinned_today
            )
            assert resubmitted.status == "Pending"
            await sess.commit()
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _trace)


@pytest.mark.asyncio
async def test_approval_revalidation_past_dates_cross_block_archived_decline_and_swp112_swp113(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Task 5 approval-time fresh revalidation:
    - Past-date approval on live Primary & live Stacked fails closed (SwapConflictError, 0 mutations, 0 emails).
    - Cross-block double-booking arising after submit fails closed on approval (SwapConflictError, 0 mutations, 0 emails).
    - Missing/archived block (SWP-116): Pending -> Approved & Approved -> Pending raise LookupError,
      while Pending -> Declined SUCCEEDS (scheduleUpdated=False, 0 schedule mutations).
    - Duplicate Pending SWP-112 & SWP-113: approving SWP-112 moves Alex's shift to Taylor;
      approving SWP-113 fails closed (SwapConflictError, 0 mutations, 0 emails), while declining SWP-113 succeeds.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    @asynccontextmanager
    async def _db_ctx():
        async with session_factory() as sess:
            yield sess

    stacked_live = _build_stacked_schedule_result(
        week1_start=date(2026, 12, 10),
        grid_lookup={
            (0, "104", "Morning"): OPEN_SHIFT_LABEL,  # Dec 10 (past when today=Dec 12)
            (
                3,
                "104",
                "Morning",
            ): OPEN_SHIFT_LABEL,  # Dec 13 (future when today=Dec 12)
        },
    )

    async with session_factory() as seed_sess:
        await _seed_primary_and_stacked_blocks(
            seed_sess,
            primary_start=date(2026, 12, 9),
            primary_assignments=[
                (1, "102", "Morning", "Alex"),  # Dec 10 (past when today=Dec 12)
                (4, "102", "Morning", "Alex"),  # Dec 13 (future when today=Dec 12)
                (5, "103", "Morning", "Jordan"),  # Dec 14 (future)
            ],
            primary_grid={"6|102|Morning": OPEN_SHIFT_LABEL},
            stacked_blocks=[stacked_live],
        )
        # Seed pre-existing Pending rows (simulating queued requests before today moved forward / conflicts arose)
        seed_sess.add_all(
            [
                # Past-date Primary giveaway (Dec 10)
                SwapRequest(
                    id="SWP-PAST-PRIM",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="Taylor",
                    driver1DayIdx=1,
                    driver1Shift="Morning",
                    driver1Vehicle="102",
                    driver2DayIdx=None,
                    openShiftRequestMode="giveaway",
                    request_kind="giveaway",
                    status="Pending",
                ),
                # Past-date Stacked pickup (Dec 10)
                SwapRequest(
                    id="SWP-PAST-STK",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-10",
                    driver1="Taylor",
                    driver2=OPEN_SHIFTS_KEY,
                    driver1DayIdx=None,
                    driver2DayIdx=0,
                    driver2Shift="Morning",
                    driver2Vehicle="104",
                    openShiftRequestMode="pickup",
                    request_kind="pickup",
                    status="Pending",
                ),
                # Cross-block conflict: Alex picking up Stacked Dec 13 (day 3) while working Primary Dec 13 (day 4)
                SwapRequest(
                    id="SWP-XBLK",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-10",
                    driver1="Alex",
                    driver2=OPEN_SHIFTS_KEY,
                    driver1DayIdx=None,
                    driver2DayIdx=3,
                    driver2Shift="Morning",
                    driver2Vehicle="104",
                    openShiftRequestMode="pickup",
                    request_kind="pickup",
                    status="Pending",
                ),
                # Orphaned Pending on archived block (SWP-116)
                SwapRequest(
                    id="SWP-116",
                    submittedAt="2026-10-25",
                    weekOf="2026-10-25",
                    driver1="Alex",
                    driver2="Taylor",
                    driver1DayIdx=2,
                    driver1Shift="Morning",
                    driver1Vehicle="102",
                    driver2DayIdx=3,
                    driver2Shift="Morning",
                    driver2Vehicle="103",
                    openShiftRequestMode="swap",
                    request_kind="swap",
                    status="Pending",
                ),
                # Already-Approved row on archived block (revert must still fail closed with LookupError)
                SwapRequest(
                    id="SWP-116-APP",
                    submittedAt="2026-10-25",
                    weekOf="2026-10-25",
                    driver1="Alex",
                    driver2="Taylor",
                    driver1DayIdx=2,
                    driver1Shift="Morning",
                    driver1Vehicle="102",
                    driver2DayIdx=3,
                    driver2Shift="Morning",
                    driver2Vehicle="103",
                    openShiftRequestMode="swap",
                    request_kind="swap",
                    status="Approved",
                ),
                # Duplicate legacy Pending pair (SWP-112 & SWP-113): Alex -> Taylor giveaway on Dec 13 Van 102 Morning
                SwapRequest(
                    id="SWP-112",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="Taylor",
                    driver1DayIdx=4,
                    driver1Shift="Morning",
                    driver1Vehicle="102",
                    driver2DayIdx=None,
                    openShiftRequestMode="giveaway",
                    request_kind="giveaway",
                    status="Pending",
                ),
                SwapRequest(
                    id="SWP-113",
                    submittedAt="2026-12-09",
                    weekOf="2026-12-09",
                    driver1="Alex",
                    driver2="Taylor",
                    driver1DayIdx=4,
                    driver1Shift="Morning",
                    driver1Vehicle="102",
                    driver2DayIdx=None,
                    openShiftRequestMode="giveaway",
                    request_kind="giveaway",
                    status="Pending",
                ),
            ]
        )
        await seed_sess.commit()

    emails_sent: list[tuple[str, str]] = []

    def _spy_email(req: Any, new_status: str, **_kw: Any) -> dict[str, Any]:
        emails_sent.append((str(req.id), str(new_status)))
        return {"sent": True, "recipients": ["alex@example.com"], "error": None}

    pinned_today = date(2026, 12, 12)

    with (
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(swap_routes_mod, "get_db_session", _db_ctx),
        patch.object(
            swap_routes_mod, "send_status_notification_email", side_effect=_spy_email
        ),
    ):
        # 1. Past-date Primary & Stacked approvals rejected (0 mutations, 0 emails)
        with pytest.raises(SwapConflictError, match="past"):
            await _execute_swap_status_update(
                "SWP-PAST-PRIM",
                SwapStatusUpdatePayload(status="Approved"),
                auth_context=_MGR_CTX,
                today=pinned_today,
            )
        with pytest.raises(SwapConflictError, match="past"):
            await _execute_swap_status_update(
                "SWP-PAST-STK",
                SwapStatusUpdatePayload(status="Approved"),
                auth_context=_MGR_CTX,
                today=pinned_today,
            )

        # 2. Cross-block double-booking approval rejected (0 mutations, 0 emails)
        with pytest.raises(SwapConflictError, match="same-day double-booking"):
            await _execute_swap_status_update(
                "SWP-XBLK",
                SwapStatusUpdatePayload(status="Approved"),
                auth_context=_MGR_CTX,
                today=pinned_today,
            )

        # 3. Archived block SWP-116: Approved & Revert raise LookupError; Pending -> Declined succeeds!
        with pytest.raises(LookupError, match="2026-10-25"):
            await _execute_swap_status_update(
                "SWP-116",
                SwapStatusUpdatePayload(status="Approved"),
                auth_context=_MGR_CTX,
                today=pinned_today,
            )
        with pytest.raises(LookupError, match="2026-10-25"):
            await _execute_swap_status_update(
                "SWP-116-APP",
                SwapStatusUpdatePayload(status="Pending"),
                auth_context=_MGR_CTX,
                allow_revert=True,
                today=pinned_today,
            )
        assert emails_sent == []

        declined_archived = await _execute_swap_status_update(
            "SWP-116",
            SwapStatusUpdatePayload(status="Declined"),
            auth_context=_MGR_CTX,
            today=pinned_today,
        )
        assert declined_archived.status == "Declined"
        assert declined_archived.scheduleUpdated is False

        # 4. Duplicate SWP-112 & SWP-113: SWP-112 wins; SWP-113 approve fails closed (0 emails); SWP-113 decline succeeds
        emails_before_112 = len(emails_sent)
        res_112 = await _execute_swap_status_update(
            "SWP-112",
            SwapStatusUpdatePayload(status="Approved"),
            auth_context=_MGR_CTX,
            today=pinned_today,
        )
        assert res_112.status == "Approved"
        assert res_112.scheduleUpdated is True
        assert len(emails_sent) == emails_before_112 + 1

        with pytest.raises(SwapConflictError, match="occupied by 'Taylor'"):
            await _execute_swap_status_update(
                "SWP-113",
                SwapStatusUpdatePayload(status="Approved"),
                auth_context=_MGR_CTX,
                today=pinned_today,
            )
        # Zero additional email sent on rejected SWP-113 approval!
        assert len(emails_sent) == emails_before_112 + 1

        dec_113 = await _execute_swap_status_update(
            "SWP-113",
            SwapStatusUpdatePayload(status="Declined"),
            auth_context=_MGR_CTX,
            today=pinned_today,
        )
        assert dec_113.status == "Declined"
        assert dec_113.scheduleUpdated is False

    # Verify final DB state: past shifts untouched, SWP-112 moved day 4 Van 102 Morning to Taylor
    async with session_factory() as verify_sess:
        meta1 = await verify_sess.get(ActiveScheduleMetadataORM, 1)
        assert meta1 is not None
        assert meta1.grid_lookup_serialized.get("1|102|Morning") == "Alex"
        assert meta1.grid_lookup_serialized.get("4|102|Morning") == "Taylor"
        swp113 = await verify_sess.get(SwapRequest, "SWP-113")
        assert swp113 is not None and swp113.status == "Declined"
        swp116 = await verify_sess.get(SwapRequest, "SWP-116")
        assert swp116 is not None and swp116.status == "Declined"


@pytest.mark.asyncio
async def test_submit_time_off_persists_validated_pto_day_indices_bounds(
    async_db_session: AsyncSession,
) -> None:
    """
    Regression test (Medium #2):
    When submitting a `time_off` request with valid `ptoDayIndices`, `submit_swap_request_db`
    must persist `validated.d1_day_idx` / `validated.d2_day_idx` (the canonical sorted bounds
    of `ptoDayIndices`) instead of raw conflicting or out-of-range `driver1DayIdx` / `driver2DayIdx`.
    """
    await _seed_primary_and_stacked_blocks(
        async_db_session,
        primary_start=date(2026, 12, 9),
        primary_assignments=[
            (2, "102", "Morning", "Alex"),
            (3, "102", "Morning", "Alex"),
        ],
    )
    pinned_today = date(2026, 12, 11)  # Day 2 = Dec 11

    # Case 1: Out-of-range driver1DayIdx (-1) and driver2DayIdx (99) with valid unsorted ptoDayIndices
    res_oob = await submit_swap_request_db(
        SwapRequestCreatePayload(
            weekOf="2026-12-09",
            driver1="Alex",
            driver2=TIME_OFF_PARTNER_KEY,
            requestKind="time_off",
            driver1DayIdx=-1,
            driver2DayIdx=99,
            ptoDayIndices=[4, 2, 3],
            vacatedSlots=[{"day_idx": 2, "shift": "Morning", "vehicle": "102"}],
            notes="Family event",
        ),
        async_db_session,
        auth_context=_MGR_CTX,
        today=pinned_today,
    )
    assert res_oob.success is True
    assert res_oob.request.driver1DayIdx == 2
    assert res_oob.request.driver2DayIdx == 4
    assert res_oob.request.ptoDayIndices == [2, 3, 4]
    assert "Day -1" not in (res_oob.request.driver1Day or "")

    orm_oob = await async_db_session.get(SwapRequest, res_oob.id)
    assert orm_oob is not None
    assert orm_oob.driver1DayIdx == 2
    assert orm_oob.driver2DayIdx == 4
    assert orm_oob.pto_day_indices == [2, 3, 4]
    assert orm_oob.vacated_slots == [
        {"day_idx": 2, "shift": "Morning", "vehicle": "102"}
    ]

    # Case 2: Conflicting past/in-range driver1DayIdx (0) and driver2DayIdx (13) with valid ptoDayIndices [5, 6]
    res_conflict = await submit_swap_request_db(
        SwapRequestCreatePayload(
            weekOf="2026-12-09",
            driver1="Alex",
            driver2=TIME_OFF_PARTNER_KEY,
            requestKind="time_off",
            driver1DayIdx=0,
            driver2DayIdx=13,
            ptoDayIndices=[5, 6],
            vacatedSlots=[],
            notes="Personal days",
        ),
        async_db_session,
        auth_context=_MGR_CTX,
        today=pinned_today,
    )
    assert res_conflict.request.driver1DayIdx == 5
    assert res_conflict.request.driver2DayIdx == 6
    assert res_conflict.request.ptoDayIndices == [5, 6]

    orm_conflict = await async_db_session.get(SwapRequest, res_conflict.id)
    assert orm_conflict is not None
    assert orm_conflict.driver1DayIdx == 5
    assert orm_conflict.driver2DayIdx == 6
    assert orm_conflict.pto_day_indices == [5, 6]

    # Approve Case 1 and verify schedule vacation & unavailable_days reflect only [2, 3, 4]
    approved = await update_swap_status_db(
        res_oob.id,
        SwapStatusUpdatePayload(status="Approved"),
        async_db_session,
        auth_context=_MGR_CTX,
        today=pinned_today,
    )
    assert approved.status == "Approved"
    assert approved.scheduleUpdated is True

    meta1 = await async_db_session.get(ActiveScheduleMetadataORM, 1)
    assert meta1 is not None
    assert meta1.grid_lookup_serialized.get("2|102|Morning") == OPEN_SHIFT_LABEL

    alex_orm = await async_db_session.get(DriverProfileORM, "Alex")
    assert alex_orm is not None
    unavail = set(alex_orm.to_domain().unavailable_days)
    assert {2, 3, 4}.issubset(unavail)
    assert -1 not in unavail
    assert 99 not in unavail


# ==============================================================================
# TASK 6 (`R-SCHEDULE-CONSISTENCY-8` / `A9`): VOLUNTARY ONE-SEAT PICKUP EXCEPTION
# ==============================================================================


@pytest.mark.asyncio
async def test_r8_voluntary_saturday_pickup_single_seat_exception_preserves_profile_and_next_week(
    async_db_session: AsyncSession,
) -> None:
    """
    R-8 Scenario 1 / A9 Positive Control:
    A driver who normally has Saturdays off requests ONE specific open Saturday seat.
    - Pending / declined / reverted requests never grant consent; Driver cannot self-approve;
      wrong driver cannot submit on their behalf.
    - Manager approval assigns ONLY that single Saturday seat.
    - DriverProfile (`available_weekdays`, `unavailable_days`) and next week's Saturday
      remain completely unchanged.
    - Mid-cycle freeze preserves the approved Saturday pickup, counts it toward actual-work
      safety streaks, and subsequent W2 re-solve keeps W2 Saturday OFF.
    """
    from src.mid_cycle_freeze import extract_locked_cycle_state
    from src.solver import FleetScheduleSolver

    week1_start = date(
        2026, 10, 25
    )  # Sun Oct 25 -> day 6 = Sat Oct 31, day 13 = Sat Nov 7
    await _seed_basic_roster(
        async_db_session,
        driver_names=("Alex", "Taylor"),
        vehicle_ids=("102", "103"),
        week1_start=week1_start,
    )
    # Configure Alex so Saturday (wkday=6) is normally OFF (`available_weekdays=[0..5]`), no PTO.
    alex_orm = (
        (
            await async_db_session.execute(
                select(DriverProfileORM)
                .options(
                    selectinload(DriverProfileORM.available_weekday_rows),
                    selectinload(DriverProfileORM.unavailable_day_rows),
                )
                .where(DriverProfileORM.name == "Alex")
            )
        )
        .scalars()
        .one()
    )
    alex_dom = alex_orm.to_domain()
    alex_dom.available_weekdays = [0, 1, 2, 3, 4, 5]
    alex_dom.unavailable_days = []
    await async_db_session.delete(alex_orm)
    await async_db_session.flush()
    async_db_session.add(
        DriverProfileORM.from_domain(
            alex_dom, roster_order=0, valid_vehicle_ids={"102", "103"}
        )
    )
    # Alex works Tue..Fri (days 2..5 = 4 days); Sat W1 (day 6) and Sat W2 (day 13) are OPEN.
    day_rows = [
        (2, 1, "Tue 27th", "2026-10-27"),
        (3, 1, "Wed 28th", "2026-10-28"),
        (4, 1, "Thu 29th", "2026-10-29"),
        (5, 1, "Fri 30th", "2026-10-30"),
    ]
    grid_ser: dict[str, str] = {
        "6|102|Morning": OPEN_SHIFT_LABEL,
        "13|102|Morning": OPEN_SHIFT_LABEL,
        "7|102|Morning": OPEN_SHIFT_LABEL,
        "8|102|Morning": OPEN_SHIFT_LABEL,
    }
    for d_idx, wk_n, lbl, iso_s in day_rows:
        async_db_session.add(
            AssignmentRecordORM(
                day_idx=d_idx,
                week_num=wk_n,
                day_label=lbl,
                calendar_date=iso_s,
                vehicle="102",
                shift="Morning",
                driver="Alex",
            )
        )
        grid_ser[f"{d_idx}|102|Morning"] = "Alex"
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            grid_lookup_serialized=grid_ser,
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    await async_db_session.commit()

    sat_w1_payload = SwapRequestCreatePayload(
        weekOf="2026-10-25",
        driver1="Alex",
        driver2=OPEN_SHIFTS_KEY,
        driver2DayIdx=6,
        driver2Shift="Morning",
        driver2Vehicle="102",
        status="Approved",  # Driver must be forced to Pending
    )

    # 1. Wrong driver (Taylor PIN) cannot submit pickup for Alex
    with pytest.raises(AuthorizationError):
        await submit_swap_request_db(
            sat_w1_payload,
            async_db_session,
            auth_context=_TAYLOR_DRV_CTX,
            today=date(2026, 10, 25),
        )
    assert (await async_db_session.execute(select(SwapRequest))).scalars().all() == []

    # 2. Alex submits voluntary Saturday W1 pickup -> forced Pending, schedule NOT mutated
    submitted = await submit_swap_request_db(
        sat_w1_payload,
        async_db_session,
        auth_context=_ALEX_DRV_CTX,
        today=date(2026, 10, 25),
    )
    assert submitted.status == "Pending"
    assert submitted.scheduleUpdated is False
    assert submitted.request.submittedByRole == "driver"
    await async_db_session.commit()

    # Pending request grants zero consent: day 6 is still OPEN
    meta_pending = await async_db_session.get(ActiveScheduleMetadataORM, 1)
    assert meta_pending is not None
    assert meta_pending.grid_lookup_serialized["6|102|Morning"] == OPEN_SHIFT_LABEL

    # 3. Driver cannot self-approve
    with pytest.raises(AuthorizationError):
        await update_swap_status_db(
            submitted.id,
            SwapStatusUpdatePayload(status="Approved"),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=date(2026, 10, 25),
        )

    # 4. Manager approves -> ONLY W1 Saturday (day 6) assigned; profile & W2 Saturday unchanged
    approved = await update_swap_status_db(
        submitted.id,
        SwapStatusUpdatePayload(status="Approved"),
        async_db_session,
        auth_context=_MGR_CTX,
        today=date(2026, 10, 25),
    )
    assert approved.status == "Approved"
    assert approved.scheduleUpdated is True
    await async_db_session.commit()

    meta_after = await async_db_session.get(ActiveScheduleMetadataORM, 1)
    assert meta_after is not None
    assert meta_after.grid_lookup_serialized["6|102|Morning"] == "Alex"
    assert meta_after.grid_lookup_serialized["13|102|Morning"] == OPEN_SHIFT_LABEL

    # Re-approving an already-Approved request fails closed with zero mutation
    with pytest.raises(SwapConflictError, match="already 'Approved'"):
        await update_swap_status_db(
            submitted.id,
            SwapStatusUpdatePayload(status="Approved"),
            async_db_session,
            auth_context=_MGR_CTX,
            today=date(2026, 10, 25),
        )

    # DriverProfile standing rules untouched
    alex_after = (
        (
            await async_db_session.execute(
                select(DriverProfileORM)
                .options(
                    selectinload(DriverProfileORM.available_weekday_rows),
                    selectinload(DriverProfileORM.unavailable_day_rows),
                )
                .where(DriverProfileORM.name == "Alex")
            )
        )
        .scalars()
        .one()
    ).to_domain()
    assert alex_after.available_weekdays == [0, 1, 2, 3, 4, 5]
    assert alex_after.unavailable_days == []

    # 5. Approved Saturday pickup counts toward actual-work safety streak:
    #    Alex now works Tue(2)..Sat(6) = 5 days; picking up Sun(7) = 6 days (allowed),
    #    then picking up Mon(8) = 7th consecutive day -> REJECTED!
    sun_w2 = await submit_swap_request_db(
        SwapRequestCreatePayload(
            weekOf="2026-10-25",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver2DayIdx=7,
            driver2Shift="Morning",
            driver2Vehicle="102",
        ),
        async_db_session,
        auth_context=_MGR_CTX,
        today=date(2026, 10, 25),
    )
    await update_swap_status_db(
        sun_w2.id,
        SwapStatusUpdatePayload(status="Approved"),
        async_db_session,
        auth_context=_MGR_CTX,
        today=date(2026, 10, 25),
    )
    await async_db_session.commit()

    with pytest.raises(SwapConflictError, match="consecutive"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=8,
                driver2Shift="Morning",
                driver2Vehicle="102",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=date(2026, 10, 25),
        )

    # 6. Mid-cycle freeze preserves approved W1 Saturday pickup & keeps W2 Saturday OFF
    fleet = [VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=1)]
    drivers = [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=6,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5],  # Saturday OFF
            unavailable_days=[],
        ),
        DriverProfile(
            name="Taylor",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=6,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5],  # Saturday OFF
            unavailable_days=[],
        ),
    ]
    cd = CycleDateConfig(week1_start=week1_start, cycle_length_days=14)
    prev_grid: dict[tuple[int, str, str], str] = {
        (2, "102", "Morning"): "Alex",
        (3, "102", "Morning"): "Alex",
        (4, "102", "Morning"): "Alex",
        (5, "102", "Morning"): "Alex",
        (6, "102", "Morning"): "Alex",  # Approved Saturday W1 pickup
    }
    prev_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=fleet,
        driver_profiles=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        assignments=[],
        grid_lookup=prev_grid,
        driver_lookup={("Alex", d): ("Morning", "102") for d in range(2, 7)},
        config=SolverConfig(time_limit_seconds=5.0, use_rank_priority_mode=False),
    )
    locked = extract_locked_cycle_state(
        prev_res, fleet, drivers, num_days=14, freeze_before_day_idx=7
    )
    assert locked.locked_slot_occupants[(6, "102", "Morning")] == "Alex"
    assert locked.locked_driver_work[("Alex", 6)] == 1
    assert locked.pre_cutoff_consecutive_streak["Alex"] == 5

    solved = FleetScheduleSolver(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=SolverConfig(
            time_limit_seconds=5.0,
            use_rank_priority_mode=False,
            freeze_before_day_idx=7,
        ),
        previous_result=prev_res,
    ).solve()
    assert solved.grid_lookup[(6, "102", "Morning")] == "Alex"
    assert solved.grid_lookup[(13, "102", "Morning")] != "Alex"


@pytest.mark.asyncio
async def test_r8_gap_a_two_crew_qualification_enforced_on_pickup_submit_and_approve(
    async_db_session: AsyncSession,
) -> None:
    """
    R-8 Gap A: Unqualified driver (`two_person_qualified=False`) MUST be rejected with
    `SwapConflictError` on BOTH submit AND manager approval for 2-crew vehicles on Primary
    (via `id=5` `vehicle_crew_sizes` and Seat-2 grid presence) AND Stacked (`id=3`).
    Revoking qualification while `Pending` also blocks approval.
    """
    week1_primary = date(2026, 10, 25)
    week1_stacked = date(2026, 11, 8)
    await _seed_basic_roster(
        async_db_session,
        driver_names=("Alex", "Taylor"),
        vehicle_ids=("101", "102"),
        week1_start=week1_primary,
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            grid_lookup_serialized={
                "3|101|Morning": OPEN_SHIFT_LABEL,
                f"3|101|Morning{SEAT_2_SUFFIX}": OPEN_SHIFT_LABEL,
                "4|102|Morning": OPEN_SHIFT_LABEL,
                f"4|102|Morning{SEAT_2_SUFFIX}": OPEN_SHIFT_LABEL,
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    # Only Alex is 2-person qualified; Taylor is NOT. Van 101 is crew_size=2 in id=5.
    # Van 102 is crew_size=1 in id=5, but has Seat 2 present in grid on day 4.
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=EMAIL_SETTINGS_META_ID,
            status="SETTINGS",
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "vehicle_crew_sizes": {"101": 2, "102": 1},
                        "driver_two_person_qualified": {"Alex": True, "Taylor": False},
                    }
                )
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    stacked_fleet = [
        VehicleSpec(vehicle_id="201", status="Active", shifts_per_day=2, crew_size=2)
    ]
    stacked_drivers = [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            two_person_qualified=True,
        ),
        DriverProfile(
            name="Taylor",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[],
            two_person_qualified=False,
        ),
    ]
    stacked_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=stacked_fleet,
        driver_profiles=stacked_drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=week1_stacked),
        assignments=[],
        grid_lookup={
            (2, "201", "Morning"): OPEN_SHIFT_LABEL,
            (2, "201", f"Morning{SEAT_2_SUFFIX}"): OPEN_SHIFT_LABEL,
        },
        driver_lookup={},
        config=SolverConfig(),
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=STACKED_BLOCKS_META_ID,
            status="STACKED_BLOCKS (1)",
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "blocks": [
                            _serialize_schedule_result(stacked_res, block_label="Nov 8")
                        ]
                    }
                )
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    await async_db_session.commit()
    pinned_today = date(2026, 10, 25)

    # 1. Unqualified Taylor rejected on SUBMIT (Primary crew_size=2, Seat-2 grid, and Stacked crew_size=2)
    for wk_of, d_idx, vid, shf in (
        ("2026-10-25", 3, "101", "Morning"),
        ("2026-10-25", 4, "102", f"Morning{SEAT_2_SUFFIX}"),
        ("2026-11-08", 2, "201", "Morning"),
    ):
        with pytest.raises(SwapConflictError, match="2-person|2-Person|qualified"):
            await submit_swap_request_db(
                SwapRequestCreatePayload(
                    weekOf=wk_of,
                    driver1="Taylor",
                    driver2=OPEN_SHIFTS_KEY,
                    driver2DayIdx=d_idx,
                    driver2Shift=shf,
                    driver2Vehicle=vid,
                ),
                async_db_session,
                auth_context=_TAYLOR_DRV_CTX,
                today=pinned_today,
            )
    assert (await async_db_session.execute(select(SwapRequest))).scalars().all() == []

    # 2. Pre-existing Pending unqualified pickups rejected on APPROVAL (Primary & Stacked) with zero DB mutation
    async_db_session.add_all(
        [
            SwapRequest(
                id="SWP-UNQUAL-PRIM",
                submittedAt="2026-10-25",
                weekOf="2026-10-25",
                driver1="Taylor",
                driver2=OPEN_SHIFTS_KEY,
                driver1DayIdx=None,
                driver2DayIdx=3,
                driver2Shift="Morning",
                driver2Vehicle="101",
                openShiftRequestMode="pickup",
                request_kind="pickup",
                status="Pending",
            ),
            SwapRequest(
                id="SWP-UNQUAL-STK",
                submittedAt="2026-10-25",
                weekOf="2026-11-08",
                driver1="Taylor",
                driver2=OPEN_SHIFTS_KEY,
                driver1DayIdx=None,
                driver2DayIdx=2,
                driver2Shift="Morning",
                driver2Vehicle="201",
                openShiftRequestMode="pickup",
                request_kind="pickup",
                status="Pending",
            ),
        ]
    )
    await async_db_session.commit()

    for req_id in ("SWP-UNQUAL-PRIM", "SWP-UNQUAL-STK"):
        with pytest.raises(SwapConflictError, match="2-person|2-Person|qualified"):
            await update_swap_status_db(
                req_id,
                SwapStatusUpdatePayload(status="Approved"),
                async_db_session,
                auth_context=_MGR_CTX,
                today=pinned_today,
            )
    assert (
        await async_db_session.execute(select(AssignmentRecordORM))
    ).scalars().all() == []

    # 3. Qualified Alex succeeds on submit, then revoking Alex's qualification blocks approval!
    alex_req = await submit_swap_request_db(
        SwapRequestCreatePayload(
            weekOf="2026-10-25",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver2DayIdx=3,
            driver2Shift="Morning",
            driver2Vehicle="101",
        ),
        async_db_session,
        auth_context=_ALEX_DRV_CTX,
        today=pinned_today,
    )
    await async_db_session.commit()

    # Revoke Alex's 2-person qualification in id=5 before approval
    meta5 = await async_db_session.get(
        ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID
    )
    assert meta5 is not None
    meta5.grid_lookup_serialized = {
        PAYLOAD_JSON_KEY: json.dumps(
            {
                "vehicle_crew_sizes": {"101": 2, "102": 1},
                "driver_two_person_qualified": {"Alex": False, "Taylor": False},
            }
        )
    }
    await async_db_session.commit()

    with pytest.raises(SwapConflictError, match="2-person|2-Person|qualified"):
        await update_swap_status_db(
            alex_req.id,
            SwapStatusUpdatePayload(status="Approved"),
            async_db_session,
            auth_context=_MGR_CTX,
            today=pinned_today,
        )

    # Restore Alex qualification -> approval succeeds cleanly on Primary & Stacked!
    meta5.grid_lookup_serialized = {
        PAYLOAD_JSON_KEY: json.dumps(
            {
                "vehicle_crew_sizes": {"101": 2, "102": 1},
                "driver_two_person_qualified": {"Alex": True, "Taylor": False},
            }
        )
    }
    await async_db_session.commit()

    ok_prim = await update_swap_status_db(
        alex_req.id,
        SwapStatusUpdatePayload(status="Approved"),
        async_db_session,
        auth_context=_MGR_CTX,
        today=pinned_today,
    )
    assert ok_prim.status == "Approved"
    assert ok_prim.scheduleUpdated is True

    ok_stk_sub = await submit_swap_request_db(
        SwapRequestCreatePayload(
            weekOf="2026-11-08",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver2DayIdx=2,
            driver2Shift="Morning",
            driver2Vehicle="201",
        ),
        async_db_session,
        auth_context=_ALEX_DRV_CTX,
        today=pinned_today,
    )
    ok_stk_app = await update_swap_status_db(
        ok_stk_sub.id,
        SwapStatusUpdatePayload(status="Approved"),
        async_db_session,
        auth_context=_MGR_CTX,
        today=pinned_today,
    )
    assert ok_stk_app.status == "Approved"
    assert ok_stk_app.scheduleUpdated is True


@pytest.mark.asyncio
async def test_r8_gap_b_approved_pto_and_specific_date_blackout_rejected_on_pickup(
    async_db_session: AsyncSession,
) -> None:
    """
    R-8 Gap B: Pickup MUST be rejected with `SwapConflictError` on BOTH submit and approval when
    `driver1` has (i) an Approved `time_off` SwapRequest covering `d2_iso`, (ii) Primary
    `DriverUnavailableDayORM` covering `day2`, or (iii) Stacked `unavailable_days` covering `day2`.
    Primary's `day_idx=2` blackout MUST NOT falsely block non-overlapping Stacked `day_idx=2`.
    """
    week1_primary = date(2026, 10, 25)  # day 2 = Oct 27, day 4 = Oct 29
    week1_stacked = date(2026, 11, 8)  # day 2 = Nov 10, day 5 = Nov 13
    await _seed_basic_roster(
        async_db_session,
        driver_names=("Alex", "Taylor"),
        vehicle_ids=("102", "103"),
        week1_start=week1_primary,
    )
    # Give Alex a specific-date blackout on Primary day 2 (2026-10-27) in DriverUnavailableDayORM
    async_db_session.add(DriverUnavailableDayORM(driver_name="Alex", day_idx=2))
    # Give Alex an Approved time_off SwapRequest covering Primary day 4 (2026-10-29) ONLY
    async_db_session.add(
        SwapRequest(
            id="SWP-PTO-APPROVED",
            submittedAt="2026-10-25",
            weekOf="2026-10-25",
            driver1="Alex",
            driver2=TIME_OFF_PARTNER_KEY,
            driver1DayIdx=4,
            driver2DayIdx=4,
            request_kind="time_off",
            openShiftRequestMode="swap",
            pto_day_indices=[4],
            vacated_slots=[],
            status="Approved",
        )
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            grid_lookup_serialized={
                "2|102|Morning": OPEN_SHIFT_LABEL,
                "4|102|Morning": OPEN_SHIFT_LABEL,
                "5|102|Morning": OPEN_SHIFT_LABEL,
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    # Stacked block: Alex has blackout on Stacked day 5 (2026-11-13), NOT day 2 (2026-11-10)
    stacked_fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    stacked_drivers = [
        DriverProfile(
            name="Alex",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            unavailable_days=[5],
        )
    ]
    stacked_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=stacked_fleet,
        driver_profiles=stacked_drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=week1_stacked),
        assignments=[],
        grid_lookup={
            (2, "102", "Morning"): OPEN_SHIFT_LABEL,
            (5, "102", "Morning"): OPEN_SHIFT_LABEL,
        },
        driver_lookup={},
        config=SolverConfig(),
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=STACKED_BLOCKS_META_ID,
            status="STACKED_BLOCKS (1)",
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "blocks": [
                            _serialize_schedule_result(stacked_res, block_label="Nov 8")
                        ]
                    }
                )
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    await async_db_session.commit()
    pinned_today = date(2026, 10, 25)

    # 1. All 3 blackout sources rejected at SUBMIT
    for wk_of, d_idx in (
        ("2026-10-25", 2),  # Primary DriverUnavailableDayORM
        ("2026-10-25", 4),  # Approved time_off SwapRequest
        ("2026-11-08", 5),  # Stacked unavailable_days
    ):
        with pytest.raises(SwapConflictError, match="PTO|blackout|unavailable"):
            await submit_swap_request_db(
                SwapRequestCreatePayload(
                    weekOf=wk_of,
                    driver1="Alex",
                    driver2=OPEN_SHIFTS_KEY,
                    driver2DayIdx=d_idx,
                    driver2Shift="Morning",
                    driver2Vehicle="102",
                ),
                async_db_session,
                auth_context=_ALEX_DRV_CTX,
                today=pinned_today,
            )

    # 2. All 3 blackout sources rejected at APPROVAL on pre-existing Pending rows (zero DB writes)
    async_db_session.add_all(
        [
            SwapRequest(
                id="SWP-PTO-CONFLICT-1",
                submittedAt="2026-10-25",
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver1DayIdx=None,
                driver2DayIdx=2,
                driver2Shift="Morning",
                driver2Vehicle="102",
                openShiftRequestMode="pickup",
                request_kind="pickup",
                status="Pending",
            ),
            SwapRequest(
                id="SWP-PTO-CONFLICT-2",
                submittedAt="2026-10-25",
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver1DayIdx=None,
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="102",
                openShiftRequestMode="pickup",
                request_kind="pickup",
                status="Pending",
            ),
            SwapRequest(
                id="SWP-PTO-CONFLICT-3",
                submittedAt="2026-10-25",
                weekOf="2026-11-08",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver1DayIdx=None,
                driver2DayIdx=5,
                driver2Shift="Morning",
                driver2Vehicle="102",
                openShiftRequestMode="pickup",
                request_kind="pickup",
                status="Pending",
            ),
        ]
    )
    await async_db_session.commit()

    for rid in ("SWP-PTO-CONFLICT-1", "SWP-PTO-CONFLICT-2", "SWP-PTO-CONFLICT-3"):
        with pytest.raises(SwapConflictError, match="PTO|blackout|unavailable"):
            await update_swap_status_db(
                rid,
                SwapStatusUpdatePayload(status="Approved"),
                async_db_session,
                auth_context=_MGR_CTX,
                today=pinned_today,
            )
    assert (
        await async_db_session.execute(select(AssignmentRecordORM))
    ).scalars().all() == []

    # 3. Non-regression: Primary's day_idx=2 blackout (Oct 27) MUST NOT block Stacked day_idx=2 (Nov 10)
    ok_stk = await submit_swap_request_db(
        SwapRequestCreatePayload(
            weekOf="2026-11-08",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver2DayIdx=2,
            driver2Shift="Morning",
            driver2Vehicle="102",
        ),
        async_db_session,
        auth_context=_ALEX_DRV_CTX,
        today=pinned_today,
    )
    approved_stk = await update_swap_status_db(
        ok_stk.id,
        SwapStatusUpdatePayload(status="Approved"),
        async_db_session,
        auth_context=_MGR_CTX,
        today=pinned_today,
    )
    assert approved_stk.status == "Approved"
    assert approved_stk.scheduleUpdated is True


@pytest.mark.asyncio
async def test_r8_gap_c_seventh_consecutive_day_rejected_within_and_across_cycles(
    async_db_session: AsyncSession,
) -> None:
    """
    R-8 Gap C: 7th consecutive working day (`> 6`) MUST be rejected with `SwapConflictError`
    on BOTH submit and approval:
    1. Within a single cycle (6 worked + pickup 7th; and bridging a gap to 7).
    2. Across archived cycle trailing days (`ARCHIVE_SNAPSHOTS_META_ID` `id=4`) into Primary leading days `0..5`.
    3. Across live Primary trailing days into Stacked leading days.
    4. `CALLED OUT` cells break the streak and DO allow pickup when actual worked streak <= 6.
    """
    archive_start = date(2026, 10, 11)  # days 10..13 = Oct 21..24 (4 trailing days)
    primary_start = date(2026, 10, 25)  # day 0 = Oct 25 .. day 13 = Nov 7
    stacked_start = date(2026, 11, 8)  # day 0 = Nov 8 .. day 13 = Nov 21
    await _seed_basic_roster(
        async_db_session,
        driver_names=("Alex", "Taylor"),
        vehicle_ids=("102", "103"),
        week1_start=primary_start,
    )
    # Primary:
    # - Alex works days 0, 1 (Oct 25, 26 -> combined with archived Oct 21..24 = 6 consecutive days!)
    #   Day 2 (Oct 27) is OPEN -> picking up day 2 makes 7 days across archive boundary!
    # - Alex ALSO works days 9, 10, 11, 12, 13 (Nov 3..7 = 5 trailing days in Primary)
    # - Taylor works days 4, 5, 6, 8, 9, 10 -> picking up day 7 bridges a 7-day streak!
    primary_assigns = [
        (0, "102", "Morning", "Alex"),
        (1, "102", "Morning", "Alex"),
        (9, "102", "Morning", "Alex"),
        (10, "102", "Morning", "Alex"),
        (11, "102", "Morning", "Alex"),
        (12, "102", "Morning", "Alex"),
        (13, "102", "Morning", "Alex"),
        (4, "103", "Morning", "Taylor"),
        (5, "103", "Morning", "Taylor"),
        (6, "103", "Morning", "Taylor"),
        (8, "103", "Morning", "Taylor"),
        (9, "103", "Morning", "Taylor"),
        (10, "103", "Morning", "Taylor"),
    ]
    cd_prim = CycleDateConfig(week1_start=primary_start)
    day_map_p = {d[0]: d for d in cd_prim.day_labels}
    grid_prim: dict[str, str] = {
        "2|102|Morning": OPEN_SHIFT_LABEL,
        "7|103|Morning": OPEN_SHIFT_LABEL,
    }
    for d_idx, vid, shf, drv in primary_assigns:
        _, wk_n, lbl, iso_s = day_map_p[d_idx]
        async_db_session.add(
            AssignmentRecordORM(
                day_idx=d_idx,
                week_num=wk_n,
                day_label=lbl,
                calendar_date=iso_s,
                vehicle=vid,
                shift=shf,
                driver=drv,
            )
        )
        grid_prim[f"{d_idx}|{vid}|{shf}"] = drv
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            grid_lookup_serialized=grid_prim,
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    # Archive (id=4): Alex worked trailing days 10, 11, 12, 13 (Oct 21..24)
    arch_fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    arch_drivers = [d for d in get_default_drivers() if d.name in ("Alex", "Taylor")]
    arch_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=arch_fleet,
        driver_profiles=arch_drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=archive_start),
        assignments=[],
        grid_lookup={
            (10, "102", "Morning"): "Alex",
            (11, "102", "Morning"): "Alex",
            (12, "102", "Morning"): "Alex",
            (13, "102", "Morning"): "Alex",
        },
        driver_lookup={("Alex", d): ("Morning", "102") for d in (10, 11, 12, 13)},
        config=SolverConfig(),
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=ARCHIVE_SNAPSHOTS_META_ID,
            status="ARCHIVE_SNAPSHOTS (1)",
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "snapshots": {
                            "cycle-2026-10-11": _serialize_schedule_result(
                                arch_res, block_label="Oct 11"
                            )
                        }
                    }
                )
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    # Stacked (id=3): Alex works day 0 (Nov 8 -> 6th consecutive day after Primary Nov 3..7);
    # day 1 (Nov 9) is OPEN -> picking up day 1 makes 7 consecutive days across live blocks!
    stacked_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=arch_fleet,
        driver_profiles=arch_drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=stacked_start),
        assignments=[],
        grid_lookup={
            (0, "102", "Morning"): "Alex",
            (1, "102", "Morning"): OPEN_SHIFT_LABEL,
        },
        driver_lookup={("Alex", 0): ("Morning", "102")},
        config=SolverConfig(),
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=STACKED_BLOCKS_META_ID,
            status="STACKED_BLOCKS (1)",
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "blocks": [
                            _serialize_schedule_result(stacked_res, block_label="Nov 8")
                        ]
                    }
                )
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    await async_db_session.commit()
    pinned_today = date(2026, 10, 25)

    # 1. Cross-cycle archive -> Primary 7th day rejected on SUBMIT
    with pytest.raises(SwapConflictError, match="consecutive"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=2,
                driver2Shift="Morning",
                driver2Vehicle="102",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=pinned_today,
        )

    # 2. Within-cycle gap-bridging 7th day rejected on SUBMIT
    with pytest.raises(SwapConflictError, match="consecutive"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Taylor",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=7,
                driver2Shift="Morning",
                driver2Vehicle="103",
            ),
            async_db_session,
            auth_context=_TAYLOR_DRV_CTX,
            today=pinned_today,
        )

    # 3. Cross-cycle live Primary -> Stacked 7th day rejected on SUBMIT
    with pytest.raises(SwapConflictError, match="consecutive"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-11-08",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=1,
                driver2Shift="Morning",
                driver2Vehicle="102",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=pinned_today,
        )

    # 4. Pre-existing Pending 7th-day pickups rejected on APPROVAL with zero DB mutation
    async_db_session.add_all(
        [
            SwapRequest(
                id="SWP-7D-ARCH",
                submittedAt="2026-10-25",
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver1DayIdx=None,
                driver2DayIdx=2,
                driver2Shift="Morning",
                driver2Vehicle="102",
                openShiftRequestMode="pickup",
                request_kind="pickup",
                status="Pending",
            ),
            SwapRequest(
                id="SWP-7D-STK",
                submittedAt="2026-10-25",
                weekOf="2026-11-08",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver1DayIdx=None,
                driver2DayIdx=1,
                driver2Shift="Morning",
                driver2Vehicle="102",
                openShiftRequestMode="pickup",
                request_kind="pickup",
                status="Pending",
            ),
        ]
    )
    await async_db_session.commit()
    for rid in ("SWP-7D-ARCH", "SWP-7D-STK"):
        with pytest.raises(SwapConflictError, match="consecutive"):
            await update_swap_status_db(
                rid,
                SwapStatusUpdatePayload(status="Approved"),
                async_db_session,
                auth_context=_MGR_CTX,
                today=pinned_today,
            )

    # 5. CALLED OUT cell in archived snapshot breaks the streak -> pickup IS allowed!
    arch_res_co = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=arch_fleet,
        driver_profiles=arch_drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=archive_start),
        assignments=[],
        grid_lookup={
            (10, "102", "Morning"): "Alex",
            (11, "102", "Morning"): "Alex",
            (12, "102", "Morning"): "CALLED OUT: Alex",
            (13, "102", "Morning"): "Alex",
        },
        driver_lookup={
            ("Alex", 10): ("Morning", "102"),
            ("Alex", 11): ("Morning", "102"),
            ("Alex", 12): ("CALLED OUT (Morning)", "102"),
            ("Alex", 13): ("Morning", "102"),
        },
        config=SolverConfig(),
    )
    meta4 = await async_db_session.get(
        ActiveScheduleMetadataORM, ARCHIVE_SNAPSHOTS_META_ID
    )
    assert meta4 is not None
    meta4.grid_lookup_serialized = {
        PAYLOAD_JSON_KEY: json.dumps(
            {
                "snapshots": {
                    "cycle-2026-10-11": _serialize_schedule_result(
                        arch_res_co, block_label="Oct 11"
                    )
                }
            }
        )
    }
    await async_db_session.commit()

    # Now streak is only Oct 24..27 = 4 days -> approval of SWP-7D-ARCH succeeds!
    ok_after_co = await update_swap_status_db(
        "SWP-7D-ARCH",
        SwapStatusUpdatePayload(status="Approved"),
        async_db_session,
        auth_context=_MGR_CTX,
        today=pinned_today,
    )
    assert ok_after_co.status == "Approved"
    assert ok_after_co.scheduleUpdated is True


@pytest.mark.asyncio
async def test_r8_gap_d_strict_open_seat_active_vehicle_seat2_and_active_roster_binding(
    async_db_session: AsyncSession,
) -> None:
    """
    R-8 Gap D / D-009:
    1. `CALLED OUT: ...` cells are NOT open for pickup (must be vacated to OPEN first) on
       submit, approval, and direct `apply_swap_to_schedule_db` / `_apply_swap_or_revert_on_schedule_result`.
    2. Nonexistent vehicle, grounded vehicle (`is_active_on_day(day2) is False`), stale
       `"Morning (Seat 2)"` key after `2 -> 1` crew change, and inactive/non-roster driver
       are all rejected with `SwapConflictError` on BOTH submit and approval (zero DB mutation).
    """
    from src.database import VehicleGroundedDayORM

    week1_start = date(2026, 10, 25)
    await _seed_basic_roster(
        async_db_session,
        driver_names=("Alex", "Taylor"),
        vehicle_ids=("102", "103"),
        week1_start=week1_start,
    )
    # Ground Van 103 starting day 4 (active on day 3, grounded on days 4..13)
    v103 = await async_db_session.get(VehicleSpecORM, "103")
    assert v103 is not None
    v103.status = "Grounded"
    async_db_session.add(
        VehicleGroundedDayORM(vehicle_id="103", grounded_from_day_idx=4)
    )
    # Add an Inactive driver "Jordan"
    jordan_dom = next(d for d in get_default_drivers() if d.name == "Jordan")
    jordan_dom.status = "Inactive"
    async_db_session.add(
        DriverProfileORM.from_domain(
            jordan_dom, roster_order=2, valid_vehicle_ids={"102", "103"}
        )
    )
    # Van 102 is 1-crew (no Seat 2 in grid after 2 -> 1 re-solve)
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=EMAIL_SETTINGS_META_ID,
            status="SETTINGS",
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "vehicle_crew_sizes": {"102": 1, "103": 1},
                        "driver_two_person_qualified": {"Alex": True, "Taylor": True},
                    }
                )
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            grid_lookup_serialized={
                "2|102|Morning": "CALLED OUT: Taylor",
                "3|102|Morning": OPEN_SHIFT_LABEL,
                "3|103|Morning": OPEN_SHIFT_LABEL,
                "4|103|Morning": OPEN_SHIFT_LABEL,  # Grounded on day 4!
            },
            driver_lookup_serialized={},
            saved_at=datetime.now(UTC),
        )
    )
    await async_db_session.commit()
    pinned_today = date(2026, 10, 25)

    # 1. CALLED OUT cell rejected at SUBMIT
    with pytest.raises(SwapConflictError, match="CALLED OUT|vacated|not open"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=2,
                driver2Shift="Morning",
                driver2Vehicle="102",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=pinned_today,
        )

    # 2. Nonexistent vehicle "999" rejected at SUBMIT
    with pytest.raises(SwapConflictError, match="Vehicle|fleet|exist"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=3,
                driver2Shift="Morning",
                driver2Vehicle="999",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=pinned_today,
        )

    # 3. Grounded vehicle on day 4 rejected at SUBMIT (even if grid cell says OPEN)
    with pytest.raises(SwapConflictError, match="grounded|inactive"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=4,
                driver2Shift="Morning",
                driver2Vehicle="103",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=pinned_today,
        )

    # 4. Stale Seat-2 key after 2 -> 1 re-solve rejected at SUBMIT
    with pytest.raises(SwapConflictError, match="Seat 2|2-person|crew"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=3,
                driver2Shift=f"Morning{SEAT_2_SUFFIX}",
                driver2Vehicle="102",
            ),
            async_db_session,
            auth_context=_ALEX_DRV_CTX,
            today=pinned_today,
        )

    # 5. Inactive driver ("Jordan") and non-roster driver ("GhostDriver") rejected at SUBMIT
    with pytest.raises(SwapConflictError, match="Inactive|Active|roster"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Jordan",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=3,
                driver2Shift="Morning",
                driver2Vehicle="102",
            ),
            async_db_session,
            auth_context=_MGR_CTX,
            today=pinned_today,
        )
    with pytest.raises(SwapConflictError, match="roster|active"):
        await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="GhostDriver",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=3,
                driver2Shift="Morning",
                driver2Vehicle="102",
            ),
            async_db_session,
            auth_context=_MGR_CTX,
            today=pinned_today,
        )

    # 6. Pre-existing Pending rows for all 5 cases rejected at APPROVAL with zero DB writes
    bad_pending = [
        SwapRequest(
            id="SWP-GAPD-CO",
            submittedAt="2026-10-25",
            weekOf="2026-10-25",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver1DayIdx=None,
            driver2DayIdx=2,
            driver2Shift="Morning",
            driver2Vehicle="102",
            openShiftRequestMode="pickup",
            request_kind="pickup",
            status="Pending",
        ),
        SwapRequest(
            id="SWP-GAPD-NO-VEH",
            submittedAt="2026-10-25",
            weekOf="2026-10-25",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver1DayIdx=None,
            driver2DayIdx=3,
            driver2Shift="Morning",
            driver2Vehicle="999",
            openShiftRequestMode="pickup",
            request_kind="pickup",
            status="Pending",
        ),
        SwapRequest(
            id="SWP-GAPD-GROUNDED",
            submittedAt="2026-10-25",
            weekOf="2026-10-25",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver1DayIdx=None,
            driver2DayIdx=4,
            driver2Shift="Morning",
            driver2Vehicle="103",
            openShiftRequestMode="pickup",
            request_kind="pickup",
            status="Pending",
        ),
        SwapRequest(
            id="SWP-GAPD-SEAT2",
            submittedAt="2026-10-25",
            weekOf="2026-10-25",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver1DayIdx=None,
            driver2DayIdx=3,
            driver2Shift=f"Morning{SEAT_2_SUFFIX}",
            driver2Vehicle="102",
            openShiftRequestMode="pickup",
            request_kind="pickup",
            status="Pending",
        ),
        SwapRequest(
            id="SWP-GAPD-INACTIVE",
            submittedAt="2026-10-25",
            weekOf="2026-10-25",
            driver1="Jordan",
            driver2=OPEN_SHIFTS_KEY,
            driver1DayIdx=None,
            driver2DayIdx=3,
            driver2Shift="Morning",
            driver2Vehicle="102",
            openShiftRequestMode="pickup",
            request_kind="pickup",
            status="Pending",
        ),
    ]
    async_db_session.add_all(bad_pending)
    await async_db_session.commit()

    for bad_row in bad_pending:
        with pytest.raises(SwapConflictError):
            await update_swap_status_db(
                bad_row.id,
                SwapStatusUpdatePayload(status="Approved"),
                async_db_session,
                auth_context=_MGR_CTX,
                today=pinned_today,
            )
    assert (
        await async_db_session.execute(select(AssignmentRecordORM))
    ).scalars().all() == []

    # 7. Direct `apply_swap_to_schedule_db` and `_apply_swap_or_revert_on_schedule_result` also reject CALLED OUT
    co_orm = await async_db_session.get(SwapRequest, "SWP-GAPD-CO")
    assert co_orm is not None
    with pytest.raises(SwapConflictError, match="CALLED OUT|vacated|not open"):
        await apply_swap_to_schedule_db(async_db_session, co_orm)

    stk_co_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.1,
        fleet=[VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2)],
        driver_profiles=[d for d in get_default_drivers() if d.name == "Alex"],
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(week1_start=week1_start),
        assignments=[],
        grid_lookup={(2, "102", "Morning"): "CALLED OUT: Taylor"},
        driver_lookup={},
        config=SolverConfig(),
    )
    with pytest.raises(SwapConflictError, match="CALLED OUT|vacated|not open"):
        swap_routes_mod._apply_swap_or_revert_on_schedule_result(
            stk_co_res, co_orm, revert=False
        )

    # 8. Positive control: Active day 3 on Van 103 (before grounded_from_day_idx=4) succeeds!
    ok_active = await submit_swap_request_db(
        SwapRequestCreatePayload(
            weekOf="2026-10-25",
            driver1="Alex",
            driver2=OPEN_SHIFTS_KEY,
            driver2DayIdx=3,
            driver2Shift="Morning",
            driver2Vehicle="103",
        ),
        async_db_session,
        auth_context=_ALEX_DRV_CTX,
        today=pinned_today,
    )
    ok_app = await update_swap_status_db(
        ok_active.id,
        SwapStatusUpdatePayload(status="Approved"),
        async_db_session,
        auth_context=_MGR_CTX,
        today=pinned_today,
    )
    assert ok_app.status == "Approved"
    assert ok_app.scheduleUpdated is True


@pytest.mark.asyncio
async def test_r8_finding2_concurrent_two_session_id5_revocation_and_legacy_empty_weekof_pto(
    async_db_engine: AsyncEngine,
) -> None:
    """
    Verifier Finding 2:
    1. On an `expire_on_commit=False` AsyncSession that already loaded `ActiveScheduleMetadataORM(id=5)`
       during submit, a concurrent `id=5` 2-person qualification revocation committed in Session B
       MUST be observed on approval in Session A (`populate_existing=True`).
    2. A legacy `Approved` `time_off` `SwapRequest` with `weekOf=""` committed in Session B MUST
       resolve to Primary and reject conflicting pickups in Session A (`populate_existing=True`).
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    week1_start = date(2026, 10, 25)
    pinned_today = date(2026, 10, 25)

    async with session_factory() as seed_sess:
        await _seed_basic_roster(
            seed_sess,
            driver_names=("Alex", "Taylor"),
            vehicle_ids=("101", "102"),
            week1_start=week1_start,
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "3|101|Morning": OPEN_SHIFT_LABEL,
                    f"3|101|Morning{SEAT_2_SUFFIX}": OPEN_SHIFT_LABEL,
                    "5|102|Morning": OPEN_SHIFT_LABEL,
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=EMAIL_SETTINGS_META_ID,
                status="SETTINGS",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "vehicle_crew_sizes": {"101": 2, "102": 1},
                            "driver_two_person_qualified": {
                                "Alex": True,
                                "Taylor": False,
                            },
                        }
                    )
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    async with session_factory() as sess_a:
        # Session A submits valid 2-crew pickup for Alex -> caches Meta(5) (Alex=True) in identity map
        submitted = await submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf="2026-10-25",
                driver1="Alex",
                driver2=OPEN_SHIFTS_KEY,
                driver2DayIdx=3,
                driver2Shift="Morning",
                driver2Vehicle="101",
            ),
            sess_a,
            auth_context=_ALEX_DRV_CTX,
            today=pinned_today,
        )
        await sess_a.commit()

        # Session B concurrently revokes Alex's 2-person qualification in Meta(5)
        # AND inserts a legacy weekOf="" Approved time_off request for Alex on day 5
        async with session_factory() as sess_b:
            meta5_b = await sess_b.get(
                ActiveScheduleMetadataORM, EMAIL_SETTINGS_META_ID
            )
            assert meta5_b is not None
            meta5_b.grid_lookup_serialized = {
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "vehicle_crew_sizes": {"101": 2, "102": 1},
                        "driver_two_person_qualified": {
                            "Alex": False,
                            "Taylor": False,
                        },
                    }
                )
            }
            sess_b.add(
                SwapRequest(
                    id="SWP-LEGACY-PTO",
                    submittedAt="2026-10-25",
                    weekOf="",
                    driver1="Alex",
                    driver2=TIME_OFF_PARTNER_KEY,
                    driver1DayIdx=5,
                    driver2DayIdx=5,
                    request_kind="time_off",
                    openShiftRequestMode="swap",
                    pto_day_indices=[5],
                    vacated_slots=[],
                    status="Approved",
                )
            )
            await sess_b.commit()

        # Reusing Session A (with stale identity map!): approval MUST see Alex=False in Meta(5)
        with pytest.raises(SwapConflictError, match="2-person|2-Person|qualified"):
            await update_swap_status_db(
                submitted.id,
                SwapStatusUpdatePayload(status="Approved"),
                sess_a,
                auth_context=_MGR_CTX,
                today=pinned_today,
            )

        # Reusing Session A: pickup on day 5 MUST see legacy weekOf="" Approved PTO committed by Session B
        with pytest.raises(SwapConflictError, match="PTO|blackout|unavailable"):
            await submit_swap_request_db(
                SwapRequestCreatePayload(
                    weekOf="2026-10-25",
                    driver1="Alex",
                    driver2=OPEN_SHIFTS_KEY,
                    driver2DayIdx=5,
                    driver2Shift="Morning",
                    driver2Vehicle="102",
                ),
                sess_a,
                auth_context=_ALEX_DRV_CTX,
                today=pinned_today,
            )


@pytest.mark.asyncio
async def test_medium2_corrupt_adjacent_archive_snapshot_fails_closed_with_swap_conflict_error(
    async_db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Medium #2: A corrupt adjacent snapshot in `ARCHIVE_SNAPSHOTS_META_ID` must
    log a warning and fail closed with `SwapConflictError` during pickup validation
    instead of leaking a raw deserialization exception.
    """
    session_factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )
    week1_start = date(2026, 10, 25)
    pinned_today = date(2026, 10, 25)

    async with session_factory() as seed_sess:
        await _seed_basic_roster(
            seed_sess,
            driver_names=("Alex", "Taylor"),
            vehicle_ids=("101",),
            week1_start=week1_start,
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=1,
                status="OPTIMAL",
                grid_lookup_serialized={
                    "2|101|Morning": OPEN_SHIFT_LABEL,
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        seed_sess.add(
            ActiveScheduleMetadataORM(
                id=ARCHIVE_SNAPSHOTS_META_ID,
                status="ARCHIVES",
                grid_lookup_serialized={
                    PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "2026-10-11": {
                                "cycle_dates": {
                                    "week1_start": "2026-10-11",
                                    "cycle_length_days": 14,
                                },
                                "system_params": {
                                    "max_shifts_per_driver_day": "corrupt_non_int"
                                },
                            }
                        }
                    )
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await seed_sess.commit()

    async with session_factory() as sess:
        with (
            caplog.at_level("WARNING", logger="src.swap_routes"),
            pytest.raises(SwapConflictError, match="2026-10-11|corrupt|archived"),
        ):
            await submit_swap_request_db(
                SwapRequestCreatePayload(
                    weekOf="2026-10-25",
                    driver1="Alex",
                    driver2=OPEN_SHIFTS_KEY,
                    driver2DayIdx=2,
                    driver2Shift="Morning",
                    driver2Vehicle="101",
                ),
                sess,
                auth_context=_ALEX_DRV_CTX,
                today=pinned_today,
            )

    assert any("2026-10-11" in rec.getMessage() for rec in caplog.records)
