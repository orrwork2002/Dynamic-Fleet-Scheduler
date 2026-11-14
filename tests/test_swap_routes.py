"""Test Harness 2B: Swap Routes, Relational PTO Persistence, Atomic Sequencing & Email Consolidation."""

from __future__ import annotations

import ast
from datetime import date
from pathlib import Path
import re
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
import streamlit as st

import src.email_service as email_service_mod
import src.models as models_mod
import src.swap_routes as swap_routes_mod
from src.database import (
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    DriverUnavailableDayORM,
    SwapRequest,
    VehicleSpecORM,
)
from src.default_data import get_default_drivers
from src.models import OPEN_SHIFTS_KEY, TIME_OFF_PARTNER_KEY
from src.swap_routes import (
    SwapRequestCreatePayload,
    SwapStatusUpdatePayload,
    _update_driver_unavailable_days_in_db,
    apply_swap_to_schedule_db,
    list_swap_requests_db,
    revert_swap_from_schedule_db,
    submit_swap_request_db,
    update_swap_status_db,
)
from tests.conftest import REPO_ROOT, AttrDict


def test_swap_routes_deduplicated_canonical_imports_and_rfc5322_emails() -> None:
    """Verifies `src/swap_routes.py` imports canonical constants/helpers from `src/models.py` and `DRIVER_EMAILS` is RFC-5322 valid."""
    assert swap_routes_mod.DRIVER_EMAILS is models_mod.DRIVER_EMAILS
    assert swap_routes_mod.DRIVER_NAME_ALIASES is models_mod.DRIVER_NAME_ALIASES
    assert swap_routes_mod.ALL_VEHICLES is models_mod.ALL_VEHICLES
    assert swap_routes_mod.normalize_driver_name is models_mod.normalize_driver_name
    assert swap_routes_mod.normalize_raw_shift is models_mod.normalize_raw_shift
    assert swap_routes_mod.is_open_shift_entity is models_mod.is_open_shift_entity
    assert swap_routes_mod.send_status_notification_email is email_service_mod.send_status_notification_email

    rfc5322_re = re.compile(
        r"^[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+)*@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$"
    )
    for drv_name, email_addr in models_mod.DRIVER_EMAILS.items():
        assert ".@" not in email_addr, f"Trailing dot found for {drv_name}: {email_addr}"
        assert rfc5322_re.match(email_addr), f"Invalid email for {drv_name}: {email_addr}"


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
        driver2Vehicle="731",
    )
    assert pickup_payload.openShiftRequestMode == "pickup"
    assert pickup_payload.driver2 == OPEN_SHIFTS_KEY
    assert pickup_payload.driver2DayIdx == 3

    giveaway_payload = SwapRequestCreatePayload(
        driver1="Alex",
        driver2="Taylor",
        driver1DayIdx=2,
        driver1Day="Tue 27th (W1)",
        driver1Shift="Morning Shift",
        driver1Vehicle="731",
        driver2DayIdx=None,
        openShiftRequestMode="giveaway",
    )
    assert giveaway_payload.openShiftRequestMode == "giveaway"
    assert giveaway_payload.driver1DayIdx == 2
    assert giveaway_payload.driver2DayIdx is None
    assert giveaway_payload.driver2Vehicle == "731"


@pytest.mark.asyncio
async def test_shift_giveaway_submit_apply_and_revert(
    async_db_session: AsyncSession,
) -> None:
    """Verifies 1-way shift giveaway submission, schedule reassignment from driver1 to driver2, and revert."""
    async_db_session.add(CycleDateConfigORM(id=1, week1_start=date(2026, 10, 25), cycle_length_days=14))
    async_db_session.add(VehicleSpecORM(vehicle_id="731", status="Active", shifts_per_day=2, display_order=0))
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=2,
            week_num=1,
            day_label="Tue 27th",
            calendar_date="2026-10-27",
            vehicle="731",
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
            grid_lookup_serialized={"2|731|Morning": "Alex"},
            driver_lookup_serialized={"Alex|2": ["Morning", "731"], "Taylor|2": ["OFF", "—"]},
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
            driver1Vehicle="731",
            driver2DayIdx=None,
            openShiftRequestMode="giveaway",
            notes="Giving shift to Taylor",
        )
        created_resp = await submit_swap_request_db(giveaway_create, async_db_session)
        assert created_resp.openShiftRequestMode == "giveaway"
        assert "[GIVEAWAY]" in created_resp.notes

    swap_orm = await async_db_session.get(SwapRequest, created_resp.id)
    assert swap_orm is not None

    ok_apply = await apply_swap_to_schedule_db(async_db_session, swap_orm)
    assert ok_apply is True
    await async_db_session.commit()

    meta_orm = await async_db_session.get(ActiveScheduleMetadataORM, 1)
    assert meta_orm.grid_lookup_serialized.get("2|731|Morning") == "Taylor"
    assert meta_orm.driver_lookup_serialized.get("Alex|2") == ["OFF", "—"]
    assert meta_orm.driver_lookup_serialized.get("Taylor|2") == ["Morning", "731"]

    ok_revert = await revert_swap_from_schedule_db(async_db_session, swap_orm)
    assert ok_revert is True
    await async_db_session.commit()

    await async_db_session.refresh(meta_orm)
    assert meta_orm.grid_lookup_serialized.get("2|731|Morning") == "Alex"
    assert meta_orm.driver_lookup_serialized.get("Alex|2") == ["Morning", "731"]
    assert meta_orm.driver_lookup_serialized.get("Taylor|2") == ["OFF", "—"]


@pytest.mark.asyncio
async def test_pto_approval_and_revert_updates_relational_unavailable_day_rows(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `_update_driver_unavailable_days_in_db`, `apply_swap_to_schedule_db`, and `revert_swap_from_schedule_db`."""
    base_driver = next(d for d in get_default_drivers() if d.name == "Alex")
    base_driver.unavailable_days = [0]
    async_db_session.add(CycleDateConfigORM(id=1, week1_start=date(2026, 10, 25), cycle_length_days=14))
    async_db_session.add(VehicleSpecORM(vehicle_id="731", status="Active", shifts_per_day=2, display_order=0))
    async_db_session.add(DriverProfileORM.from_domain(base_driver, roster_order=0, valid_vehicle_ids={"731"}))
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=2,
            week_num=1,
            day_label="Tue 27th",
            calendar_date="2026-10-27",
            vehicle="731",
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
            grid_lookup_serialized={"2|731|Morning": "Alex"},
            driver_lookup_serialized={"Alex|2": ["Morning", "731"]},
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
        driver1Vehicle="731",
        driver2DayIdx=2,
        driver2Day="Vacate 1 Van(s) to OPEN & Lock PTO",
        driver2Shift="PTO / Unavailability",
        driver2Vehicle="",
        openShiftRequestMode="swap",
        notes="Time Off Request [PTO_DAYS:2, 4] [VACATED:2:Morning:731]",
        status="Approved",
    )

    ok_apply = await apply_swap_to_schedule_db(async_db_session, pto_swap)
    assert ok_apply is True
    await async_db_session.commit()

    drv_orm = await async_db_session.get(DriverProfileORM, "Alex")
    assert drv_orm is not None
    assert all(isinstance(r, DriverUnavailableDayORM) for r in drv_orm.unavailable_day_rows)
    assert drv_orm.to_domain().unavailable_days == [0, 2, 4]

    meta_orm = await async_db_session.get(ActiveScheduleMetadataORM, 1)
    assert meta_orm.grid_lookup_serialized.get("2|731|Morning") == "OPEN (Unfilled)"

    ok_revert = await revert_swap_from_schedule_db(async_db_session, pto_swap)
    assert ok_revert is True
    await async_db_session.commit()

    await async_db_session.refresh(drv_orm)
    await _update_driver_unavailable_days_in_db(async_db_session, "Alex", [], revert=True)
    assert drv_orm.to_domain().unavailable_days == [0]
    assert meta_orm.grid_lookup_serialized.get("2|731|Morning") == "Alex"


@pytest.mark.asyncio
async def test_submit_and_list_swap_requests_atomic_sequencing_and_ordering(
    async_db_session: AsyncSession,
) -> None:
    """Verifies `submit_swap_request_db` uses `session.add`, avoids ID collisions, retries on `IntegrityError`, and sorts by `submitted_at.desc()`."""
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
        with patch.object(async_db_session, "merge", wraps=async_db_session.merge) as spy_merge, patch.object(
            async_db_session, "add", wraps=async_db_session.add
        ) as spy_add:
            res1 = await submit_swap_request_db(p1, async_db_session)
            assert res1.id == "SWP-101"
            assert spy_add.called
            assert not spy_merge.called

        # Colliding ID "SWP-101" must allocate "SWP-102" without overwriting SWP-101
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
        res2 = await submit_swap_request_db(p2, async_db_session)
        assert res2.id == "SWP-102"

        # Simulate a transient PK IntegrityError on first commit attempt -> retries with SWP-103
        orig_commit = async_db_session.commit
        commit_attempts = 0

        async def _flaky_commit() -> None:
            nonlocal commit_attempts
            commit_attempts += 1
            if commit_attempts == 1:
                raise IntegrityError("INSERT INTO swap_requests", {}, Exception("duplicate key"))
            await orig_commit()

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
        with patch.object(async_db_session, "commit", side_effect=_flaky_commit):
            res3 = await submit_swap_request_db(p3, async_db_session)
            assert res3.id == "SWP-104"
            assert commit_attempts == 2

        listed = await list_swap_requests_db(async_db_session)
        assert [r.id for r in listed] == ["SWP-102", "SWP-104", "SWP-101"]


@pytest.mark.asyncio
async def test_update_swap_status_db_dispatches_single_consolidated_email(
    async_db_session: AsyncSession,
    fake_session_state: AttrDict,
) -> None:
    """Verifies `update_swap_status_db` dispatches one consolidated email notification and `swap_portal_tab.py` has no duplicate dispatch."""
    async_db_session.add(CycleDateConfigORM(id=1, week1_start=date(2026, 10, 25), cycle_length_days=14))
    async_db_session.add(VehicleSpecORM(vehicle_id="745", status="Active", shifts_per_day=2, display_order=0))
    async_db_session.add(VehicleSpecORM(vehicle_id="731", status="Active", shifts_per_day=2, display_order=1))
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=2,
            week_num=1,
            day_label="Tue 27th",
            calendar_date="2026-10-27",
            vehicle="745",
            shift="Morning",
            driver="Taylor",
        )
    )
    async_db_session.add(
        AssignmentRecordORM(
            day_idx=4,
            week_num=1,
            day_label="Thu 29th",
            calendar_date="2026-10-29",
            vehicle="731",
            shift="Morning",
            driver="Jordan",
        )
    )
    async_db_session.add(
        ActiveScheduleMetadataORM(
            id=1,
            status="OPTIMAL",
            objective_value=100.0,
            solve_time_seconds=0.5,
            grid_lookup_serialized={"2|745|Morning": "Taylor", "4|731|Morning": "Jordan"},
            driver_lookup_serialized={},
        )
    )
    async_db_session.add(
        SwapRequest(
            id="SWP-500",
            submittedAt="2026-10-25",
            weekOf="2026-10-25",
            driver1="Taylor",
            driver2="Jordan",
            driver1DayIdx=2,
            driver1Day="Tue 27th (W1)",
            driver1Shift="Morning Shift",
            driver1Vehicle="745",
            driver2DayIdx=4,
            driver2Day="Thu 29th (W1)",
            driver2Shift="Morning Shift",
            driver2Vehicle="731",
            openShiftRequestMode="swap",
            notes="Van 745 (Taylor) ⇄ Van 731 (Jordan)",
            status="Pending",
        )
    )
    await async_db_session.commit()

    fake_session_state.update(
        custom_driver_emails={},
        persisted_smtp_config={
            "host": "smtp.gmail.com",
            "port": 587,
            "user": "dispatch@example.com",
            "from_email": "dispatch@example.com",
        },
        smtp_password="test-app-password",
        email_dispatch_log=[],
    )

    with (
        patch.object(st, "session_state", fake_session_state),
        patch.object(st, "secrets", {}),
        patch.object(swap_routes_mod, "init_db", AsyncMock()),
        patch.object(email_service_mod, "_deliver_smtp_message") as mock_deliver,
    ):
        res = await update_swap_status_db(
            "SWP-500",
            SwapStatusUpdatePayload(status="Approved"),
            session=async_db_session,
        )
        assert res.success is True
        assert res.scheduleUpdated is True
        assert res.emailSent is True
        assert sorted(res.recipients) == ["jordan@example.com", "taylor@example.com"]
        assert mock_deliver.call_count == 1

        # Re-approving an already Approved swap must not send a second email
        res_repeat = await update_swap_status_db(
            "SWP-500",
            SwapStatusUpdatePayload(status="Approved"),
            session=async_db_session,
        )
        assert res_repeat.emailSent is False
        assert mock_deliver.call_count == 1

    portal_src = (Path(REPO_ROOT) / "src" / "ui" / "swap_portal_tab.py").read_text(encoding="utf-8")
    tree = ast.parse(portal_src)
    send_hub_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_send_hub_email_notification"
    ]
    assert len(send_hub_calls) == 1
