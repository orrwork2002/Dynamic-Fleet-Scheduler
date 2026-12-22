"""Unit tests for pure domain models, called-out semantics, and serialization contracts."""

from __future__ import annotations

import threading
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import patch

import pytest
import streamlit as st

import src.default_data as default_data_mod
import src.models as models_mod
from src.attendance_service import (
    _compute_rolling_callout_metrics,
    _find_driver_shift_on_date,
    _get_driver_scheduled_dates_list,
)
from src.auth import AuthContext
from src.default_data import (
    ALL_VEHICLES as DEFAULT_ALL_VEHICLES,
)
from src.default_data import (
    generate_synthetic_drivers,
    get_default_drivers,
    get_default_fleet,
)
from src.models import (
    ALL_VEHICLES,
    DRIVER_EMAILS,
    OPEN_SHIFT_LABEL,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    _get_co_driver_on_slot,
    _get_driver_exact_seat_key_on_day,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_driver_fill_in,
    _is_driver_two_person_qualified,
    _set_driver_fill_in_attr,
    _set_driver_qualified_attr,
    _set_vehicle_crew_size_attr,
    get_default_driver_email_domain,
    is_synthetic_slot_status,
    is_worked_driver_lookup_entry,
    normalize_driver_name,
    normalize_raw_shift,
    parse_shift_label,
)
from src.serialization import (
    _build_archived_driver_profile,
    _collect_grid_driver_shift_votes,
    _deserialize_schedule_result,
    _ensure_schedule_driver_profiles,
    _rebuild_assignments_and_lookups_from_grid,
    _reconstruct_schedule_from_history_record,
    _serialize_schedule_result,
)
from tests.conftest import AttrDict


class _ExplodingSessionState:
    """Guard object that fails loudly if pure domain/serialization logic touches `st.session_state`."""

    def get(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "Pure domain/serialization code must not read st.session_state"
        )

    def __getitem__(self, _key: str) -> Any:
        raise AssertionError(
            "Pure domain/serialization code must not index st.session_state"
        )

    def __contains__(self, _key: str) -> bool:
        raise AssertionError(
            "Pure domain/serialization code must not inspect st.session_state"
        )


def _make_driver(
    name: str, shift_type: str = "Morning", *, qualified: bool = False
) -> DriverProfile:
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        two_person_qualified=qualified,
    )


def test_two_crew_dataclass_isolation_off_streamlit_thread() -> None:
    """Verifies `VehicleSpec`, `DriverProfile`, and serialization round-trip cleanly on a background thread without `st.session_state`."""
    errors: list[BaseException] = []
    outcomes: dict[str, Any] = {}

    def _worker() -> None:
        try:
            with patch.object(st, "session_state", _ExplodingSessionState()):
                v_pair = VehicleSpec(
                    vehicle_id="102", status="Active", shifts_per_day=2, crew_size=3
                )
                v_solo = VehicleSpec(
                    vehicle_id="103", status="Active", shifts_per_day=2, crew_size=0
                )
                d_alex = _make_driver("Alex", qualified=True)
                d_taylor = _make_driver("Taylor", qualified=False)

                assert v_pair.crew_size == 2
                assert v_solo.crew_size == 1
                assert v_pair.two_week_shift_demand == 56
                assert v_solo.two_week_shift_demand == 28
                assert d_alex.two_person_qualified is True
                assert d_taylor.two_person_qualified is False

                assert _get_vehicle_crew_size(v_pair) == 2
                assert _get_vehicle_crew_size(v_solo) == 1
                assert _is_driver_two_person_qualified(d_alex) is True
                assert _is_driver_two_person_qualified(d_taylor) is False

                cd = CycleDateConfig(
                    week1_start=date(2026, 10, 25), cycle_length_days=2
                )
                raw_grid = {
                    (0, "102", "Morning"): "Alex",
                    (0, "102", f"Morning{SEAT_2_SUFFIX}"): "Taylor",
                }
                assigns, clean_grid, drv_lookup = (
                    _rebuild_assignments_and_lookups_from_grid(
                        raw_grid, [v_pair, v_solo], [d_alex, d_taylor], cd
                    )
                )
                res = ScheduleResult(
                    status="OPTIMAL",
                    objective_value=10.0,
                    solve_time_seconds=0.1,
                    fleet=[v_pair, v_solo],
                    system_params=SystemConstraintParams(),
                    cycle_dates=cd,
                    driver_profiles=[d_alex, d_taylor],
                    assignments=assigns,
                    grid_lookup=clean_grid,
                    driver_lookup=drv_lookup,
                    config=SolverConfig(),
                )
                payload = _serialize_schedule_result(res)
                saved_dt = datetime.fromisoformat(payload["saved_at"])
                assert saved_dt.tzinfo == UTC

                restored = _deserialize_schedule_result(payload)
                outcomes["restored"] = restored
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=10.0)
    assert not thread.is_alive()
    assert not errors, f"Background thread failed: {errors[0]!r}"

    restored: ScheduleResult = outcomes["restored"]
    v731 = next(v for v in restored.fleet if v.vehicle_id == "102")
    v745 = next(v for v in restored.fleet if v.vehicle_id == "103")
    d_alex_r = next(d for d in restored.driver_profiles if d.name == "Alex")
    d_taylor_r = next(d for d in restored.driver_profiles if d.name == "Taylor")

    assert v731.crew_size == 2
    assert v745.crew_size == 1
    assert d_alex_r.two_person_qualified is True
    assert d_taylor_r.two_person_qualified is False
    assert restored.grid_lookup[(0, "102", "Morning")] == "Alex"
    assert restored.grid_lookup[(0, "102", f"Morning{SEAT_2_SUFFIX}")] == "Taylor"


def test_get_vehicle_crew_size_and_driver_qualified_backwards_compatibility(
    fake_session_state: AttrDict,
) -> None:
    """Verifies `_get_vehicle_crew_size` and `_is_driver_two_person_qualified` honor dataclass fields, overrides, `result`, and legacy session fallback."""
    v731 = VehicleSpec(vehicle_id="102", status="Active", crew_size=1)
    d_alex = _make_driver("Alex", qualified=False)
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=[VehicleSpec(vehicle_id="102", status="Active", crew_size=2)],
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(cycle_length_days=2),
        driver_profiles=[_make_driver("Alex", qualified=True)],
        assignments=[],
        grid_lookup={},
        driver_lookup={},
        config=SolverConfig(),
    )

    fake_session_state["vehicle_crew_sizes"] = {"102": 2, "107": 2}
    fake_session_state["driver_two_person_qualified"] = {"Alex": True, "Taylor": True}

    with patch.object(st, "session_state", fake_session_state):
        # Pure dataclass instance stays isolated from conflicting st.session_state
        assert _get_vehicle_crew_size(v731) == 1
        assert _is_driver_two_person_qualified(d_alex) is False

        # Explicit overrides take top precedence
        assert _get_vehicle_crew_size(v731, crew_sizes_override={"102": 2}) == 2
        assert (
            _is_driver_two_person_qualified(
                d_alex, qualified_map_override={"alex": True}
            )
            is True
        )

        # String IDs with result resolve from result.fleet / result.driver_profiles
        assert _get_vehicle_crew_size("102", result=res) == 2
        assert _is_driver_two_person_qualified("alex", result=res) is True

        # String IDs without result still fall back to legacy session state for backwards compatibility
        assert _get_vehicle_crew_size("107") == 2
        assert _is_driver_two_person_qualified("taylor") is True

        # Seat 2 presence in result.grid_lookup infers crew_size=2 for string vehicle IDs
        res_seat2 = ScheduleResult(
            status="OPTIMAL",
            objective_value=0.0,
            solve_time_seconds=0.0,
            fleet=[VehicleSpec(vehicle_id="105", status="Active", crew_size=1)],
            system_params=SystemConstraintParams(),
            cycle_dates=CycleDateConfig(cycle_length_days=2),
            driver_profiles=[],
            assignments=[],
            grid_lookup={(0, "105", f"Afternoon{SEAT_2_SUFFIX}"): "Dana"},
            driver_lookup={},
            config=SolverConfig(),
        )
        assert _get_vehicle_crew_size("105", result=res_seat2) == 2

    # Legacy mutator helpers write directly to the dataclass fields
    _set_vehicle_crew_size_attr(v731, 2)
    _set_driver_qualified_attr(d_alex, True)
    assert v731.crew_size == 2
    assert d_alex.two_person_qualified is True


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        (("Morning", "102"), True),
        (("Afternoon", "103"), True),
        (("Afternoon (Seat 2)", "102"), True),
        (["Morning", "101"], True),
        (("OFF", "—"), False),
        (("CALLED OUT (Morning)", "102"), False),
        (("CALLED OUT (Afternoon)", "102"), False),
        (("CALLED OUT: Alex", "102"), False),
        (("🚨 CALLED OUT: Alex", "102"), False),
        (("🚨 CALLED OUT (Morning)", "102"), False),
        (("CALLED OUT", "102"), False),
        (("Morning", "GROUNDED"), False),
        (("Morning", "—"), False),
        (("Morning", ""), False),
        (("GROUNDED", "102"), False),
        (("OPEN (Unfilled)", "102"), False),
        (("TIME OFF (PTO)", "—"), False),
        (None, False),
        ((), False),
    ],
)
def test_is_worked_driver_lookup_entry_variants(entry: Any, expected: bool) -> None:
    """Verifies `is_worked_driver_lookup_entry()` handles worked shifts, OFF/synthetic tokens, and both called-out forms."""
    assert is_worked_driver_lookup_entry(entry) is expected
    if isinstance(entry, tuple) and len(entry) == 2:
        assert is_worked_driver_lookup_entry(entry[0], entry[1]) is expected


def test_called_out_entries_excluded_from_co_driver_and_exact_seat_helpers() -> None:
    """Verifies `driver_lookup` called-out entries are not treated as active worked assignments."""
    fleet = [VehicleSpec(vehicle_id="102", status="Active", crew_size=2)]
    drivers = [
        _make_driver("Alex", qualified=True),
        _make_driver("Taylor", qualified=True),
    ]
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(cycle_length_days=2),
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={
            (0, "102", "Morning"): "CALLED OUT: Alex",
            (0, "102", f"Morning{SEAT_2_SUFFIX}"): "Taylor",
        },
        driver_lookup={
            ("Alex", 0): ("CALLED OUT (Morning)", "102"),
            ("Taylor", 0): ("Morning", "102"),
        },
        config=SolverConfig(),
    )
    assert _get_co_driver_on_slot(res, "Alex", 0) is None
    assert _get_driver_exact_seat_key_on_day(res, "Alex", 0) is None
    assert _get_driver_exact_seat_key_on_day(res, "Taylor", 0) == (
        "Morning (Seat 2)",
        "102",
        2,
    )


def test_co_driver_callout_masking_default_vs_manager_and_verified_self() -> None:
    """`_get_co_driver_on_slot()` masks called-out partner names by default (`D-003`) unless Manager or verified self."""
    fleet = [VehicleSpec(vehicle_id="102", status="Active", crew_size=2)]
    drivers = [
        _make_driver("Alex", qualified=True),
        _make_driver("Taylor", qualified=True),
    ]
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=CycleDateConfig(cycle_length_days=2),
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={
            (0, "102", "Morning"): "CALLED OUT: Alex",
            (0, "102", f"Morning{SEAT_2_SUFFIX}"): "Taylor",
            (1, "102", "Morning"): "Alex",
            (1, "102", f"Morning{SEAT_2_SUFFIX}"): "Taylor",
        },
        driver_lookup={
            ("Alex", 0): ("CALLED OUT (Morning)", "102"),
            ("Taylor", 0): ("Morning", "102"),
            ("Alex", 1): ("Morning", "102"),
            ("Taylor", 1): ("Morning", "102"),
        },
        config=SolverConfig(),
    )

    # Default (Driver / unprivileged caller): partner call-out name is redacted
    masked = _get_co_driver_on_slot(res, "Taylor", 0)
    assert masked == "🚨 CALLED OUT"
    assert "Alex" not in (masked or "")
    assert _is_called_out_cell(masked) is True
    assert is_synthetic_slot_status(masked) is True
    assert is_worked_driver_lookup_entry(masked, "102") is False

    # PIN-verified viewer who is NOT the called-out partner still sees masked status
    assert (
        _get_co_driver_on_slot(res, "Taylor", 0, verified_driver_name="Taylor")
        == "🚨 CALLED OUT"
    )

    # PIN-verified self (viewer matches called-out partner) sees unmasked attribution
    assert (
        _get_co_driver_on_slot(res, "Taylor", 0, verified_driver_name="alex")
        == "CALLED OUT: Alex"
    )

    # Authenticated Manager (`mask_callout_names=False`) sees full attribution
    assert (
        _get_co_driver_on_slot(res, "Taylor", 0, mask_callout_names=False)
        == "CALLED OUT: Alex"
    )

    # Normal active co-driver is never masked
    assert _get_co_driver_on_slot(res, "Taylor", 1) == "Alex"


def test_attendance_service_skips_synthetic_slot_tokens_while_keeping_callouts(
    fake_session_state: AttrDict,
) -> None:
    """Attendance lookup and 60-day metrics ignore synthetic tokens (`TIME OFF (PTO)`, `OFF`) while keeping `CALLED OUT:`."""
    mgr_ctx = AuthContext.manager("fleet.manager@example.com")
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=2)
    fleet = [VehicleSpec(vehicle_id="102", status="Active", crew_size=1)]
    drivers = [_make_driver("Alex"), _make_driver("Taylor", shift_type="Afternoon")]
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={
            (0, "102", "Morning"): "TIME OFF (PTO)",
            (0, "102", "Afternoon"): "CALLED OUT: Taylor",
            (1, "102", "Morning"): "Alex",
            (1, "102", "Afternoon"): "PTO",
        },
        driver_lookup={
            ("Taylor", 0): ("CALLED OUT (Afternoon)", "102"),
            ("Alex", 1): ("Morning", "102"),
        },
        config=SolverConfig(),
    )
    all_blocks = [("Primary", res, True)]

    assert (
        _find_driver_shift_on_date(
            "TIME OFF (PTO)", "2026-10-25", all_blocks, auth_context=mgr_ctx
        )
        is None
    )
    assert (
        _find_driver_shift_on_date(
            "PTO", "2026-10-26", all_blocks, auth_context=mgr_ctx
        )
        is None
    )
    co_hit = _find_driver_shift_on_date(
        "Taylor", "2026-10-25", all_blocks, auth_context=mgr_ctx
    )
    assert co_hit is not None and co_hit["vehicle"] == "102"

    assert (
        _get_driver_scheduled_dates_list(
            "TIME OFF (PTO)", all_blocks, auth_context=mgr_ctx
        )
        == []
    )
    taylor_dates = _get_driver_scheduled_dates_list(
        "Taylor", all_blocks, auth_context=mgr_ctx
    )
    assert len(taylor_dates) == 1 and taylor_dates[0]["calendar_date"] == "2026-10-25"

    def _close_coro_empty(coro: Any) -> list[Any]:
        coro.close()
        return []

    fake_session_state["schedule_result"] = res
    with (
        patch.object(st, "session_state", fake_session_state),
        patch("src.attendance_service._pacific_today", return_value=date(2026, 10, 26)),
        patch(
            "src.attendance_service._collect_all_schedule_blocks_for_analytics",
            return_value=all_blocks,
        ),
        patch("src.attendance_service.run_async", side_effect=_close_coro_empty),
    ):
        metrics = _compute_rolling_callout_metrics(window_days=60, auth_context=mgr_ctx)

    row_drivers = {row["Driver"] for row in metrics["driver_rows"]}
    assert "TIME OFF (PTO)" not in row_drivers
    assert "PTO" not in row_drivers
    assert metrics["fleet_scheduled"] == 2
    assert metrics["fleet_callouts"] == 1
    assert metrics["fleet_worked"] == 1


def test_rebuild_and_deserialize_case_insensitive_roster_and_called_out_preservation() -> (
    None
):
    """Verifies case-insensitive roster matching, alias normalization, explicit maps, and called-out preservation."""
    fleet = [VehicleSpec(vehicle_id="102", status="Active", crew_size=1)]
    drivers = [_make_driver("Alex"), _make_driver("Avery", shift_type="Afternoon")]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=2)

    grid = {
        (0, "102", "Morning"): "alex",
        (0, "102", f"Morning{SEAT_2_SUFFIX}"): "AVRY",
        (1, "102", "Morning"): "CALLED OUT: ALEX",
        (1, "102", "Afternoon"): OPEN_SHIFT_LABEL,
    }
    assigns, clean_grid, drv_lookup = _rebuild_assignments_and_lookups_from_grid(
        grid,
        fleet,
        drivers,
        cd,
        vehicle_crew_sizes={"102": 2},
        existing_driver_lookup={("avry", 1): ("CALLED OUT (Afternoon)", "102")},
    )

    assert clean_grid[(0, "102", "Morning")] == "Alex"
    assert clean_grid[(0, "102", f"Morning{SEAT_2_SUFFIX}")] == "Avery"
    assert clean_grid[(1, "102", "Morning")] == "CALLED OUT: Alex"
    assert len(assigns) == 2
    assert {a.driver for a in assigns} == {"Alex", "Avery"}
    assert drv_lookup[("Alex", 0)] == ("Morning", "102")
    assert drv_lookup[("Avery", 0)] == ("Morning", "102")
    assert drv_lookup[("Alex", 1)] == ("CALLED OUT (Morning)", "102")
    assert drv_lookup[("Avery", 1)] == ("CALLED OUT (Afternoon)", "102")
    assert not is_worked_driver_lookup_entry(drv_lookup[("Alex", 1)])
    assert not is_worked_driver_lookup_entry(drv_lookup[("Avery", 1)])

    # Explicit crew/qualification overrides in _serialize_schedule_result and _deserialize_schedule_result
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=assigns,
        grid_lookup=clean_grid,
        driver_lookup=drv_lookup,
        config=SolverConfig(),
    )
    payload = _serialize_schedule_result(
        res,
        vehicle_crew_sizes={"102": 2},
        driver_two_person_qualified={"alex": True},
    )
    assert payload["vehicle_crew_sizes"]["102"] == 2
    assert payload["driver_two_person_qualified"]["Alex"] is True

    # Deserializing a legacy payload without crew/qual fields accepts explicit maps without reading st.session_state
    legacy_payload = {
        "cycle_dates": {"week1_start": "2026-10-25", "cycle_length_days": 2},
        "grid_lookup_serialized": payload["grid_lookup_serialized"],
        "driver_lookup_serialized": payload["driver_lookup_serialized"],
    }
    with patch.object(st, "session_state", _ExplodingSessionState()):
        restored = _deserialize_schedule_result(
            legacy_payload,
            fallback_fleet=[
                VehicleSpec(vehicle_id="102", status="Active", crew_size=1)
            ],
            fallback_drivers=[
                _make_driver("Alex"),
                _make_driver("Avery", shift_type="Afternoon"),
            ],
            vehicle_crew_sizes={"102": 2},
            driver_two_person_qualified={"ALEX": True},
        )
    assert restored.fleet[0].crew_size == 2
    assert restored.driver_profiles[0].two_person_qualified is True
    assert restored.driver_lookup[("Alex", 1)] == ("CALLED OUT (Morning)", "102")
    assert restored.driver_lookup[("Avery", 1)] == ("CALLED OUT (Afternoon)", "102")


def test_parse_shift_label_and_normalize_raw_shift_strict() -> None:
    """Verifies `parse_shift_label()` and `normalize_raw_shift(..., strict=True)` vs legacy default."""
    assert parse_shift_label("Morning Shift") == "Morning"
    assert parse_shift_label("Afternoon (Seat 2)") == "Afternoon"
    assert parse_shift_label("OFF") is None
    assert parse_shift_label("") is None
    assert parse_shift_label(None) is None
    assert parse_shift_label("Morning/Afternoon") is None

    # Legacy default stays backwards-compatible
    assert normalize_raw_shift("Morning Shift") == "Morning"
    assert normalize_raw_shift("Afternoon Shift") == "Afternoon"
    assert normalize_raw_shift("OFF") == "Afternoon"
    assert normalize_raw_shift(None) == "Afternoon"

    # Strict mode rejects unrecognized labels loudly
    assert normalize_raw_shift("Morning (Seat 2)", strict=True) == "Morning"
    assert normalize_raw_shift("Afternoon Shift", strict=True) == "Afternoon"
    with pytest.raises(ValueError, match="Unrecognized shift label"):
        normalize_raw_shift("OFF", strict=True)
    with pytest.raises(ValueError, match="Unrecognized shift label"):
        normalize_raw_shift(None, strict=True)


def test_canonical_constants_default_data_and_solver_worker_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies `DRIVER_EMAILS` alias cleanup, `ALL_VEHICLES` parity, `v.is_active`, and `SOLVER_NUM_WORKERS` bounds."""
    assert "Avry" not in DRIVER_EMAILS
    assert "Avery" in DRIVER_EMAILS
    assert normalize_driver_name("Avry") == "Avery"

    assert (
        DEFAULT_ALL_VEHICLES
        == ALL_VEHICLES
        == ["101", "102", "107", "103", "104", "105", "106"]
    )
    assert default_data_mod.ALL_VEHICLES is models_mod.ALL_VEHICLES

    # generate_synthetic_drivers uses v.is_active (case-insensitive status matching)
    lower_fleet = [
        VehicleSpec(vehicle_id="799", status=" active ", shifts_per_day=2),
        VehicleSpec(vehicle_id="798", status="Grounded", shifts_per_day=2),
    ]
    syn_drivers = generate_synthetic_drivers(num_drivers=4, fleet=lower_fleet, seed=7)
    assert all(d.preferred_vehicles == ["799"] for d in syn_drivers)

    # SOLVER_NUM_WORKERS bounds SolverConfig.num_search_workers
    monkeypatch.setenv("SOLVER_NUM_WORKERS", "2")
    assert SolverConfig().num_search_workers == 2
    assert SolverConfig(num_search_workers=16).num_search_workers == 2
    assert SolverConfig(num_search_workers=1).num_search_workers == 1
    assert SolverConfig(num_search_workers=0).num_search_workers == 1

    monkeypatch.setenv("SOLVER_NUM_WORKERS", "not-a-number")
    cfg_fallback = SolverConfig()
    assert 1 <= cfg_fallback.num_search_workers <= models_mod.DEFAULT_SOLVER_WORKERS_CAP


def test_reconstruct_history_record_case_insensitive_targets() -> None:
    """Verifies `_reconstruct_schedule_from_history_record` matches driver targets case-insensitively without session reads."""
    rec = HistoricalCycleRecord(
        record_id="cycle-2026-10-11",
        cycle_label="Cycle: Oct 11 – Oct 24, 2026",
        saved_at="2026-10-24T18:00:00+00:00",
        driver_shift_counts={"alex": 6},
        driver_targets={"ALEX": 9},
        grid_lookup_serialized={"0|102|Morning": "alex"},
    )
    with patch.object(st, "session_state", _ExplodingSessionState()):
        res = _reconstruct_schedule_from_history_record(
            rec,
            ext_snapshots={},
            base_fleet=get_default_fleet(),
            base_drivers=get_default_drivers(),
            base_sys_params=SystemConstraintParams(),
            base_config=SolverConfig(),
        )
    alex = next(d for d in res.driver_profiles if d.name == "Alex")
    assert alex.target_2wk == 9
    assert alex.previous_cycle_shifts == 6
    assert res.grid_lookup[(0, "102", "Morning")] == "Alex"


def test_driver_name_aliases_and_default_email_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies synthetic `DRIVER_NAME_ALIASES` and env-configurable `DEFAULT_DRIVER_EMAIL_DOMAIN`."""
    expected_aliases = {
        "Avry": "Avery",
        "avry": "Avery",
        "Avery": "Avery",
        "Jamey": "Jamie",
        "jamie": "Jamie",
        "Logon": "Logan",
        "logan": "Logan",
        "Chris.": "Chris",
        "chris": "Chris",
        "Sam.": "Sam",
        "sam": "Sam",
        "Danna": "Dana",
        "Morgen": "Morgan",
    }
    for raw_name, canonical in expected_aliases.items():
        assert normalize_driver_name(raw_name) == canonical

    monkeypatch.delenv("DEFAULT_DRIVER_EMAIL_DOMAIN", raising=False)
    assert get_default_driver_email_domain() == "example.com"

    monkeypatch.setenv("DEFAULT_DRIVER_EMAIL_DOMAIN", "  @FleetHub.COM  ")
    assert get_default_driver_email_domain() == "fleethub.com"

    monkeypatch.setenv("DEFAULT_DRIVER_EMAIL_DOMAIN", "  @  ")
    assert get_default_driver_email_domain() == "example.com"


def test_archived_driver_reconstruction_and_grid_rebuild_preserves_removed_drivers_and_seat2() -> (
    None
):
    """
    Verifies former/removed drivers are reconstructed as `Inactive` profiles across
    grid-backed, snapshot-backed, and seeded history records, and preserved on Seat 1 /
    downgraded Seat 2 slots during `_rebuild_assignments_and_lookups_from_grid` without
    reading `st.session_state`.
    """
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    active_drivers = [_make_driver("Alex", shift_type="Morning")]
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=4)

    raw_grid = {
        (0, "102", "Morning"): "Alex",
        (0, "102", f"Morning{SEAT_2_SUFFIX}"): "Departed Seat2",
        (0, "102", "Afternoon"): "Alex M",
        (1, "102", "Afternoon"): "Alex M",
        (2, "102", "Afternoon"): "CALLED OUT: Alex M",
    }

    with patch.object(st, "session_state", _ExplodingSessionState()):
        votes = _collect_grid_driver_shift_votes(raw_grid)
        assert votes["Alex M"] == {"Morning": 0, "Afternoon": 3}
        assert votes["Departed Seat2"] == {"Morning": 1, "Afternoon": 0}

        archived_alex_m = _build_archived_driver_profile(
            "Alex M",
            shift_votes=votes["Alex M"],
            target_2wk_override=6,
        )
        assert archived_alex_m.status == "Inactive"
        assert archived_alex_m.shift_type == "Afternoon"
        assert archived_alex_m.target_2wk == 6
        assert archived_alex_m.two_person_qualified is False

        supplemented = _ensure_schedule_driver_profiles(
            active_drivers,
            raw_grid,
            driver_shift_counts={"Alex M": 2},
            driver_targets={"Alex M": 6},
        )
        assert {d.name for d in supplemented} == {"Alex", "Alex M", "Departed Seat2"}

        # Rebuild against active_drivers ONLY (without removed drivers in driver_profiles)
        assigns, clean_grid, drv_lookup = _rebuild_assignments_and_lookups_from_grid(
            raw_grid, fleet, active_drivers, cd
        )
        assert clean_grid[(0, "102", f"Morning{SEAT_2_SUFFIX}")] == "Departed Seat2"
        assert clean_grid[(0, "102", "Afternoon")] == "Alex M"
        assert clean_grid[(2, "102", "Afternoon")] == "CALLED OUT: Alex M"
        assert drv_lookup[("Departed Seat2", 0)] == ("Morning", "102")
        assert drv_lookup[("Alex M", 0)] == ("Afternoon", "102")
        assert drv_lookup[("Alex M", 2)] == ("CALLED OUT (Afternoon)", "102")
        assert any(
            a.driver == "Departed Seat2" and a.shift == f"Morning{SEAT_2_SUFFIX}"
            for a in assigns
        )

        # Deserialize with supplement_drivers + include_grid_former_drivers
        res = ScheduleResult(
            status="OPTIMAL",
            objective_value=0.0,
            solve_time_seconds=0.0,
            fleet=fleet,
            system_params=SystemConstraintParams(),
            cycle_dates=cd,
            driver_profiles=active_drivers,
            assignments=assigns,
            grid_lookup=clean_grid,
            driver_lookup=drv_lookup,
            config=SolverConfig(),
        )
        payload = _serialize_schedule_result(res)
        new_active = _make_driver("Jordan", shift_type="Afternoon", qualified=True)
        restored = _deserialize_schedule_result(
            payload,
            supplement_drivers=[new_active],
            include_grid_former_drivers=True,
        )
        restored_by_name = {d.name: d for d in restored.driver_profiles}
        assert "Jordan" in restored_by_name
        assert restored_by_name["Jordan"].two_person_qualified is True
        assert "Alex M" in restored_by_name
        assert restored_by_name["Alex M"].status == "Inactive"

        # History reconstruction without snapshot recovers custom removed driver
        rec = HistoricalCycleRecord(
            record_id="cycle-custom-former",
            cycle_label="Cycle: Sep 13, 2026 – Sep 26, 2026",
            saved_at="2026-09-26T18:00:00+00:00",
            driver_shift_counts={"Alex M": 2, "Alex": 1},
            driver_targets={"Alex M": 6, "Alex": 8},
            grid_lookup_serialized={
                "0|102|Morning": "Alex",
                "0|102|Afternoon": "Alex M",
                "1|102|Afternoon": "Alex M",
                "2|102|Afternoon": "CALLED OUT: Alex M",
            },
        )
        hist_res = _reconstruct_schedule_from_history_record(
            rec,
            ext_snapshots={},
            base_fleet=fleet,
            base_drivers=active_drivers,
            base_sys_params=SystemConstraintParams(),
            base_config=SolverConfig(),
        )
        hist_alex_m = next(
            (d for d in hist_res.driver_profiles if d.name == "Alex M"), None
        )
        assert hist_alex_m is not None
        assert hist_alex_m.status == "Inactive"
        assert hist_alex_m.shift_type == "Afternoon"
        assert hist_alex_m.target_2wk == 6
        assert hist_res.grid_lookup[(0, "102", "Afternoon")] == "Alex M"
        assert hist_res.grid_lookup[(2, "102", "Afternoon")] == "CALLED OUT: Alex M"


def test_fill_in_pure_dataclass_and_serialization_off_streamlit_thread() -> None:
    """Verifies `DriverProfile.is_fill_in`, pure helpers, and serialization round-trip off the Streamlit thread without touching `st.session_state`."""
    from concurrent.futures import ThreadPoolExecutor

    def _worker() -> None:
        with patch.object(st, "session_state", _ExplodingSessionState()):
            d_primary = _make_driver("Alex", shift_type="Morning", qualified=True)
            d_fill = DriverProfile(
                name="Taylor",
                shift_type="Afternoon",
                status="Active",
                avail_days_per_wk=7,
                min_wkly=0,
                max_wkly=5,
                target_2wk=0,
                target_w1=0,
                target_w2=0,
                is_fill_in=True,
            )
            assert d_primary.is_fill_in is False
            assert d_fill.is_fill_in is True
            assert _is_driver_fill_in(d_primary) is False
            assert _is_driver_fill_in(d_fill) is True
            assert _is_driver_fill_in("Taylor") is False
            assert (
                _is_driver_fill_in("taylor", fill_in_map_override={"Taylor": True})
                is True
            )
            assert (
                _is_driver_fill_in(d_primary, fill_in_map_override={"Alex": True})
                is True
            )

            _set_driver_fill_in_attr(d_primary, True)
            assert d_primary.is_fill_in is True
            _set_driver_fill_in_attr(d_primary, False)
            assert d_primary.is_fill_in is False

            fleet = [
                VehicleSpec(
                    vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1
                )
            ]
            cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=2)
            res = ScheduleResult(
                status="OPTIMAL",
                objective_value=0.0,
                solve_time_seconds=0.1,
                fleet=fleet,
                system_params=SystemConstraintParams(),
                cycle_dates=cd,
                driver_profiles=[d_primary, d_fill],
                assignments=[],
                grid_lookup={(0, "102", "Morning"): "Alex"},
                driver_lookup={("Alex", 0): ("Morning", "102")},
                config=SolverConfig(),
            )
            assert _is_driver_fill_in("Taylor", result=res) is True
            assert _is_driver_fill_in("Alex", result=res) is False

            payload = _serialize_schedule_result(res)
            assert payload["driver_fill_in"] == {"Alex": False, "Taylor": True}
            assert {d["name"]: d["is_fill_in"] for d in payload["driver_profiles"]} == {
                "Alex": False,
                "Taylor": True,
            }

            restored = _deserialize_schedule_result(payload)
            restored_by_name = {d.name: d for d in restored.driver_profiles}
            assert restored_by_name["Alex"].is_fill_in is False
            assert restored_by_name["Taylor"].is_fill_in is True

            # Legacy payload without `driver_fill_in` or `is_fill_in` defaults safely to False
            # and respects explicit `driver_fill_in` override + `supplement_drivers`.
            legacy_payload = dict(payload)
            legacy_payload.pop("driver_fill_in", None)
            legacy_payload["driver_profiles"] = [
                {k: v for k, v in d.items() if k != "is_fill_in"}
                for d in payload["driver_profiles"]
            ]
            sup_fill = _make_driver("Jordan", shift_type="Morning")
            _set_driver_fill_in_attr(sup_fill, True)
            legacy_restored = _deserialize_schedule_result(
                legacy_payload,
                driver_fill_in={"Taylor": True},
                supplement_drivers=[sup_fill],
            )
            legacy_map = {d.name: d.is_fill_in for d in legacy_restored.driver_profiles}
            assert legacy_map == {"Alex": False, "Taylor": True, "Jordan": True}

            archived = _build_archived_driver_profile("Departed Fill")
            assert archived.is_fill_in is False

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(_worker).result(timeout=10)


def test_serialization_round_trips_hard_min_wkly_and_solver_rank_config() -> None:
    """Task 9: `_serialize_schedule_result` & `_deserialize_schedule_result` preserve `hard_min_wkly` and all 5 `SolverConfig` rank fields with legacy defaults."""
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=1)
    ]
    d_low_floor = DriverProfile(
        name="Alex",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=1,
    )
    d_high_floor = DriverProfile(
        name="Morgan",
        shift_type="Morning",
        status="Active",
        avail_days_per_wk=7,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=3,
    )
    d_fill_in = DriverProfile(
        name="Taylor",
        shift_type="Afternoon",
        status="Active",
        avail_days_per_wk=5,
        min_wkly=0,
        max_wkly=4,
        target_2wk=0,
        target_w1=0,
        target_w2=0,
        is_fill_in=True,
        hard_min_wkly=0,
    )
    cfg = SolverConfig(
        use_rank_priority_mode=False,
        weight_tier2_soft_max_excess=210000,
        weight_hard_floor_shortfall=95000,
        weight_soft_min_shortfall=42000,
        weight_rank_priority_bonus=5500,
    )
    cd = CycleDateConfig(week1_start=date(2026, 10, 25), cycle_length_days=14)
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=12.5,
        solve_time_seconds=0.2,
        fleet=fleet,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        driver_profiles=[d_low_floor, d_high_floor, d_fill_in],
        assignments=[],
        grid_lookup={(0, "102", "Morning"): "Alex"},
        driver_lookup={("Alex", 0): ("Morning", "102")},
        config=cfg,
    )

    payload = _serialize_schedule_result(res, block_label="Rank Config Round Trip")
    assert payload["config"]["use_rank_priority_mode"] is False
    assert payload["config"]["weight_tier2_soft_max_excess"] == 210000
    assert payload["config"]["weight_hard_floor_shortfall"] == 95000
    assert payload["config"]["weight_soft_min_shortfall"] == 42000
    assert payload["config"]["weight_rank_priority_bonus"] == 5500
    assert {d["name"]: d["hard_min_wkly"] for d in payload["driver_profiles"]} == {
        "Alex": 1,
        "Morgan": 3,
        "Taylor": 0,
    }

    restored = _deserialize_schedule_result(payload)
    assert restored.config.use_rank_priority_mode is False
    assert restored.config.weight_tier2_soft_max_excess == 210000
    assert restored.config.weight_hard_floor_shortfall == 95000
    assert restored.config.weight_soft_min_shortfall == 42000
    assert restored.config.weight_rank_priority_bonus == 5500
    restored_floors = {d.name: d.hard_min_wkly for d in restored.driver_profiles}
    assert restored_floors == {"Alex": 1, "Morgan": 3, "Taylor": 0}

    # Legacy payloads omitting `hard_min_wkly` and rank config fields fall back safely
    legacy_payload = dict(payload)
    legacy_payload["config"] = {
        k: v
        for k, v in payload["config"].items()
        if k
        not in {
            "use_rank_priority_mode",
            "weight_tier2_soft_max_excess",
            "weight_hard_floor_shortfall",
            "weight_soft_min_shortfall",
            "weight_rank_priority_bonus",
        }
    }
    legacy_payload["driver_profiles"] = [
        {k: v for k, v in d.items() if k != "hard_min_wkly"}
        for d in payload["driver_profiles"]
    ]
    legacy_restored = _deserialize_schedule_result(legacy_payload)
    assert legacy_restored.config.use_rank_priority_mode is True
    assert legacy_restored.config.weight_tier2_soft_max_excess == 180000
    assert legacy_restored.config.weight_hard_floor_shortfall == 80000
    assert legacy_restored.config.weight_soft_min_shortfall == 35000
    assert legacy_restored.config.weight_rank_priority_bonus == 4000
    legacy_floors = {d.name: d.hard_min_wkly for d in legacy_restored.driver_profiles}
    assert legacy_floors == {"Alex": 2, "Morgan": 2, "Taylor": 0}
