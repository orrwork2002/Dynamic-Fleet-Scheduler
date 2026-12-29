"""Characterization tests for the two DB schedule & attendance readers (Row R06).

Pins independent hand-calculated expected counts across BOTH current DB readers
against ONE real synthetic SQLite database (zero mocked `src/` collaborators):
- `src.ranking_store._load_db_attendance_summaries` & `load_db_attendance_summaries`
- `src.performance_store.load_performance_data_bundle_in_session` &
  `load_scorecard_ranking_inputs_in_session`

Covers all 5 schedule sources (active assignments, primary/stacked/archived metadata,
and `HistoricalCycleRecordORM` with both `grid_cell_rows` and JSON-only history),
archive overlap deduplication, mixed-case driver names, synthetic open/status cells,
same-day AM+PM double shifts, grid-only call-outs and excused DB overrides, vacated
call-out attribution, latest `(created_at, id)` tie-breaks, inclusive/exclusive
window boundaries, like-for-like unadjusted shared facts vs exception-adjusted
scorecard outputs (`AUDIT.md` adjustment #2), and fail-closed manager RBAC.
"""

from __future__ import annotations

import ast
import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import streamlit as st
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.auth import (
    SESSION_MANAGER_EMAIL_KEY,
    AuthContext,
    AuthorizationError,
)
from src.database import (
    ARCHIVE_SNAPSHOTS_META_ID,
    PAYLOAD_JSON_KEY,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    HistoricalCycleRecordORM,
    HistoricalDriverStatORM,
    HistoricalGridCellORM,
    PerformanceExceptionORM,
    TardinessRecordORM,
    VehicleSpecORM,
)
from src.models import DriverProfile, _format_called_out_cell
from src.performance_engine import reduce_attendance
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    MetricSkipReason,
    PerformanceExceptionCategory,
)
from src.performance_store import (
    load_performance_data_bundle_in_session,
    load_scorecard_ranking_inputs_in_session,
)
from src.ranking_engine import compute_reliability_metrics
from src.ranking_store import (
    _load_db_attendance_summaries,
    load_db_attendance_summaries,
)
from src.schedule_ledger_store import (
    GridCallOutSlot,
    decode_meta_json_payload,
    ingest_serialized_block_dict,
    ingest_serialized_grid_slots,
    load_schedule_and_attendance_in_session,
    load_schedule_slots_in_session,
    parse_iso_ledger_date,
)
from tests.conftest import AttrDict

_MGR = AuthContext.manager("fleet.manager@example.com")
_UNAUTH = AuthContext.unauthenticated()
_DRV_NO_PIN = AuthContext.driver(passcode_version=1)
_DRV_PIN = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)

# 14-day inclusive window: [2026-12-09, 2026-12-22]
_START_DATE = date(2026, 12, 9)
_END_DATE = date(2026, 12, 22)
_LOOKBACK_DAYS = 14
_WINDOW = DateWindow(start_date=_START_DATE, end_date=_END_DATE)
_TARDY_WEIGHT = 0.5


@dataclass(frozen=True)
class _ExpectedUnadjustedFacts:
    canonical_key: str
    roster_display_name: str
    ranking_first_seen_key: str
    total_scheduled_shifts: int
    unexcused_callouts: int
    excused_callouts: int
    unexcused_tardies: int
    excused_tardies: int
    effective_scheduled_shifts: int
    verified_worked_opportunities: int
    expected_reliability_pct_rounded: float
    expected_on_time_pct_rounded: float
    expected_on_time_pct_exact: float
    expected_on_time_eligible: bool
    expected_on_time_skip_reason: MetricSkipReason | None
    expected_total_minutes_late: int
    expected_known_tardy_minutes_n: int


# Independent hand-calculated oracle for the synthetic dataset seeded below.
# Every count is derived directly from the seeded rows in `_seed_five_source_db`.
_EXPECTED_BY_CANONICAL_KEY: dict[str, _ExpectedUnadjustedFacts] = {
    "scheduler:alex": _ExpectedUnadjustedFacts(
        canonical_key="scheduler:alex",
        roster_display_name="Alex",
        # Existing reader behavior: `ranking_store` keys by first-seen casing in
        # `scheduled_slots` (`"alex"` inserted first in `AssignmentRecordORM`),
        # whereas `performance_store` normalizes keys to `"scheduler:alex"` and
        # resolves `display_label` via `DriverProfileORM.name` (`"Alex"`).
        ranking_first_seen_key="alex",
        # 14 unique (date, alex, base_shift) slots in [2026-12-09, 2026-12-22]:
        #  1. Dec 09 AM  (Source 1 active "alex"; duplicated in Source 2)
        #  2. Dec 10 AM  (Source 1 active "Alex" — same-day AM+PM double shift #1)
        #  3. Dec 10 PM  (Source 1 active "Alex" — same-day AM+PM double shift #2)
        #  4. Dec 11 PM  (Source 2 primary grid-only)
        #  5. Dec 12 AM  (Source 2 primary grid-only "CALLED OUT: Alex" -> unexcused CO #1)
        #  6. Dec 13 AM  (Vacated CallOutRecordORM covered by Blair -> unexcused CO #2)
        #  7. Dec 14 AM  (Source 2 grid-only "CALLED OUT: Alex" overridden by excused CO #1)
        #  8. Dec 15 AM  (Source 3 stacked block id=3)
        #  9. Dec 16 AM  (Source 4 archived id=4 rec-1; Hist rec-1 skipped)
        # 10. Dec 17 AM  (Source 5 Hist rec-2 via grid_cell_rows)
        # 11. Dec 18 AM  (CallOutRecordORM newer created_at beats later-id older row -> excused CO #2)
        # 12. Dec 19 AM  (Source 5 Hist rec-3 via grid_lookup_serialized ONLY)
        # 13. Dec 21 AM  (CallOutRecordORM same-ts higher-id tie-break -> unexcused CO #3)
        # 14. Dec 22 AM  (Source 1 active end_date boundary)
        total_scheduled_shifts=14,
        unexcused_callouts=3,
        excused_callouts=2,
        # Dec 09 AM (12m unexcused); Dec 10 PM (5m excused wins over 20m older unexcused)
        unexcused_tardies=1,
        excused_tardies=1,
        effective_scheduled_shifts=12,  # 14 - 2 excused CO
        verified_worked_opportunities=9,  # 12 - 3 unexcused CO
        expected_reliability_pct_rounded=70.83,  # round(100 * (1 - 3.5 / 12), 2)
        expected_on_time_pct_rounded=88.89,  # round(100 * (1 - 1 / 9), 2)
        expected_on_time_pct_exact=100.0 * (8.0 / 9.0),
        expected_on_time_eligible=True,  # 9 >= default min_performance_shifts (5)
        expected_on_time_skip_reason=None,
        expected_total_minutes_late=17,  # 12 + 5
        expected_known_tardy_minutes_n=2,
    ),
    "scheduler:blair": _ExpectedUnadjustedFacts(
        canonical_key="scheduler:blair",
        roster_display_name="Blair",
        ranking_first_seen_key="Blair",
        # 6 unique (date, blair, base_shift) slots in [2026-12-09, 2026-12-22]:
        #  1. Dec 09 PM  (Source 2 primary start_date boundary)
        #  2. Dec 13 AM  (Source 1 active covering Alex's vacated slot; dup in Source 2)
        #  3. Dec 15 PM  (Source 3 stacked block id=3)
        #  4. Dec 17 PM  (Source 5 Hist rec-2 via grid_cell_rows)
        #  5. Dec 20 PM  (Source 5 Hist rec-3 via grid_lookup_serialized ONLY)
        #  6. Dec 22 PM  (CallOutRecordORM end_date boundary -> excused CO #1)
        total_scheduled_shifts=6,
        unexcused_callouts=0,
        excused_callouts=1,
        # Dec 13 AM (10m unexcused); Dec 15 PM (same-ts higher-id 0m excused beats 18m unexcused)
        unexcused_tardies=1,
        excused_tardies=1,
        effective_scheduled_shifts=5,  # 6 - 1 excused CO
        verified_worked_opportunities=5,  # 5 - 0 unexcused CO
        expected_reliability_pct_rounded=90.0,  # 100 * (1 - 0.5 / 5)
        expected_on_time_pct_rounded=80.0,  # 100 * (1 - 1 / 5)
        expected_on_time_pct_exact=80.0,
        expected_on_time_eligible=True,  # 5 >= default min_performance_shifts (5)
        expected_on_time_skip_reason=None,
        expected_total_minutes_late=10,  # 10 + 0
        expected_known_tardy_minutes_n=2,
    ),
    "scheduler:casey": _ExpectedUnadjustedFacts(
        canonical_key="scheduler:casey",
        roster_display_name="Casey",
        ranking_first_seen_key="Casey",
        # 4 unique (date, casey, base_shift) slots in [2026-12-09, 2026-12-22]:
        #  1. Dec 16 PM  (Source 4 archived id=4 rec-1; Hist rec-1 sentinel skipped)
        #  2. Dec 18 AM  (Source 5 Hist rec-2 via grid_cell_rows; JSON sentinel ignored)
        #  3. Dec 20 AM  (Source 5 Hist rec-3 via grid_lookup_serialized ONLY)
        #  4. Dec 22 PM  (Source 1 active end_date boundary)
        total_scheduled_shifts=4,
        unexcused_callouts=0,
        excused_callouts=0,
        unexcused_tardies=0,
        excused_tardies=0,
        effective_scheduled_shifts=4,
        verified_worked_opportunities=4,
        expected_reliability_pct_rounded=100.0,
        expected_on_time_pct_rounded=100.0,
        expected_on_time_pct_exact=100.0,
        expected_on_time_eligible=False,  # 4 < default min_performance_shifts (5)
        expected_on_time_skip_reason=MetricSkipReason.INSUFFICIENT_SAMPLE,
        expected_total_minutes_late=0,
        expected_known_tardy_minutes_n=0,
    ),
}


def _make_driver(name: str, shift_type: str) -> DriverProfile:
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status="Active",
        avail_days_per_wk=5,
        min_wkly=3,
        max_wkly=5,
        target_2wk=8,
        target_w1=4,
        target_w2=4,
        hard_min_wkly=2,
    )


async def _seed_five_source_db(session: AsyncSession) -> dict[str, int]:
    """Seeds one synthetic SQLite DB spanning all 5 schedule sources and both ledgers."""
    session.add_all(
        [
            VehicleSpecORM(vehicle_id="V1", status="Active", shifts_per_day=2),
            VehicleSpecORM(vehicle_id="V2", status="Active", shifts_per_day=2),
            VehicleSpecORM(vehicle_id="V3", status="Active", shifts_per_day=2),
            DriverProfileORM(
                name="Alex",
                shift_type="Morning",
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
            ),
            DriverProfileORM(
                name="Blair",
                shift_type="Afternoon",
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
            ),
            DriverProfileORM(
                name="Casey",
                shift_type="Morning",
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
            ),
            CycleDateConfigORM(
                id=1,
                week1_start=_START_DATE,
                cycle_length_days=_LOOKBACK_DAYS,
            ),
        ]
    )
    await session.flush()

    # ------------------------------------------------------------------
    # Source 1: Active AssignmentRecordORM
    # ------------------------------------------------------------------
    session.add_all(
        [
            # Outside start_date - 1 (must be excluded)
            AssignmentRecordORM(
                day_idx=-1,
                week_num=1,
                day_label="Tue 8th",
                calendar_date="2026-12-08",
                vehicle="V1",
                shift="Morning",
                driver="Alex",
            ),
            # Inclusive start_date, lowercase "alex" inserted first (mixed-case check)
            AssignmentRecordORM(
                day_idx=0,
                week_num=1,
                day_label="Wed 9th",
                calendar_date="2026-12-09",
                vehicle="V1",
                shift="Morning",
                driver="alex",
            ),
            # Same-day AM + PM double shift for Alex (capitalized "Alex")
            AssignmentRecordORM(
                day_idx=1,
                week_num=1,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="V1",
                shift="Morning",
                driver="Alex",
            ),
            AssignmentRecordORM(
                day_idx=1,
                week_num=1,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="V2",
                shift="Afternoon",
                driver="Alex",
            ),
            # Synthetic open slots (must NEVER be counted as drivers)
            AssignmentRecordORM(
                day_idx=2,
                week_num=1,
                day_label="Fri 11th",
                calendar_date="2026-12-11",
                vehicle="V1",
                shift="Morning",
                driver="OPEN (Unfilled)",
            ),
            AssignmentRecordORM(
                day_idx=2,
                week_num=1,
                day_label="Fri 11th",
                calendar_date="2026-12-11",
                vehicle="V2",
                shift="Afternoon",
                driver="OPEN SHIFT",
            ),
            # Blair covers Alex's vacated call-out slot on Dec 13 AM
            AssignmentRecordORM(
                day_idx=4,
                week_num=1,
                day_label="Sun 13th",
                calendar_date="2026-12-13",
                vehicle="V1",
                shift="Morning",
                driver="Blair",
            ),
            # Inclusive end_date boundary shifts
            AssignmentRecordORM(
                day_idx=13,
                week_num=2,
                day_label="Tue 22nd",
                calendar_date="2026-12-22",
                vehicle="V1",
                shift="Morning",
                driver="Alex",
            ),
            AssignmentRecordORM(
                day_idx=13,
                week_num=2,
                day_label="Tue 22nd",
                calendar_date="2026-12-22",
                vehicle="V2",
                shift="Afternoon",
                driver="Casey",
            ),
            # Outside end_date + 1 (must be excluded)
            AssignmentRecordORM(
                day_idx=14,
                week_num=2,
                day_label="Wed 23rd",
                calendar_date="2026-12-23",
                vehicle="V1",
                shift="Morning",
                driver="Alex",
            ),
            AssignmentRecordORM(
                day_idx=14,
                week_num=2,
                day_label="Wed 23rd",
                calendar_date="2026-12-23",
                vehicle="V2",
                shift="Afternoon",
                driver="Blair",
            ),
        ]
    )

    # ------------------------------------------------------------------
    # Source 2: Primary ActiveScheduleMetadataORM(id=1)
    # ------------------------------------------------------------------
    session.add(
        ActiveScheduleMetadataORM(
            id=PRIMARY_ACTIVE_META_ID,
            status="OPTIMAL",
            grid_lookup_serialized={
                # Duplicate of active Dec 09 AM (must NOT double-count)
                "0|V1|Morning": "Alex",
                # Blair inclusive start_date grid-only shift (Dec 09 PM)
                "0|V2|Afternoon": "Blair",
                # Synthetic cells (must be ignored)
                "2|V1|Morning": "OPEN (Unfilled)",
                "2|V2|Afternoon": "OPEN SHIFT",
                "2|V3|Morning": "GROUNDED",
                # Grid-only worked shift for Alex (Dec 11 PM)
                "2|V3|Afternoon": "Alex",
                # Grid-only canonical call-out cell for Alex (Dec 12 AM, no DB row)
                "3|V1|Morning": _format_called_out_cell("Alex"),
                # Parenthesis form without colon: `_extract_called_out_driver` yields ""
                # so both readers currently skip it rather than crashing or double-counting.
                "3|V2|Afternoon": "CALLED OUT (Alex)",
                # Duplicate of Blair covering Alex's vacated Dec 13 AM slot
                "4|V1|Morning": "Blair",
                # Grid-only call-out cell for Alex (Dec 14 AM) overridden by excused DB row
                "5|V2|Morning": _format_called_out_cell("Alex"),
            },
            driver_lookup_serialized={},
        )
    )

    # ------------------------------------------------------------------
    # Source 3: Stacked ActiveScheduleMetadataORM(id=3)
    # ------------------------------------------------------------------
    session.add(
        ActiveScheduleMetadataORM(
            id=STACKED_BLOCKS_META_ID,
            status="STACKED_BLOCKS (1)",
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "blocks": [
                            {
                                "block_id": "2026-12-08",
                                "cycle_dates": {
                                    "week1_start": "2026-12-08",
                                    "cycle_length_days": 16,
                                },
                                "grid_lookup_serialized": {
                                    "0|V3|Morning": "Alex",  # Dec 08 (outside)
                                    "7|V3|Morning": "Alex",  # Dec 15 AM (in)
                                    "7|V3|Afternoon": "Blair",  # Dec 15 PM (in)
                                    "8|V3|Morning": "OPEN SHIFT",  # synthetic
                                    "15|V3|Morning": "Blair",  # Dec 23 (outside)
                                },
                            }
                        ]
                    }
                )
            },
            driver_lookup_serialized={},
        )
    )

    # ------------------------------------------------------------------
    # Source 4: Archived ActiveScheduleMetadataORM(id=4) wrapped snapshots
    # ------------------------------------------------------------------
    session.add(
        ActiveScheduleMetadataORM(
            id=ARCHIVE_SNAPSHOTS_META_ID,
            status="ARCHIVE_SNAPSHOTS",
            grid_lookup_serialized={
                PAYLOAD_JSON_KEY: json.dumps(
                    {
                        "snapshots": {
                            "rec-1": {
                                "cycle_dates": {
                                    "week1_start": "2026-12-16",
                                    "cycle_length_days": 14,
                                },
                                "grid_lookup_serialized": {
                                    "0|V3|Morning": "Alex",  # Dec 16 AM (in)
                                    "0|V3|Afternoon": "Casey",  # Dec 16 PM (in)
                                    "7|V3|Morning": "Casey",  # Dec 23 (outside)
                                },
                            }
                        }
                    }
                )
            },
            driver_lookup_serialized={},
        )
    )

    # ------------------------------------------------------------------
    # Source 5: HistoricalCycleRecordORM
    # - rec-1: overlaps id=4 (MUST be skipped completely!)
    # - rec-2: normalized grid_cell_rows (takes precedence over JSON fallback)
    # - rec-3: grid_lookup_serialized ONLY (JSON-only history fallback)
    # ------------------------------------------------------------------
    session.add_all(
        [
            HistoricalCycleRecordORM(
                record_id="rec-1",
                cycle_label="Dec 16, 2026 - Dec 29, 2026",
                saved_at="2026-12-22 18:00:00",
                driver_shift_counts={},
                driver_targets={},
                grid_lookup_serialized={},
                grid_cell_rows=[
                    HistoricalGridCellORM(
                        record_id="rec-1",
                        day_idx=0,
                        vehicle_id="V3",
                        shift="Morning",
                        assigned_value="Alex",
                    ),
                    # Sentinels on otherwise-empty slots: would inflate Alex (Dec 18 PM)
                    # and Casey (Dec 17 PM) if rec-1 were not skipped!
                    HistoricalGridCellORM(
                        record_id="rec-1",
                        day_idx=2,
                        vehicle_id="V3",
                        shift="Afternoon",
                        assigned_value="Alex",
                    ),
                    HistoricalGridCellORM(
                        record_id="rec-1",
                        day_idx=1,
                        vehicle_id="V3",
                        shift="Afternoon",
                        assigned_value="Casey",
                    ),
                ],
            ),
            HistoricalCycleRecordORM(
                record_id="rec-2",
                cycle_label="Dec 17, 2026 - Dec 30, 2026",
                saved_at="2026-12-22 18:05:00",
                driver_shift_counts={},
                driver_targets={},
                # Sentinel JSON cell: must be ignored when grid_cell_rows is non-empty
                grid_lookup_serialized={"2|V3|Morning": "Casey"},
                grid_cell_rows=[
                    HistoricalGridCellORM(
                        record_id="rec-2",
                        day_idx=0,
                        vehicle_id="V1",
                        shift="Morning",
                        assigned_value="Alex",  # Dec 17 AM
                    ),
                    HistoricalGridCellORM(
                        record_id="rec-2",
                        day_idx=0,
                        vehicle_id="V2",
                        shift="Afternoon",
                        assigned_value="Blair",  # Dec 17 PM
                    ),
                    HistoricalGridCellORM(
                        record_id="rec-2",
                        day_idx=1,
                        vehicle_id="V1",
                        shift="Morning",
                        assigned_value="Casey",  # Dec 18 AM
                    ),
                    HistoricalGridCellORM(
                        record_id="rec-2",
                        day_idx=1,
                        vehicle_id="V2",
                        shift="Afternoon",
                        assigned_value="OPEN (Unfilled)",  # synthetic
                    ),
                ],
            ),
            HistoricalCycleRecordORM(
                record_id="rec-3",
                cycle_label="Cycle 2026-12-19 to 2027-01-01",
                saved_at="2026-12-22 18:10:00",
                driver_shift_counts={},
                driver_targets={},
                grid_lookup_serialized={
                    "0|V1|Morning": "Alex",  # Dec 19 AM
                    "1|V2|Afternoon": "Blair",  # Dec 20 PM
                    "1|V1|Morning": "Casey",  # Dec 20 AM
                    "2|V3|Morning": "OPEN SHIFT",  # synthetic
                    "4|V1|Morning": "Casey",  # Dec 23 (outside)
                },
                grid_cell_rows=[],
            ),
        ]
    )

    # ------------------------------------------------------------------
    # Attendance Ledger 1: CallOutRecordORM
    # ------------------------------------------------------------------
    co_outside_before = CallOutRecordORM(
        week_of="2026-12-08",
        day_idx=0,
        day_label="Tue 8th",
        calendar_date="2026-12-08",
        vehicle="V1",
        shift="Morning",
        driver="Alex",
        vacated_to_open=False,
        is_excused=False,
        incident_category="unexcused_callout",
        created_at=datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
    )
    co_outside_after = CallOutRecordORM(
        week_of="2026-12-22",
        day_idx=1,
        day_label="Wed 23rd",
        calendar_date="2026-12-23",
        vehicle="V1",
        shift="Morning",
        driver="Alex",
        vacated_to_open=False,
        is_excused=False,
        incident_category="unexcused_callout",
        created_at=datetime(2026, 12, 23, 12, 0, tzinfo=UTC),
    )
    co_vacated_alex = CallOutRecordORM(
        week_of="2026-12-09",
        day_idx=4,
        day_label="Sun 13th",
        calendar_date="2026-12-13",
        vehicle="V1",
        shift="Morning",
        driver="Alex",
        vacated_to_open=True,
        is_excused=False,
        incident_category="unexcused_callout",
        notice_minutes=45,
        created_at=datetime(2026, 12, 13, 8, 0, tzinfo=UTC),
    )
    co_override_grid_excused = CallOutRecordORM(
        week_of="2026-12-09",
        day_idx=5,
        day_label="Mon 14th",
        calendar_date="2026-12-14",
        vehicle="V2",
        shift="Morning",
        driver="Alex",
        vacated_to_open=False,
        is_excused=True,
        incident_category="excused_sick",
        notice_minutes=180,
        created_at=datetime(2026, 12, 14, 7, 0, tzinfo=UTC),
    )
    # Latest created_at wins even with lower id: insert newer row FIRST, older row SECOND
    co_newer_ts_lower_id = CallOutRecordORM(
        week_of="2026-12-09",
        day_idx=9,
        day_label="Fri 18th",
        calendar_date="2026-12-18",
        vehicle="V1",
        shift="Morning",
        driver="Alex",
        vacated_to_open=False,
        is_excused=True,
        incident_category="excused_pto",
        created_at=datetime(2026, 12, 18, 14, 0, tzinfo=UTC),
    )
    co_older_ts_higher_id = CallOutRecordORM(
        week_of="2026-12-09",
        day_idx=9,
        day_label="Fri 18th",
        calendar_date="2026-12-18",
        vehicle="V2",
        shift="Morning Shift",
        driver="Alex",
        vacated_to_open=False,
        is_excused=False,
        incident_category="unexcused_callout",
        created_at=datetime(2026, 12, 18, 9, 0, tzinfo=UTC),
    )
    # Same-timestamp higher-id tie-break: insert excused first, unexcused second
    co_same_ts_lower_id = CallOutRecordORM(
        week_of="2026-12-09",
        day_idx=12,
        day_label="Mon 21st",
        calendar_date="2026-12-21",
        vehicle="V1",
        shift="Morning",
        driver="Alex",
        vacated_to_open=False,
        is_excused=True,
        incident_category="excused_other",
        created_at=datetime(2026, 12, 21, 10, 0, tzinfo=UTC),
    )
    co_same_ts_higher_id = CallOutRecordORM(
        week_of="2026-12-09",
        day_idx=12,
        day_label="Mon 21st",
        calendar_date="2026-12-21",
        vehicle="V2",
        shift="Morning",
        driver="Alex",
        vacated_to_open=False,
        is_excused=False,
        incident_category="unexcused_callout",
        created_at=datetime(2026, 12, 21, 10, 0, tzinfo=UTC),
    )
    co_blair_end_date = CallOutRecordORM(
        week_of="2026-12-09",
        day_idx=13,
        day_label="Tue 22nd",
        calendar_date="2026-12-22",
        vehicle="V2",
        shift="Afternoon",
        driver="Blair",
        vacated_to_open=False,
        is_excused=True,
        incident_category="excused_sick",
        created_at=datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
    )

    for co_row in (
        co_outside_before,
        co_outside_after,
        co_vacated_alex,
        co_override_grid_excused,
        co_newer_ts_lower_id,
        co_older_ts_higher_id,
        co_same_ts_lower_id,
        co_same_ts_higher_id,
        co_blair_end_date,
    ):
        session.add(co_row)
        await session.flush()

    assert int(co_newer_ts_lower_id.id) < int(co_older_ts_higher_id.id)
    assert int(co_same_ts_lower_id.id) < int(co_same_ts_higher_id.id)

    # ------------------------------------------------------------------
    # Attendance Ledger 2: TardinessRecordORM
    # ------------------------------------------------------------------
    td_outside_before = TardinessRecordORM(
        week_of="2026-12-08",
        day_idx=0,
        day_label="Tue 8th",
        calendar_date="2026-12-08",
        vehicle="V1",
        shift="Morning",
        driver="Alex",
        is_excused=False,
        incident_category="unexcused_tardy",
        minutes_late=25,
        created_at=datetime(2026, 12, 8, 14, 25, tzinfo=UTC),
    )
    td_outside_after = TardinessRecordORM(
        week_of="2026-12-22",
        day_idx=1,
        day_label="Wed 23rd",
        calendar_date="2026-12-23",
        vehicle="V2",
        shift="Afternoon",
        driver="Blair",
        is_excused=False,
        incident_category="unexcused_tardy",
        minutes_late=15,
        created_at=datetime(2026, 12, 23, 22, 45, tzinfo=UTC),
    )
    td_alex_start_date = TardinessRecordORM(
        week_of="2026-12-09",
        day_idx=0,
        day_label="Wed 9th",
        calendar_date="2026-12-09",
        vehicle="V1",
        shift="Morning",
        driver="Alex",
        is_excused=False,
        incident_category="unexcused_tardy",
        minutes_late=12,
        created_at=datetime(2026, 12, 9, 14, 15, tzinfo=UTC),
    )
    # Latest created_at wins even with lower id (Alex Dec 10 PM of double shift)
    td_alex_newer_ts_lower_id = TardinessRecordORM(
        week_of="2026-12-09",
        day_idx=1,
        day_label="Thu 10th",
        calendar_date="2026-12-10",
        vehicle="V2",
        shift="Afternoon",
        driver="Alex",
        is_excused=True,
        incident_category="excused_tardy",
        minutes_late=5,
        created_at=datetime(2026, 12, 10, 23, 0, tzinfo=UTC),
    )
    td_alex_older_ts_higher_id = TardinessRecordORM(
        week_of="2026-12-09",
        day_idx=1,
        day_label="Thu 10th",
        calendar_date="2026-12-10",
        vehicle="V3",
        shift="Afternoon Shift",
        driver="Alex",
        is_excused=False,
        incident_category="unexcused_tardy",
        minutes_late=20,
        created_at=datetime(2026, 12, 10, 22, 10, tzinfo=UTC),
    )
    # Same-timestamp higher-id tie-break for Blair on Dec 15 PM (0m excused wins)
    td_blair_same_ts_lower_id = TardinessRecordORM(
        week_of="2026-12-09",
        day_idx=6,
        day_label="Tue 15th",
        calendar_date="2026-12-15",
        vehicle="V3",
        shift="Afternoon",
        driver="Blair",
        is_excused=False,
        incident_category="unexcused_tardy",
        minutes_late=18,
        created_at=datetime(2026, 12, 15, 22, 30, tzinfo=UTC),
    )
    td_blair_same_ts_higher_id = TardinessRecordORM(
        week_of="2026-12-09",
        day_idx=6,
        day_label="Tue 15th",
        calendar_date="2026-12-15",
        vehicle="V1",
        shift="Afternoon",
        driver="Blair",
        is_excused=True,
        incident_category="excused_tardy",
        minutes_late=0,
        created_at=datetime(2026, 12, 15, 22, 30, tzinfo=UTC),
    )
    # Unexcused tardy on Blair's coverage of Alex's vacated Dec 13 AM shift
    td_blair_vacated_coverage = TardinessRecordORM(
        week_of="2026-12-09",
        day_idx=4,
        day_label="Sun 13th",
        calendar_date="2026-12-13",
        vehicle="V1",
        shift="Morning",
        driver="Blair",
        is_excused=False,
        incident_category="unexcused_tardy",
        minutes_late=10,
        created_at=datetime(2026, 12, 13, 14, 15, tzinfo=UTC),
    )

    for td_row in (
        td_outside_before,
        td_outside_after,
        td_alex_start_date,
        td_alex_newer_ts_lower_id,
        td_alex_older_ts_higher_id,
        td_blair_same_ts_lower_id,
        td_blair_same_ts_higher_id,
        td_blair_vacated_coverage,
    ):
        session.add(td_row)
        await session.flush()

    assert int(td_alex_newer_ts_lower_id.id) < int(td_alex_older_ts_higher_id.id)
    assert int(td_blair_same_ts_lower_id.id) < int(td_blair_same_ts_higher_id.id)

    await session.commit()
    return {
        "co_override_grid_excused_id": int(co_override_grid_excused.id),
        "co_vacated_alex_id": int(co_vacated_alex.id),
        "co_newer_ts_lower_id": int(co_newer_ts_lower_id.id),
        "co_same_ts_higher_id": int(co_same_ts_higher_id.id),
        "td_alex_newer_ts_lower_id": int(td_alex_newer_ts_lower_id.id),
        "td_blair_same_ts_higher_id": int(td_blair_same_ts_higher_id.id),
    }


@pytest.mark.asyncio
async def test_both_db_readers_match_independent_oracle_across_five_sources(
    async_db_engine: AsyncEngine,
) -> None:
    """Pins hand-calculated unadjusted counts across both DB readers on one SQLite DB."""
    factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    async with factory() as seed_db:
        seeded_ids = await _seed_five_source_db(seed_db)

    drivers = [
        _make_driver("Alex", "Morning"),
        _make_driver("Blair", "Afternoon"),
        _make_driver("Casey", "Morning"),
    ]

    async with factory() as read_db:
        ranking_private = await _load_db_attendance_summaries(
            read_db,
            lookback_days=_LOOKBACK_DAYS,
            as_of_date=_END_DATE,
            auth_context=_MGR,
        )
        ranking_public = await load_db_attendance_summaries(
            read_db,
            lookback_days=_LOOKBACK_DAYS,
            as_of_date=_END_DATE,
            auth_context=_MGR,
        )
        bundle = await load_performance_data_bundle_in_session(
            read_db,
            window=_WINDOW,
            auth_context=_MGR,
            as_of_date=_END_DATE,
            include_previous_window=False,
            include_coaching_and_reviews=False,
            seed_defaults=False,
        )
        _policy, ranking_inputs = await load_scorecard_ranking_inputs_in_session(
            read_db,
            drivers=drivers,
            auth_context=_MGR,
            as_of_date=_END_DATE,
            lookback_days=_LOOKBACK_DAYS,
            tardy_weight_override=_TARDY_WEIGHT,
        )

    # 1. Private and public ranking_store loaders return identical summaries.
    assert ranking_private == ranking_public

    # 2. Synthetic cells and parenthesis-only call-out tokens never leak as drivers;
    #    casing differences between readers are pinned transparently.
    assert set(ranking_public.keys()) == {"alex", "Blair", "Casey"}
    assert set(bundle.scheduled_counts_by_driver.keys()) == {
        "scheduler:alex",
        "scheduler:blair",
        "scheduler:casey",
    }
    assert set(ranking_inputs.keys()) == {"Alex", "Blair", "Casey"}

    # Verify performance_store attendance_events resolve roster casing ("Alex")
    # while ranking_store preserves first-seen slot casing ("alex").
    alex_events = [
        ev
        for ev in bundle.attendance_events
        if ev.driver_identity.canonical_key == "scheduler:alex"
    ]
    assert alex_events
    assert all(ev.driver_identity.display_label == "Alex" for ev in alex_events)
    assert ranking_public["alex"].driver_name == "alex"

    # 3. Verify every driver's unadjusted shared facts match the independent oracle
    #    AND agree like-for-like across both DB readers.
    for canonical_key, expected in _EXPECTED_BY_CANONICAL_KEY.items():
        rank_sum = ranking_public[expected.ranking_first_seen_key]
        rank_rel, rank_ot, rank_eff = compute_reliability_metrics(
            rank_sum, tardy_weight=_TARDY_WEIGHT
        )

        # Ranking store vs independent hand-calculated oracle
        assert rank_sum.total_scheduled_shifts == expected.total_scheduled_shifts
        assert rank_sum.unexcused_callouts == expected.unexcused_callouts
        assert rank_sum.excused_callouts == expected.excused_callouts
        assert rank_sum.unexcused_tardies == expected.unexcused_tardies
        assert rank_sum.excused_tardies == expected.excused_tardies
        assert (
            rank_sum.effective_scheduled_shifts == expected.effective_scheduled_shifts
        )
        assert rank_eff == expected.effective_scheduled_shifts
        assert rank_rel == pytest.approx(expected.expected_reliability_pct_rounded)
        assert rank_ot == pytest.approx(expected.expected_on_time_pct_rounded)

        # Performance store bundle + unadjusted reduce_attendance vs oracle & ranking_store
        assert (
            bundle.scheduled_counts_by_driver[canonical_key]
            == expected.total_scheduled_shifts
        )
        perf_att = reduce_attendance(
            CanonicalDriverIdentity.for_scheduler(expected.roster_display_name),
            total_scheduled_shifts=bundle.scheduled_counts_by_driver[canonical_key],
            attendance_events=bundle.attendance_events,
            exceptions=(),
            swap_cancellations=(),
            window=_WINDOW,
            tardy_weight=_TARDY_WEIGHT,
        )
        assert perf_att.total_scheduled_shifts == rank_sum.total_scheduled_shifts
        assert perf_att.unexcused_absences == rank_sum.unexcused_callouts
        assert perf_att.excused_absences == rank_sum.excused_callouts
        assert perf_att.unexcused_tardies == rank_sum.unexcused_tardies
        assert perf_att.excused_tardies == rank_sum.excused_tardies
        assert (
            perf_att.effective_scheduled_shifts == rank_sum.effective_scheduled_shifts
        )
        assert (
            perf_att.verified_worked_opportunities
            == expected.verified_worked_opportunities
        )
        assert perf_att.attendance_reliability_pct is not None
        assert perf_att.on_time_pct is not None
        assert round(perf_att.attendance_reliability_pct, 2) == pytest.approx(rank_rel)
        assert round(perf_att.on_time_pct, 2) == pytest.approx(rank_ot)
        assert perf_att.total_minutes_late == expected.expected_total_minutes_late
        assert perf_att.known_tardy_minutes_n == expected.expected_known_tardy_minutes_n

        # Scorecard ranking inputs adapter exposes matching unadjusted on-time inputs
        sc_inputs = ranking_inputs[expected.roster_display_name]
        assert sc_inputs.on_time_pct.raw_n == expected.total_scheduled_shifts
        assert (
            sc_inputs.on_time_pct.eligible_n == expected.verified_worked_opportunities
        )
        assert sc_inputs.on_time_pct.is_eligible is expected.expected_on_time_eligible
        assert (
            sc_inputs.on_time_pct.skipped_reason
            is expected.expected_on_time_skip_reason
        )
        assert sc_inputs.on_time_pct.provenance == "verified_attendance"
        assert sc_inputs.on_time_pct.raw_value == pytest.approx(
            expected.expected_on_time_pct_exact
        )
        assert sc_inputs.on_time_pct.adjusted_value == pytest.approx(
            expected.expected_on_time_pct_exact
        )

    # 4. Pin winning event provenance details in `performance_store` bundle:
    #    grid-only call-out detail, excused override, vacated attribution, and tie-break winners.
    events_by_key: dict[tuple[str, date, str], Any] = {
        (ev.driver_identity.canonical_key, ev.shift_date, ev.event_kind): ev
        for ev in bundle.attendance_events
    }
    # No out-of-window events leaked into bundle.attendance_events
    assert all(_WINDOW.contains(ev.shift_date) for ev in bundle.attendance_events)

    # Grid-only call-out (Dec 12 AM) preserves vehicle & shift metadata with record_id=None
    grid_co = events_by_key[("scheduler:alex", date(2026, 12, 12), "callout")]
    assert grid_co.record_id is None
    assert grid_co.is_excused is False
    assert grid_co.scheduled_vehicle_id == "V1"
    assert grid_co.scheduled_shift_key == "Morning"

    # Vacated call-out (Dec 13 AM) remains attributed to Alex even though Blair covered V1 AM
    vacated_co = events_by_key[("scheduler:alex", date(2026, 12, 13), "callout")]
    assert vacated_co.record_id == seeded_ids["co_vacated_alex_id"]
    assert vacated_co.is_excused is False
    assert vacated_co.notice_minutes == 45

    # Excused DB row overrides grid-only "CALLED OUT: Alex" on Dec 14 AM
    override_co = events_by_key[("scheduler:alex", date(2026, 12, 14), "callout")]
    assert override_co.record_id == seeded_ids["co_override_grid_excused_id"]
    assert override_co.is_excused is True
    assert override_co.incident_category == "excused_sick"

    # Newer created_at beats later-inserted older row (both call-out and tardiness)
    newer_co = events_by_key[("scheduler:alex", date(2026, 12, 18), "callout")]
    assert newer_co.record_id == seeded_ids["co_newer_ts_lower_id"]
    assert newer_co.is_excused is True

    newer_td = events_by_key[("scheduler:alex", date(2026, 12, 10), "tardiness")]
    assert newer_td.record_id == seeded_ids["td_alex_newer_ts_lower_id"]
    assert newer_td.is_excused is True
    assert newer_td.minutes_late == 5

    # Same-timestamp higher-id tie-break wins (both call-out and tardiness)
    tie_co = events_by_key[("scheduler:alex", date(2026, 12, 21), "callout")]
    assert tie_co.record_id == seeded_ids["co_same_ts_higher_id"]
    assert tie_co.is_excused is False

    tie_td = events_by_key[("scheduler:blair", date(2026, 12, 15), "tardiness")]
    assert tie_td.record_id == seeded_ids["td_blair_same_ts_higher_id"]
    assert tie_td.is_excused is True
    assert tie_td.minutes_late == 0


@pytest.mark.asyncio
async def test_adjusted_scorecard_exclusion_preserves_unadjusted_shared_facts(
    async_db_engine: AsyncEngine,
) -> None:
    """Per AUDIT.md adjustment #2, operational exclusions adjust scorecards without altering raw shared facts."""
    factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    async with factory() as seed_db:
        await _seed_five_source_db(seed_db)
        # Add an active punctuality-excluding exception for Blair's Dec 13 AM tardy
        seed_db.add(
            PerformanceExceptionORM(
                canonical_driver_key="scheduler:blair",
                shift_date=date(2026, 12, 13),
                schedule_calendar_date="2026-12-13",
                schedule_vehicle="V1",
                schedule_shift_key="Morning",
                category=PerformanceExceptionCategory.MANAGEMENT_DIRECTED.value,
                notes="Hub yard dispatch hold",
                is_excused=True,
                exclude_from_attendance=False,
                exclude_from_punctuality=True,
                exclude_from_drive_time=False,
                exclude_from_target_rate=False,
                exclude_from_incomplete_rate=False,
                is_active=True,
                version=1,
                created_by="fleet.manager@example.com",
                updated_by="fleet.manager@example.com",
            )
        )
        await seed_db.commit()

    blair = _make_driver("Blair", "Afternoon")
    async with factory() as read_db:
        ranking_summaries = await load_db_attendance_summaries(
            read_db,
            lookback_days=_LOOKBACK_DAYS,
            as_of_date=_END_DATE,
            auth_context=_MGR,
        )
        bundle = await load_performance_data_bundle_in_session(
            read_db,
            window=_WINDOW,
            auth_context=_MGR,
            as_of_date=_END_DATE,
            include_previous_window=False,
            include_coaching_and_reviews=False,
            seed_defaults=False,
        )
        _policy, ranking_inputs = await load_scorecard_ranking_inputs_in_session(
            read_db,
            drivers=[blair],
            auth_context=_MGR,
            as_of_date=_END_DATE,
            lookback_days=_LOOKBACK_DAYS,
            tardy_weight_override=_TARDY_WEIGHT,
        )

    # Raw shared facts stay identical across both readers despite the operational exception
    assert ranking_summaries["Blair"].total_scheduled_shifts == 6
    assert ranking_summaries["Blair"].unexcused_tardies == 1
    assert bundle.scheduled_counts_by_driver["scheduler:blair"] == 6
    blair_unexcused_tardies = [
        ev
        for ev in bundle.attendance_events
        if ev.driver_identity.canonical_key == "scheduler:blair"
        and ev.event_kind == "tardiness"
        and not ev.is_excused
    ]
    assert len(blair_unexcused_tardies) == 1

    # Adjusted scorecard policy legitimately differs: Blair's Dec 13 AM shift is excluded
    # from punctuality (verified_worked_opportunities: 5 -> 4, on_time_pct: 80.0% -> 100.0%).
    blair_sc = ranking_inputs["Blair"].on_time_pct
    assert blair_sc.raw_n == 6
    assert blair_sc.eligible_n == 4
    assert blair_sc.is_eligible is False
    assert blair_sc.skipped_reason is MetricSkipReason.INSUFFICIENT_SAMPLE
    assert blair_sc.adjusted_value == pytest.approx(100.0)
    assert len(blair_sc.applied_exception_reasons) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("denied_ctx", [None, _UNAUTH, _DRV_NO_PIN, _DRV_PIN])
async def test_public_db_readers_fail_closed_for_non_managers(
    async_db_engine: AsyncEngine,
    denied_ctx: AuthContext | None,
) -> None:
    """All public DB schedule/attendance readers reject None, Unauthenticated, and Driver roles."""
    factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    async with factory() as db:
        with pytest.raises(AuthorizationError):
            await load_db_attendance_summaries(
                db,
                lookback_days=_LOOKBACK_DAYS,
                as_of_date=_END_DATE,
                auth_context=denied_ctx,
            )
        with pytest.raises(AuthorizationError):
            await load_performance_data_bundle_in_session(
                db,
                window=_WINDOW,
                auth_context=denied_ctx,
                as_of_date=_END_DATE,
            )
        with pytest.raises(AuthorizationError):
            await load_scorecard_ranking_inputs_in_session(
                db,
                drivers=[_make_driver("Alex", "Morning")],
                auth_context=denied_ctx,
                as_of_date=_END_DATE,
                lookback_days=_LOOKBACK_DAYS,
            )


# ==============================================================================
# R07: UNIFIED SCHEDULE DECODING, LAYER BOUNDARIES & SAFE DIAGNOSTICS
# ==============================================================================

_REPO_ROOT = Path(__file__).resolve().parent.parent

_FORBIDDEN_LEDGER_IMPORT_PREFIXES: tuple[str, ...] = (
    "streamlit",
    "app",
    "src.ui",
    "src.ranking_",
    "src.performance_",
    "src.swap_routes",
    "src.attendance_service",
)

_FORBIDDEN_DUPLICATE_DECODERS: frozenset[str] = frozenset(
    {
        "_decode_meta_json_payload",
        "_ingest_serialized_grid_slots",
        "_ingest_serialized_block_dict",
        "_ingest_grid_slots_for_window",
        "_ingest_serialized_block_for_window",
    }
)


_FORBIDDEN_DIRECT_SCHEDULE_ORMS: frozenset[str] = frozenset(
    {
        "AssignmentRecordORM",
        "ActiveScheduleMetadataORM",
        "CycleDateConfigORM",
        "HistoricalCycleRecordORM",
    }
)


_FORBIDDEN_DIRECT_ATTENDANCE_ORMS: frozenset[str] = frozenset(
    {
        "CallOutRecordORM",
        "TardinessRecordORM",
    }
)


def test_schedule_ledger_store_layer_boundaries_and_single_decoder_ownership() -> None:
    """R07/R08/R09: Enforces strict lower-layer imports, zero commit/rollback, and single ledger ownership."""
    ledger_path = _REPO_ROOT / "src" / "schedule_ledger_store.py"
    assert ledger_path.is_file(), "src/schedule_ledger_store.py must exist"

    ledger_tree = ast.parse(ledger_path.read_text(encoding="utf-8"))
    imported_modules: set[str] = set()
    called_methods: set[str] = set()
    for node in ast.walk(ledger_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            called_methods.add(node.func.attr)

    for mod in imported_modules:
        for forbidden in _FORBIDDEN_LEDGER_IMPORT_PREFIXES:
            assert not mod.startswith(forbidden), (
                f"Forbidden reverse/upper-layer import {mod!r} in src/schedule_ledger_store.py"
            )
    assert "commit" not in called_methods, (
        "src/schedule_ledger_store.py must never call .commit() on a caller-owned session"
    )
    assert "rollback" not in called_methods, (
        "src/schedule_ledger_store.py must never call .rollback() on a caller-owned session"
    )

    expected_imports = {"load_schedule_and_attendance_in_session"}
    for store_rel in ("src/ranking_store.py", "src/performance_store.py"):
        store_tree = ast.parse((_REPO_ROOT / store_rel).read_text(encoding="utf-8"))
        defined_funcs = {
            node.name
            for node in ast.walk(store_tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        duplicates = defined_funcs & _FORBIDDEN_DUPLICATE_DECODERS
        assert not duplicates, (
            f"Duplicate decoder(s) remain in {store_rel}: {duplicates}"
        )

        imported_from_ledger: set[str] = set()
        imported_from_db: set[str] = set()
        for node in ast.walk(store_tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "src.schedule_ledger_store"
            ):
                imported_from_ledger.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module == "src.database":
                imported_from_db.update(alias.name for alias in node.names)
        assert expected_imports.issubset(imported_from_ledger), (
            f"{store_rel} must import {expected_imports} from src.schedule_ledger_store"
        )
        direct_schedule_orms = imported_from_db & _FORBIDDEN_DIRECT_SCHEDULE_ORMS
        assert not direct_schedule_orms, (
            f"{store_rel} must delegate schedule queries to schedule_ledger_store "
            f"instead of importing {direct_schedule_orms}"
        )
        if store_rel == "src/ranking_store.py":
            direct_att_orms = imported_from_db & _FORBIDDEN_DIRECT_ATTENDANCE_ORMS
            assert not direct_att_orms, (
                f"{store_rel} must delegate attendance ledger queries to "
                f"load_schedule_and_attendance_in_session instead of importing {direct_att_orms}"
            )
        else:
            bundle_fn = next(
                (
                    node
                    for node in ast.walk(store_tree)
                    if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == "load_performance_data_bundle_in_session"
                ),
                None,
            )
            assert bundle_fn is not None
            bundle_names = {
                n.id for n in ast.walk(bundle_fn) if isinstance(n, ast.Name)
            }
            direct_bundle_orms = bundle_names & _FORBIDDEN_DIRECT_ATTENDANCE_ORMS
            assert not direct_bundle_orms, (
                "load_performance_data_bundle_in_session must delegate attendance ledger "
                f"queries to load_schedule_and_attendance_in_session: {direct_bundle_orms}"
            )


@pytest.mark.asyncio
async def test_invalid_week_start_and_corrupt_meta_json_log_safe_diagnostics(
    async_db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R07: Malformed week1_start & JSON payloads emit safe warnings with zero PII/payload leakage."""
    factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    canaries = (
        "CANARY_WEEK_SECRET",
        "CANARY_NOTES_SECRET",
        "CANARY_ARCHIVE_SECRET",
        "CANARY_JSON_SECRET",
        "CANARY_LIST_SECRET",
        "not-a-date",
        "2026-12-99",
        "Alex",
        "Blair",
    )

    async with factory() as seed_db:
        seed_db.add_all(
            [
                DriverProfileORM(
                    name="Alex",
                    shift_type="Morning",
                    min_wkly=3,
                    max_wkly=5,
                    hard_min_wkly=2,
                ),
                DriverProfileORM(
                    name="Blair",
                    shift_type="Afternoon",
                    min_wkly=3,
                    max_wkly=5,
                    hard_min_wkly=2,
                ),
                CycleDateConfigORM(
                    id=1, week1_start=_START_DATE, cycle_length_days=_LOOKBACK_DAYS
                ),
                ActiveScheduleMetadataORM(
                    id=STACKED_BLOCKS_META_ID,
                    status="STACKED_BLOCKS (3)",
                    grid_lookup_serialized={
                        PAYLOAD_JSON_KEY: json.dumps(
                            {
                                "blocks": [
                                    {
                                        "cycle_dates": {"week1_start": "2026-12-15"},
                                        "grid_lookup_serialized": {
                                            "0|V1|Morning": "Alex",
                                        },
                                    },
                                    {
                                        "cycle_dates": {
                                            "week1_start": "not-a-date CANARY_WEEK_SECRET"
                                        },
                                        "notes": "CANARY_NOTES_SECRET",
                                        "grid_lookup_serialized": {
                                            "0|V2|Morning": "Alex",
                                        },
                                    },
                                    {
                                        "notes": "CANARY_NOTES_SECRET",
                                        "grid_lookup_serialized": {
                                            "0|V3|Morning": "Alex",
                                        },
                                    },
                                ]
                            }
                        )
                    },
                    driver_lookup_serialized={},
                ),
                ActiveScheduleMetadataORM(
                    id=ARCHIVE_SNAPSHOTS_META_ID,
                    status="ARCHIVE_SNAPSHOTS",
                    grid_lookup_serialized={
                        PAYLOAD_JSON_KEY: json.dumps(
                            {
                                "snapshots": {
                                    "rec-valid": {
                                        "cycle_dates": {"week1_start": "2026-12-16"},
                                        "grid_lookup_serialized": {
                                            "0|V2|Afternoon": "Blair",
                                        },
                                    },
                                    "rec-bad": {
                                        "cycle_dates": {
                                            "week1_start": "2026-12-99 CANARY_ARCHIVE_SECRET"
                                        },
                                        "grid_lookup_serialized": {
                                            "0|V2|Afternoon": "Blair",
                                        },
                                    },
                                }
                            }
                        )
                    },
                    driver_lookup_serialized={},
                ),
            ]
        )
        await seed_db.commit()

    # Exercise BOTH DB readers and assert identical retained good counts + safe WARNING diagnostics
    async with factory() as read_db:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
            rank_summaries = await load_db_attendance_summaries(
                read_db,
                lookback_days=_LOOKBACK_DAYS,
                as_of_date=_END_DATE,
                auth_context=_MGR,
            )
        rank_msgs = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
            bundle = await load_performance_data_bundle_in_session(
                read_db,
                window=_WINDOW,
                auth_context=_MGR,
                as_of_date=_END_DATE,
                include_previous_window=False,
                include_coaching_and_reviews=False,
                seed_defaults=False,
            )
        perf_msgs = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]

    assert rank_summaries["Alex"].total_scheduled_shifts == 1
    assert rank_summaries["Blair"].total_scheduled_shifts == 1
    assert bundle.scheduled_counts_by_driver == {
        "scheduler:alex": 1,
        "scheduler:blair": 1,
    }

    # Both readers emitted identical 3 invalid_week_start warnings (2 stacked + 1 archive)
    for msgs in (rank_msgs, perf_msgs):
        assert len(msgs) == 3
        assert all("event=invalid_week_start" in m for m in msgs)
        assert all("source_table=active_schedule_metadata" in m for m in msgs)
        assert any("record_id=id=3:block[1]" in m for m in msgs)
        assert any("record_id=id=3:block[2]" in m for m in msgs)
        assert any("record_id=id=4:rec-bad" in m for m in msgs)
        for m in msgs:
            for canary in canaries:
                assert canary not in m

    # Corrupt JSON string + non-dict JSON in active_schedule_metadata emit safe warnings
    for raw_payload in (
        "{broken CANARY_JSON_SECRET",
        '["CANARY_LIST_SECRET"]',
    ):
        async with factory() as mut_db:
            row = await mut_db.get(ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID)
            assert row is not None
            row.grid_lookup_serialized = {PAYLOAD_JSON_KEY: raw_payload}
            await mut_db.commit()

        async with factory() as read_db:
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
                await load_db_attendance_summaries(
                    read_db,
                    lookback_days=_LOOKBACK_DAYS,
                    as_of_date=_END_DATE,
                    auth_context=_MGR,
                )
            r_json_msgs = [
                r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
            ]

            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
                await load_performance_data_bundle_in_session(
                    read_db,
                    window=_WINDOW,
                    auth_context=_MGR,
                    as_of_date=_END_DATE,
                    include_previous_window=False,
                    include_coaching_and_reviews=False,
                    seed_defaults=False,
                )
            p_json_msgs = [
                r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
            ]

        for msgs in (r_json_msgs, p_json_msgs):
            json_warns = [m for m in msgs if "event=invalid_meta_json_payload" in m]
            assert len(json_warns) == 1
            assert "source_table=active_schedule_metadata" in json_warns[0]
            assert "record_id=3" in json_warns[0]
            for canary in canaries:
                assert canary not in json_warns[0]


def test_shared_schedule_decoders_preserve_grid_callout_detail_and_skip_counts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R07: Direct contract test for `src/schedule_ledger_store.py` decoders & diagnostics."""
    scheduled_slots: dict[tuple[str, str, str], str] = {}
    grid_callout_slots: dict[tuple[str, str, str], GridCallOutSlot] = {}
    diagnostics: dict[str, int] = {}

    # Direct grid ingestion preserves vehicle + raw shift detail for grid-only call-outs
    ingest_serialized_grid_slots(
        {
            "0|V1|Morning": "Alex",
            "1|V2|Morning Shift": _format_called_out_cell("Alex"),
            "2|V3|Afternoon": "OPEN (Unfilled)",
            "-1|V1|Morning": "Blair",
            "bad-key": "Casey",
        },
        date(2026, 12, 9),
        start_date=_START_DATE,
        end_date=_END_DATE,
        scheduled_slots=scheduled_slots,
        grid_callout_slots=grid_callout_slots,
    )
    assert scheduled_slots == {
        ("2026-12-09", "alex", "Morning"): "Alex",
        ("2026-12-10", "alex", "Morning"): "Alex",
    }
    assert grid_callout_slots == {
        ("2026-12-10", "alex", "Morning"): GridCallOutSlot(
            driver_name="Alex",
            vehicle_id="V2",
            raw_shift="Morning Shift",
        )
    }

    # Malformed block week1_start + unsafe record_id with PII is redacted safely
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
        skipped = ingest_serialized_block_dict(
            {
                "cycle_dates": {"week1_start": "bad-date CANARY_RAW_VAL"},
                "grid_lookup_serialized": {"0|V1|Morning": "Blair"},
            },
            start_date=_START_DATE,
            end_date=_END_DATE,
            scheduled_slots=scheduled_slots,
            grid_callout_slots=grid_callout_slots,
            source_table="active_schedule_metadata",
            record_id="Alex Private Note <PII>",
            diagnostic_counts=diagnostics,
        )
    assert skipped == 1
    assert diagnostics == {"invalid_week_start": 1}
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "event=invalid_week_start" in msg
    assert "source_table=active_schedule_metadata" in msg
    assert "record_id=redacted_id" in msg
    assert "CANARY_RAW_VAL" not in msg
    assert "Alex" not in msg
    assert "Private" not in msg

    # Corrupt JSON payload increments diagnostic skip count without leaking raw payload
    bad_meta = ActiveScheduleMetadataORM(
        id=STACKED_BLOCKS_META_ID,
        status="CORRUPT",
        grid_lookup_serialized={PAYLOAD_JSON_KEY: "{not-json CANARY_BAD_JSON"},
        driver_lookup_serialized={},
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
        decoded = decode_meta_json_payload(bad_meta, diagnostic_counts=diagnostics)
    assert decoded is None
    assert diagnostics["invalid_meta_json_payload"] == 1
    assert len(caplog.records) == 1
    assert "CANARY_BAD_JSON" not in caplog.records[0].getMessage()


# ==============================================================================
# R08: SHARED SAME-SESSION SLOT LOADER, ZERO STATS SQL & ASSIGNMENT DATE WARNINGS
# ==============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("denied_ctx", [None, _UNAUTH, _DRV_NO_PIN, _DRV_PIN])
async def test_load_schedule_slots_in_session_fails_closed_before_sql(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
    denied_ctx: AuthContext | None,
) -> None:
    """R08: Both `load_schedule_slots_in_session` and `_load_db_attendance_summaries` deny non-managers BEFORE any SQL."""
    factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    executed_sql: list[str] = []

    def _capture_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        executed_sql.append(statement)

    # Even with an ambient Manager session in st.session_state, None/non-manager MUST fail closed.
    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _capture_sql)
    try:
        with (
            patch.object(st, "session_state", fake_session_state),
            patch.dict(
                os.environ,
                {
                    "DESIGNATED_MANAGER_EMAILS": "fleet.manager@example.com",
                    "MANAGER_PIN": "909090",
                },
                clear=False,
            ),
        ):
            async with factory() as db:
                executed_sql.clear()
                with pytest.raises(AuthorizationError):
                    await load_schedule_slots_in_session(
                        db,
                        start_date=_START_DATE,
                        end_date=_END_DATE,
                        auth_context=denied_ctx,
                    )
                assert executed_sql == [], (
                    f"load_schedule_slots_in_session ran SQL on denied auth: {executed_sql}"
                )

                executed_sql.clear()
                with pytest.raises(AuthorizationError):
                    await _load_db_attendance_summaries(
                        db,
                        lookback_days=_LOOKBACK_DAYS,
                        as_of_date=_END_DATE,
                        auth_context=denied_ctx,
                    )
                assert executed_sql == [], (
                    f"_load_db_attendance_summaries ran SQL on denied auth: {executed_sql}"
                )
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _capture_sql)


@pytest.mark.asyncio
async def test_both_stores_share_slot_loader_with_zero_historical_driver_stats_queries(
    async_db_engine: AsyncEngine,
) -> None:
    """R08: Both stores share one same-session slot read with ZERO `historical_driver_stats` SQL."""
    factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    async with factory() as seed_db:
        await _seed_five_source_db(seed_db)
        # Seed HistoricalDriverStatORM rows on BOTH archived-overlap and fallback records so
        # any unguarded selectinload on `driver_stat_rows` would fire `historical_driver_stats` SQL.
        seed_db.add_all(
            [
                HistoricalDriverStatORM(
                    record_id="rec-1",
                    driver_name="Alex",
                    shifts_worked=6,
                    target_shifts=8,
                ),
                HistoricalDriverStatORM(
                    record_id="rec-2",
                    driver_name="Alex",
                    shifts_worked=7,
                    target_shifts=8,
                ),
                HistoricalDriverStatORM(
                    record_id="rec-3",
                    driver_name="Blair",
                    shifts_worked=5,
                    target_shifts=8,
                ),
            ]
        )
        await seed_db.commit()

    executed_sql: list[str] = []

    def _capture_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        executed_sql.append(statement)

    def _assert_zero_stats_and_single_schedule_read(label: str) -> None:
        lowered = [stmt.lower() for stmt in executed_sql]
        stats_queries = [s for s in lowered if "historical_driver_stats" in s]
        assert not stats_queries, (
            f"{label} unexpectedly queried historical_driver_stats: {stats_queries}"
        )
        for table_name in (
            "assignment_records",
            "active_schedule_metadata",
            "historical_cycle_records",
        ):
            table_queries = [s for s in lowered if f"from {table_name}" in s]
            assert len(table_queries) == 1, (
                f"{label} expected exactly 1 read from {table_name}, got {len(table_queries)}: "
                f"{table_queries}"
            )

    drivers = [
        _make_driver("Alex", "Morning"),
        _make_driver("Blair", "Afternoon"),
        _make_driver("Casey", "Morning"),
    ]

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _capture_sql)
    try:
        # 1. Ranking store path
        async with factory() as rank_db:
            executed_sql.clear()
            rank_summaries = await load_db_attendance_summaries(
                rank_db,
                lookback_days=_LOOKBACK_DAYS,
                as_of_date=_END_DATE,
                auth_context=_MGR,
            )
            _assert_zero_stats_and_single_schedule_read("ranking_store")
            assert rank_summaries["alex"].total_scheduled_shifts == 14
            assert rank_summaries["Blair"].total_scheduled_shifts == 6
            assert rank_summaries["Casey"].total_scheduled_shifts == 4

        # 2. Performance store bundle path
        async with factory() as perf_db:
            executed_sql.clear()
            bundle = await load_performance_data_bundle_in_session(
                perf_db,
                window=_WINDOW,
                auth_context=_MGR,
                as_of_date=_END_DATE,
                include_previous_window=False,
                include_coaching_and_reviews=False,
                seed_defaults=False,
            )
            _assert_zero_stats_and_single_schedule_read("performance_store.bundle")
            assert bundle.scheduled_counts_by_driver == {
                "scheduler:alex": 14,
                "scheduler:blair": 6,
                "scheduler:casey": 4,
            }

        # 3. Performance store scorecard ranking inputs path
        async with factory() as sc_db:
            executed_sql.clear()
            _pol, sc_inputs = await load_scorecard_ranking_inputs_in_session(
                sc_db,
                drivers=drivers,
                auth_context=_MGR,
                as_of_date=_END_DATE,
                lookback_days=_LOOKBACK_DAYS,
                tardy_weight_override=_TARDY_WEIGHT,
            )
            _assert_zero_stats_and_single_schedule_read(
                "performance_store.scorecard_ranking_inputs"
            )
            assert sc_inputs["Alex"].on_time_pct.raw_n == 14

        # 4. Direct shared loader contract: first-seen labels, grid call-out detail & archive precedence
        async with factory() as direct_db:
            executed_sql.clear()
            snap = await load_schedule_slots_in_session(
                direct_db,
                start_date=_START_DATE,
                end_date=_END_DATE,
                auth_context=_MGR,
            )
            _assert_zero_stats_and_single_schedule_read(
                "schedule_ledger_store.load_schedule_slots_in_session"
            )
            assert snap.ingested_archive_record_ids == frozenset({"rec-1"})
            assert snap.scheduled_slots[("2026-12-09", "alex", "Morning")] == "alex"
            assert snap.grid_callout_slots[
                ("2026-12-12", "alex", "Morning")
            ] == GridCallOutSlot(
                driver_name="Alex",
                vehicle_id="V1",
                raw_shift="Morning",
            )
            # Sentinels from rec-1 in HistoricalCycleRecordORM must NOT leak in
            assert ("2026-12-18", "alex", "Afternoon") not in snap.scheduled_slots
            assert ("2026-12-17", "casey", "Afternoon") not in snap.scheduled_slots
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _capture_sql)


@pytest.mark.asyncio
async def test_malformed_assignment_calendar_date_in_range_emits_safe_warning_and_retains_valid_rows(
    async_db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R08: In-range malformed `AssignmentRecordORM.calendar_date` logs safe warning without PII."""
    factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    canaries = (
        "2026-12-1X",
        "CanarySecretDriver",
        "CanaryDayLabel",
        "Alex",
    )

    async with factory() as seed_db:
        seed_db.add_all(
            [
                VehicleSpecORM(vehicle_id="V1", status="Active", shifts_per_day=2),
                DriverProfileORM(
                    name="Alex",
                    shift_type="Morning",
                    min_wkly=3,
                    max_wkly=5,
                    hard_min_wkly=2,
                ),
                CycleDateConfigORM(
                    id=1, week1_start=_START_DATE, cycle_length_days=_LOOKBACK_DAYS
                ),
            ]
        )
        await seed_db.flush()

        good_start = AssignmentRecordORM(
            day_idx=0,
            week_num=1,
            day_label="Wed 9th",
            calendar_date="2026-12-09",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
        )
        # Lexicographically in ["2026-12-09", "2026-12-22"] so SQL returns it to Python!
        bad_in_range = AssignmentRecordORM(
            day_idx=5,
            week_num=1,
            day_label="CanaryDayLabel",
            calendar_date="2026-12-1X",
            vehicle="V1",
            shift="Morning",
            driver="CanarySecretDriver",
        )
        good_end = AssignmentRecordORM(
            day_idx=13,
            week_num=2,
            day_label="Tue 22nd",
            calendar_date="2026-12-22",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
        )
        seed_db.add_all([good_start, bad_in_range, good_end])
        await seed_db.commit()
        bad_row_id = int(bad_in_range.id)

    async with factory() as read_db:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
            rank_summaries = await load_db_attendance_summaries(
                read_db,
                lookback_days=_LOOKBACK_DAYS,
                as_of_date=_END_DATE,
                auth_context=_MGR,
            )
        rank_warns = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
            bundle = await load_performance_data_bundle_in_session(
                read_db,
                window=_WINDOW,
                auth_context=_MGR,
                as_of_date=_END_DATE,
                include_previous_window=False,
                include_coaching_and_reviews=False,
                seed_defaults=False,
            )
        perf_warns = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]

    # Valid rows retained; malformed row skipped cleanly
    assert list(rank_summaries.keys()) == ["Alex"]
    assert rank_summaries["Alex"].total_scheduled_shifts == 2
    assert bundle.scheduled_counts_by_driver == {"scheduler:alex": 2}

    # Both consumers emitted the exact safe diagnostic warning without raw values or PII
    for warns in (rank_warns, perf_warns):
        assert len(warns) == 1
        msg = warns[0]
        assert "event=invalid_assignment_date" in msg
        assert "source_table=assignment_records" in msg
        assert f"record_id={bad_row_id}" in msg
        for canary in canaries:
            assert canary not in msg

    # Direct shared loader also reports structured diagnostic_counts
    async with factory() as direct_db:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
            snap = await load_schedule_slots_in_session(
                direct_db,
                start_date=_START_DATE,
                end_date=_END_DATE,
                auth_context=_MGR,
            )
        assert snap.diagnostic_counts == {"invalid_assignment_date": 1}
        assert len(caplog.records) == 1
        for canary in canaries:
            assert canary not in caplog.records[0].getMessage()


# ==============================================================================
# R09: UNIFIED ATTENDANCE LEDGER RESOLUTION & MALFORMED DATE DIAGNOSTICS
# ==============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("denied_ctx", [None, _UNAUTH, _DRV_NO_PIN, _DRV_PIN])
async def test_load_schedule_and_attendance_in_session_fails_closed_before_sql(
    async_db_engine: AsyncEngine,
    fake_session_state: AttrDict,
    denied_ctx: AuthContext | None,
) -> None:
    """R09: `load_schedule_and_attendance_in_session` rejects non-managers BEFORE any SQL."""
    factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    executed_sql: list[str] = []

    def _capture_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        executed_sql.append(statement)

    fake_session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _capture_sql)
    try:
        with (
            patch.object(st, "session_state", fake_session_state),
            patch.dict(
                os.environ,
                {
                    "DESIGNATED_MANAGER_EMAILS": "fleet.manager@example.com",
                    "MANAGER_PIN": "909090",
                },
                clear=False,
            ),
        ):
            async with factory() as db:
                executed_sql.clear()
                with pytest.raises(AuthorizationError):
                    await load_schedule_and_attendance_in_session(
                        db,
                        start_date=_START_DATE,
                        end_date=_END_DATE,
                        auth_context=denied_ctx,
                    )
                assert executed_sql == [], (
                    f"load_schedule_and_attendance_in_session ran SQL on denied auth: {executed_sql}"
                )
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _capture_sql)


@pytest.mark.asyncio
async def test_load_schedule_and_attendance_resolves_tie_breaks_overrides_vacated_and_boundaries_once(
    async_db_engine: AsyncEngine,
) -> None:
    """R09: One shared loader resolves call-outs & tardies once with timing metadata & single-read SQL."""
    factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    co_start_utc = datetime(2026, 12, 13, 14, 0, tzinfo=UTC)
    co_cancel_utc = datetime(2026, 12, 13, 13, 15, tzinfo=UTC)
    td_start_utc = datetime(2026, 12, 9, 14, 0, tzinfo=UTC)
    td_arrival_utc = datetime(2026, 12, 9, 14, 12, tzinfo=UTC)

    async with factory() as seed_db:
        seeded_ids = await _seed_five_source_db(seed_db)
        # Attach explicit UTC timing timestamps on winning rows to verify full metadata fidelity.
        co_vac = await seed_db.get(CallOutRecordORM, seeded_ids["co_vacated_alex_id"])
        assert co_vac is not None
        co_vac.scheduled_start_time = co_start_utc
        co_vac.cancelled_at = co_cancel_utc
        co_vac.notes = "Vacated timing proof"

        td_row = await seed_db.get(
            TardinessRecordORM, seeded_ids["td_alex_newer_ts_lower_id"]
        )
        assert td_row is not None
        td_row.scheduled_start_time = td_start_utc
        td_row.actual_arrival_time = td_arrival_utc
        td_row.notes = "Tardy timing proof"
        await seed_db.commit()

    executed_sql: list[str] = []

    def _capture_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        executed_sql.append(statement)

    def _assert_single_ledger_reads(label: str) -> None:
        lowered = [s.lower() for s in executed_sql]
        assert not [s for s in lowered if "historical_driver_stats" in s], label
        for table_name in (
            "assignment_records",
            "active_schedule_metadata",
            "historical_cycle_records",
            "call_out_records",
            "tardiness_records",
        ):
            hits = [s for s in lowered if f"from {table_name}" in s]
            assert len(hits) == 1, (
                f"{label}: expected 1 read from {table_name}, got {len(hits)}"
            )

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _capture_sql)
    try:
        async with factory() as direct_db:
            executed_sql.clear()
            ledger = await load_schedule_and_attendance_in_session(
                direct_db,
                start_date=_START_DATE,
                end_date=_END_DATE,
                auth_context=_MGR,
            )
            _assert_single_ledger_reads(
                "direct.load_schedule_and_attendance_in_session"
            )

        async with factory() as rank_db:
            executed_sql.clear()
            rank_sums = await load_db_attendance_summaries(
                rank_db,
                lookback_days=_LOOKBACK_DAYS,
                as_of_date=_END_DATE,
                auth_context=_MGR,
            )
            _assert_single_ledger_reads("ranking_store.load_db_attendance_summaries")

        async with factory() as perf_db:
            executed_sql.clear()
            bundle = await load_performance_data_bundle_in_session(
                perf_db,
                window=_WINDOW,
                auth_context=_MGR,
                as_of_date=_END_DATE,
                include_previous_window=False,
                include_coaching_and_reviews=False,
                seed_defaults=False,
            )
            _assert_single_ledger_reads("performance_store.bundle")
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _capture_sql)

    # Pin exact resolved events in the shared ledger snapshot:
    # - Vacated call-out attributed to Alex in scheduled_slots & full timing metadata preserved
    assert ("2026-12-13", "alex", "Morning") in ledger.scheduled_slots
    vac_ev = ledger.callout_events_by_slot[("2026-12-13", "alex", "Morning")]
    assert vac_ev.record_id == seeded_ids["co_vacated_alex_id"]
    assert vac_ev.is_excused is False
    assert vac_ev.scheduled_start_utc == co_start_utc
    assert vac_ev.cancelled_at_utc == co_cancel_utc
    assert vac_ev.notice_minutes == 45
    assert vac_ev.notes == "Vacated timing proof"

    # - Grid-only call-out preserved with vehicle & shift detail (record_id=None)
    grid_ev = ledger.callout_events_by_slot[("2026-12-12", "alex", "Morning")]
    assert grid_ev.record_id is None
    assert grid_ev.is_excused is False
    assert grid_ev.scheduled_vehicle_id == "V1"
    assert grid_ev.scheduled_shift_key == "Morning"

    # - Excused DB override replaces grid-only call-out on Dec 14 AM
    override_ev = ledger.callout_events_by_slot[("2026-12-14", "alex", "Morning")]
    assert override_ev.record_id == seeded_ids["co_override_grid_excused_id"]
    assert override_ev.is_excused is True

    # - Latest (created_at, id) tie-breaks & timing metadata preserved
    newer_co = ledger.callout_events_by_slot[("2026-12-18", "alex", "Morning")]
    assert newer_co.record_id == seeded_ids["co_newer_ts_lower_id"]
    assert newer_co.is_excused is True

    tie_co = ledger.callout_events_by_slot[("2026-12-21", "alex", "Morning")]
    assert tie_co.record_id == seeded_ids["co_same_ts_higher_id"]
    assert tie_co.is_excused is False

    newer_td = ledger.tardiness_events_by_slot[("2026-12-10", "alex", "Afternoon")]
    assert newer_td.record_id == seeded_ids["td_alex_newer_ts_lower_id"]
    assert newer_td.is_excused is True
    assert newer_td.minutes_late == 5
    assert newer_td.scheduled_start_utc == td_start_utc
    assert newer_td.actual_arrival_utc == td_arrival_utc
    assert newer_td.notes == "Tardy timing proof"

    tie_td = ledger.tardiness_events_by_slot[("2026-12-15", "blair", "Afternoon")]
    assert tie_td.record_id == seeded_ids["td_blair_same_ts_higher_id"]
    assert tie_td.is_excused is True
    assert tie_td.minutes_late == 0

    # - Inclusive endpoints included; just-outside rows (Dec 08, Dec 23) excluded
    assert ("2026-12-09", "alex", "Morning") in ledger.tardiness_events_by_slot
    assert ("2026-12-22", "blair", "Afternoon") in ledger.callout_events_by_slot
    assert all(
        _START_DATE <= ev.shift_date <= _END_DATE
        for ev in (
            *ledger.callout_events_by_slot.values(),
            *ledger.tardiness_events_by_slot.values(),
        )
    )

    # - Both consumers agree on projected counts & performance_store preserves timing fields
    assert rank_sums["alex"].total_scheduled_shifts == 14
    assert bundle.scheduled_counts_by_driver["scheduler:alex"] == 14
    perf_vac = next(
        ev
        for ev in bundle.attendance_events
        if ev.event_kind == "callout"
        and ev.record_id == seeded_ids["co_vacated_alex_id"]
    )
    assert perf_vac.scheduled_start_utc == co_start_utc
    assert perf_vac.cancelled_at_utc == co_cancel_utc
    perf_td = next(
        ev
        for ev in bundle.attendance_events
        if ev.event_kind == "tardiness"
        and ev.record_id == seeded_ids["td_alex_newer_ts_lower_id"]
    )
    assert perf_td.scheduled_start_utc == td_start_utc
    assert perf_td.actual_arrival_utc == td_arrival_utc


@pytest.mark.asyncio
async def test_malformed_callout_and_tardiness_dates_in_range_emit_safe_warnings_and_retain_valid_rows(
    async_db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R09: In-range malformed call-out (`2026-12-1X`) & tardiness (`2026-12-1Y`) emit PII-free warnings."""
    factory = async_sessionmaker(
        bind=async_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    canaries = (
        "2026-12-1X",
        "2026-12-1Y",
        "CanaryCalloutDriver",
        "CanaryTardyDriver",
        "CanaryCalloutNoteSecret",
        "CanaryTardyNoteSecret",
        "Alex",
    )

    async with factory() as seed_db:
        seed_db.add_all(
            [
                VehicleSpecORM(vehicle_id="V1", status="Active", shifts_per_day=2),
                DriverProfileORM(
                    name="Alex",
                    shift_type="Morning",
                    min_wkly=3,
                    max_wkly=5,
                    hard_min_wkly=2,
                ),
                CycleDateConfigORM(
                    id=1, week1_start=_START_DATE, cycle_length_days=_LOOKBACK_DAYS
                ),
            ]
        )
        await seed_db.flush()

        seed_db.add_all(
            [
                AssignmentRecordORM(
                    day_idx=0,
                    week_num=1,
                    day_label="Wed 9th",
                    calendar_date="2026-12-09",
                    vehicle="V1",
                    shift="Morning",
                    driver="Alex",
                ),
                AssignmentRecordORM(
                    day_idx=13,
                    week_num=2,
                    day_label="Tue 22nd",
                    calendar_date="2026-12-22",
                    vehicle="V1",
                    shift="Morning",
                    driver="Alex",
                ),
            ]
        )
        good_co = CallOutRecordORM(
            week_of="2026-12-09",
            day_idx=0,
            day_label="Wed 9th",
            calendar_date="2026-12-09",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            vacated_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            created_at=datetime(2026, 12, 9, 10, 0, tzinfo=UTC),
        )
        bad_co = CallOutRecordORM(
            week_of="2026-12-09",
            day_idx=5,
            day_label="Mon 14th",
            calendar_date="2026-12-1X",
            vehicle="V1",
            shift="Morning",
            driver="CanaryCalloutDriver",
            vacated_to_open=False,
            is_excused=False,
            incident_category="unexcused_callout",
            notes="CanaryCalloutNoteSecret",
            created_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
        )
        good_td = TardinessRecordORM(
            week_of="2026-12-09",
            day_idx=13,
            day_label="Tue 22nd",
            calendar_date="2026-12-22",
            vehicle="V1",
            shift="Morning",
            driver="Alex",
            is_excused=False,
            incident_category="unexcused_tardy",
            minutes_late=11,
            created_at=datetime(2026, 12, 22, 14, 11, tzinfo=UTC),
        )
        bad_td = TardinessRecordORM(
            week_of="2026-12-09",
            day_idx=6,
            day_label="Tue 15th",
            calendar_date="2026-12-1Y",
            vehicle="V1",
            shift="Morning",
            driver="CanaryTardyDriver",
            is_excused=False,
            incident_category="unexcused_tardy",
            minutes_late=9,
            notes="CanaryTardyNoteSecret",
            created_at=datetime(2026, 12, 15, 14, 9, tzinfo=UTC),
        )
        seed_db.add_all([good_co, bad_co, good_td, bad_td])
        await seed_db.commit()
        bad_co_id = int(bad_co.id)
        bad_td_id = int(bad_td.id)

    async with factory() as read_db:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
            rank_summaries = await load_db_attendance_summaries(
                read_db,
                lookback_days=_LOOKBACK_DAYS,
                as_of_date=_END_DATE,
                auth_context=_MGR,
            )
        rank_warns = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
            bundle = await load_performance_data_bundle_in_session(
                read_db,
                window=_WINDOW,
                auth_context=_MGR,
                as_of_date=_END_DATE,
                include_previous_window=False,
                include_coaching_and_reviews=False,
                seed_defaults=False,
            )
        perf_warns = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]

    # Valid rows retained; malformed rows skipped cleanly in both consumers
    assert list(rank_summaries.keys()) == ["Alex"]
    assert rank_summaries["Alex"].total_scheduled_shifts == 2
    assert rank_summaries["Alex"].unexcused_callouts == 1
    assert rank_summaries["Alex"].unexcused_tardies == 1
    assert bundle.scheduled_counts_by_driver == {"scheduler:alex": 2}
    assert len(bundle.attendance_events) == 2

    # Both consumers emitted the exact 2 safe structured warnings without PII or raw values
    for warns in (rank_warns, perf_warns):
        assert len(warns) == 2
        assert any(
            "event=invalid_callout_date" in m
            and "source_table=call_out_records" in m
            and f"record_id={bad_co_id}" in m
            for m in warns
        ), warns
        assert any(
            "event=invalid_tardiness_date" in m
            and "source_table=tardiness_records" in m
            and f"record_id={bad_td_id}" in m
            for m in warns
        ), warns
        for msg in warns:
            for canary in canaries:
                assert canary not in msg

    # Direct shared loader + parse_iso_ledger_date contract check
    async with factory() as direct_db:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
            ledger = await load_schedule_and_attendance_in_session(
                direct_db,
                start_date=_START_DATE,
                end_date=_END_DATE,
                auth_context=_MGR,
            )
        assert ledger.diagnostic_counts == {
            "invalid_callout_date": 1,
            "invalid_tardiness_date": 1,
        }
        assert len(caplog.records) == 2
        for rec in caplog.records:
            for canary in canaries:
                assert canary not in rec.getMessage()

    # Reusable date parser directly validates ISO prefix and logs safe diagnostics on bad input
    diag: dict[str, int] = {}
    assert parse_iso_ledger_date(
        "2026-12-15T08:30:00Z",
        event="invalid_callout_date",
        source_table="call_out_records",
        record_id=99,
        diagnostic_counts=diag,
    ) == date(2026, 12, 15)
    assert diag == {}
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="src.schedule_ledger_store"):
        assert (
            parse_iso_ledger_date(
                "2026-12-1X CANARY_RAW",
                event="invalid_callout_date",
                source_table="call_out_records",
                record_id=101,
                diagnostic_counts=diag,
            )
            is None
        )
        assert (
            parse_iso_ledger_date(
                None,
                event="invalid_tardiness_date",
                source_table="tardiness_records",
                record_id=102,
                diagnostic_counts=diag,
            )
            is None
        )
    assert diag == {"invalid_callout_date": 1, "invalid_tardiness_date": 1}
    assert len(caplog.records) == 2
    assert all("CANARY_RAW" not in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_rem01_d008_lock_seeds_system_constraint_row_on_empty_and_reset_db(
    async_db_engine: AsyncEngine,
) -> None:
    """REM-01: D-008 lock seeds SystemConstraintParamsORM(1) on empty DB and after reset."""
    from sqlalchemy import select

    from src.database import SystemConstraintParamsORM
    from src.history_store import reset_persistent_app_state
    from src.performance_service import create_performance_exception
    from src.ranking_engine import RankingPolicyConfig
    from src.ranking_store import update_ranking_policy

    factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    # Confirm fresh migrated DB starts with zero SystemConstraintParamsORM rows
    async with factory() as db:
        initial = (
            await db.execute(
                select(SystemConstraintParamsORM).where(
                    SystemConstraintParamsORM.id == 1
                )
            )
        ).scalar_one_or_none()
        assert initial is None

    # 1. Performance mutation on empty DB must materialize and lock id=1
    await create_performance_exception(
        driver_identity="scheduler:alex",
        shift_date=date(2026, 12, 15),
        category=PerformanceExceptionCategory.VEHICLE_FAILURE,
        auth_context=_MGR,
        session_factory=factory,
    )
    async with factory() as db:
        row_after_exc = (
            await db.execute(
                select(SystemConstraintParamsORM).where(
                    SystemConstraintParamsORM.id == 1
                )
            )
        ).scalar_one_or_none()
        assert row_after_exc is not None, (
            "create_performance_exception must materialize SystemConstraintParamsORM(1) for D-008 lock"
        )

    # 2. After reset_persistent_app_state() deletes system_constraint_params,
    # ranking mutations must re-materialize and lock id=1 inside the same transaction.
    async with factory() as db:
        await reset_persistent_app_state(session=db, auth_context=_MGR)
        await db.commit()

    async with factory() as db:
        after_reset = (
            await db.execute(
                select(SystemConstraintParamsORM).where(
                    SystemConstraintParamsORM.id == 1
                )
            )
        ).scalar_one_or_none()
        assert after_reset is None

    await update_ranking_policy(
        RankingPolicyConfig(lookback_days=45),
        auth_context=_MGR,
        as_of_date=date(2026, 12, 22),
        session_factory=factory,
    )
    async with factory() as db:
        row_after_policy = (
            await db.execute(
                select(SystemConstraintParamsORM).where(
                    SystemConstraintParamsORM.id == 1
                )
            )
        ).scalar_one_or_none()
        assert row_after_policy is not None, (
            "update_ranking_policy must re-materialize SystemConstraintParamsORM(1) after reset"
        )

    # 3. Direct canonical helper contract + single-definition AST check
    from src.schedule_ledger_store import acquire_d008_system_lock

    async with factory() as db:
        await reset_persistent_app_state(session=db, auth_context=_MGR)
        await acquire_d008_system_lock(db)
        row_in_session = (
            await db.execute(
                select(SystemConstraintParamsORM).where(
                    SystemConstraintParamsORM.id == 1
                )
            )
        ).scalar_one_or_none()
        assert row_in_session is not None
        # Idempotent second call when row already exists
        await acquire_d008_system_lock(db)
        await db.commit()

    for rel_path in ("src/ranking_store.py", "src/performance_service.py"):
        tree = ast.parse((_REPO_ROOT / rel_path).read_text(encoding="utf-8"))
        local_defs = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert "_acquire_d008_system_lock" not in local_defs, (
            f"Duplicate _acquire_d008_system_lock must be removed from {rel_path}"
        )


@pytest.mark.asyncio
async def test_rem01_sqlite_d008_lock_conflict_keeps_session_healthy(
    async_db_engine: AsyncEngine,
) -> None:
    """Medium #1 (REM-01): SQLite concurrent id=1 race must not poison session with PendingRollbackError."""
    from sqlalchemy import select

    from src.database import SystemConstraintParamsORM
    from src.schedule_ledger_store import acquire_d008_system_lock

    factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    # Confirm id=1 is absent initially.
    async with factory() as check_db:
        assert (
            await check_db.execute(
                select(SystemConstraintParamsORM).where(
                    SystemConstraintParamsORM.id == 1
                )
            )
        ).scalar_one_or_none() is None

    # Simulate a concurrent SQLite writer committing id=1 right after session A's
    # initial SELECT finds no row, immediately before session A attempts to materialize id=1.
    async with factory() as sess_a:
        orig_execute = sess_a.execute
        raced = False

        async def _racing_execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal raced
            res = await orig_execute(statement, *args, **kwargs)
            if not raced:
                raced = True
                async with factory() as sess_b:
                    sess_b.add(SystemConstraintParamsORM(id=1))
                    await sess_b.commit()
            return res

        sess_a.execute = _racing_execute  # type: ignore[method-assign]
        try:
            await acquire_d008_system_lock(sess_a)
        finally:
            sess_a.execute = orig_execute  # type: ignore[method-assign]

        assert raced is True

        # Session A must remain completely healthy: subsequent SELECT and writes succeed
        # without raising PendingRollbackError.
        locked_row = (
            await sess_a.execute(
                select(SystemConstraintParamsORM).where(
                    SystemConstraintParamsORM.id == 1
                )
            )
        ).scalar_one()
        assert int(locked_row.id) == 1

        sess_a.add(
            DriverProfileORM(
                name="PostConflictDriver",
                shift_type="Morning",
                min_wkly=3,
                max_wkly=5,
                hard_min_wkly=2,
            )
        )
        await sess_a.flush()
        await sess_a.commit()

    async with factory() as verify_db:
        saved_driver = (
            await verify_db.execute(
                select(DriverProfileORM).where(
                    DriverProfileORM.name == "PostConflictDriver"
                )
            )
        ).scalar_one_or_none()
        assert saved_driver is not None


@pytest.mark.asyncio
async def test_load_all_schedule_slots_in_session_unbounded_grid_callouts_and_rbac(
    async_db_engine: AsyncEngine,
) -> None:
    """Medium #4 helper: `load_all_schedule_slots_in_session` loads unbounded grid call-outs and fails closed."""
    from src.schedule_ledger_store import load_all_schedule_slots_in_session

    factory = async_sessionmaker(
        bind=async_db_engine, class_=AsyncSession, expire_on_commit=False
    )

    async with factory() as seed_db:
        seed_db.add_all(
            [
                DriverProfileORM(
                    name="Alex",
                    shift_type="Morning",
                    min_wkly=3,
                    max_wkly=5,
                    hard_min_wkly=2,
                ),
                CycleDateConfigORM(
                    id=1, week1_start=date(2026, 12, 1), cycle_length_days=14
                ),
                ActiveScheduleMetadataORM(
                    id=PRIMARY_ACTIVE_META_ID,
                    status="OPTIMAL",
                    grid_lookup_serialized={
                        "2|V1|Morning": _format_called_out_cell("Alex"),  # 2026-12-03
                    },
                    driver_lookup_serialized={},
                ),
                ActiveScheduleMetadataORM(
                    id=STACKED_BLOCKS_META_ID,
                    status="STACKED_BLOCKS (1)",
                    grid_lookup_serialized={
                        PAYLOAD_JSON_KEY: json.dumps(
                            {
                                "blocks": [
                                    {
                                        "block_id": "2026-06-01",
                                        "cycle_dates": {
                                            "week1_start": "2026-06-01",
                                            "cycle_length_days": 14,
                                        },
                                        "grid_lookup_serialized": {
                                            "4|V2|Afternoon": _format_called_out_cell(
                                                "Alex"
                                            ),  # 2026-06-05
                                        },
                                    }
                                ]
                            }
                        )
                    },
                    driver_lookup_serialized={},
                ),
                HistoricalCycleRecordORM(
                    record_id="hist-old-2025",
                    cycle_label="2025-02-01 to 2025-02-14",
                    saved_at="2025-02-15 10:00:00",
                    driver_shift_counts={},
                    driver_targets={},
                    grid_lookup_serialized={
                        "1|V3|Morning": _format_called_out_cell("Alex"),  # 2025-02-02
                    },
                    grid_cell_rows=[],
                ),
            ]
        )
        await seed_db.commit()

    # Fail-closed RBAC before any SQL
    executed_sql: list[str] = []

    def _track_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        executed_sql.append(statement)

    event.listen(async_db_engine.sync_engine, "before_cursor_execute", _track_sql)
    try:
        async with factory() as denied_db:
            for denied_ctx in (None, _UNAUTH, _DRV_NO_PIN, _DRV_PIN):
                with pytest.raises(AuthorizationError):
                    await load_all_schedule_slots_in_session(
                        denied_db, auth_context=denied_ctx
                    )
    finally:
        event.remove(async_db_engine.sync_engine, "before_cursor_execute", _track_sql)
    assert executed_sql == []

    # Manager gets all 3 grid-only call-outs across 2025..2026 while windowed helper remains bounded.
    async with factory() as read_db:
        all_snap = await load_all_schedule_slots_in_session(read_db, auth_context=_MGR)
        win_snap = await load_schedule_slots_in_session(
            read_db,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 14),
            auth_context=_MGR,
        )

    assert set(all_snap.grid_callout_slots.keys()) == {
        ("2026-12-03", "alex", "Morning"),
        ("2026-06-05", "alex", "Afternoon"),
        ("2025-02-02", "alex", "Morning"),
    }
    assert set(win_snap.grid_callout_slots.keys()) == {
        ("2026-12-03", "alex", "Morning"),
    }
