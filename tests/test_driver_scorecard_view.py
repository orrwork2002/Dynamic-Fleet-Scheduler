"""Tests for Manager-only Driver Scorecard view (`src/ui/driver_scorecard_view.py`, Row 30a).

Executes against real async SQLite and real `src/performance_service.load_driver_scorecard`
/ `load_hub_overview`, mocking only the Streamlit UI widget boundary.
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any, Self
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.auth import (
    SESSION_MANAGER_EMAIL_KEY,
    AuthContext,
    AuthorizationError,
    logout_manager,
)
from src.database import (
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionORM,
    SamsaraDriverSummaryORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SwapRequest,
    TardinessRecordORM,
    VehicleSpecORM,
)
from src.performance_engine import (
    SPEEDING_BRIDGE_LABEL,
    SPEEDING_EXACT_LABEL,
    SPEEDING_UNAVAILABLE_LABEL,
    compute_covered_row_fingerprint,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    SamsaraShiftRecordDTO,
    SpeedingProvenance,
)
from src.ui import driver_scorecard_view as sc_mod

_PT_TZ = ZoneInfo("America/Los_Angeles")
_TODAY = date(2026, 12, 22)
_MGR = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
_UNAUTH = AuthContext.unauthenticated()
_DRV_NO_PIN = AuthContext.driver(passcode_version=1)
_DRV_PIN = AuthContext.driver(
    passcode_version=1,
    driver_name="Alex",
    driver_pin_verified=True,
    driver_pin_version=1,
)


class _AttrDict(dict[str, Any]):
    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = value


class _DummyCtx:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def _enable_sqlite_fks(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _conn_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@pytest_asyncio.fixture
async def sqlite_env(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    db_file = tmp_path / "driver_scorecard_30a_test.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    engine = create_async_engine(url)
    _enable_sqlite_fks(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    try:
        yield engine, factory
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def _isolated_session(monkeypatch: pytest.MonkeyPatch) -> _AttrDict:
    state = _AttrDict(db_read_error=False)
    monkeypatch.setattr(st, "session_state", state)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")
    monkeypatch.setattr(sc_mod, "run_async", lambda coro: asyncio.run(coro))
    return state


def _install_fake_widgets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    inputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    values = inputs or {}
    recorded: dict[str, Any] = {
        "errors": [],
        "warnings": [],
        "infos": [],
        "captions": [],
        "subheaders": [],
        "markdowns": [],
        "dataframes": [],
        "metrics": [],
        "selectboxes": {},
        "session_keys_written": [],
    }

    monkeypatch.setattr(
        st,
        "subheader",
        lambda msg, **_kw: recorded["subheaders"].append(str(msg)),
    )
    monkeypatch.setattr(
        st, "caption", lambda msg, **_kw: recorded["captions"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "markdown", lambda msg, **_kw: recorded["markdowns"].append(str(msg))
    )
    monkeypatch.setattr(st, "divider", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(st, "container", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec, **_kw: [
            _DummyCtx() for _ in (range(spec) if isinstance(spec, int) else spec)
        ],
    )
    monkeypatch.setattr(
        st, "error", lambda msg, **_kw: recorded["errors"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "warning", lambda msg, **_kw: recorded["warnings"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "info", lambda msg, **_kw: recorded["infos"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "dataframe", lambda df, **_kw: recorded["dataframes"].append(df.copy())
    )
    monkeypatch.setattr(
        st,
        "metric",
        lambda label, value, delta=None, **_kw: recorded["metrics"].append(
            {"label": str(label), "value": str(value), "delta": delta}
        ),
    )

    def _record_key(key: str | None, val: Any) -> None:
        if key:
            st.session_state[key] = val
            recorded["session_keys_written"].append(key)

    def _fake_selectbox(
        label: str, options: list[Any], index: int = 0, **kw: Any
    ) -> Any:
        key = str(kw.get("key") or label)
        opts = list(options)
        if key in values:
            res = values[key]
        elif key in st.session_state and st.session_state[key] in opts:
            res = st.session_state[key]
        else:
            res = opts[index]
        recorded["selectboxes"][key] = {
            "options": opts,
            "selected": res,
            "format_func": kw.get("format_func"),
        }
        _record_key(kw.get("key"), res)
        return res

    def _fake_date_input(label: str, value: date | None = None, **kw: Any) -> date:
        key = str(kw.get("key") or label)
        res = values.get(key, value)
        assert isinstance(res, date)
        _record_key(kw.get("key"), res)
        return res

    monkeypatch.setattr(st, "selectbox", _fake_selectbox)
    monkeypatch.setattr(st, "date_input", _fake_date_input)
    return recorded


def _pt_utc(d: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(d, time(hour, minute), tzinfo=_PT_TZ).astimezone(UTC)


async def _seed_scorecard_fixture(
    factory: async_sessionmaker[AsyncSession],
) -> dict[str, int]:
    """Seeds active drivers (Alex, Blake, Cara, Dana), archived D18, attendance, exceptions, and summaries."""
    async with factory() as db:
        db.add_all(
            [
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
                    hard_min_wkly=2,
                ),
                DriverProfileORM(
                    name="Blake",
                    shift_type="Afternoon",
                    status="Active",
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                ),
                DriverProfileORM(
                    name="Cara",
                    shift_type="Morning",
                    status="Active",
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                ),
                DriverProfileORM(
                    name="Dana",
                    shift_type="Morning",
                    status="Active",
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                ),
                VehicleSpecORM(
                    vehicle_id="101", status="Active", shifts_per_day=2, display_order=0
                ),
                CycleDateConfigORM(
                    id=1,
                    week1_start=date(2026, 12, 13),
                    cycle_length_days=14,
                ),
            ]
        )

        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 10, 24),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["shifts.csv", "drivers.csv"],
            file_sha256_hashes_json={
                "shifts.csv": "sha-30a",
                "drivers.csv": "sha-30a-d",
            },
            content_set_digest="digest_scorecard_30a",
            preview_digest="preview_scorecard_30a",
            inserted_shift_count=9,
            actor="fleet.manager@example.com",
            committed_at=_pt_utc(date(2026, 12, 22), 16, 0),
        )
        db.add(batch)
        await db.flush()

        arch_d18 = PerformanceArchivedDriverORM(
            display_label="D18",
            normalized_label="d18",
            samsara_driver_id="samsara-d18",
            created_by="fleet.manager@example.com",
        )
        db.add(arch_d18)
        await db.flush()

        # Alex: 5 shifts in 14d window (total drive > 24h: 25,200 + 23,400 + 21,600 + 18,000 + 10,800 = 99,000s = 27:30!)
        # - d1 (Dec 14): 7h00m (25,200s), complete duty 8h00m, dep 06:15 (+15m delay)
        # - d2 (Dec 15): 6h30m (23,400s), complete duty 7h30m, dep 06:05 (+5m delay)
        # - d3 (Dec 16): 6h00m (21,600s), INCOMPLETE duty (None, duty_record_incomplete=True), dep 06:10 (+10m delay)
        # - d4 (Dec 17): 5h00m (18,000s), complete duty 6h00m, dep 06:00 (0m delay)
        # - d5 (Dec 18): 3h00m (10,800s), complete duty 4h00m, VEHICLE_FAILURE exception (exclude_from_drive_time=True)
        # Plus 1 prior-period shift (Nov 20, inside prior 14d or prior 60d -> let's put on Dec 2 for prior 14d [Nov 25..Dec 8] AND Oct 10 for prior 60d [Aug 25..Oct 23])
        d1 = date(2026, 12, 14)
        d2 = date(2026, 12, 15)
        d3 = date(2026, 12, 16)
        d4 = date(2026, 12, 17)
        d5 = date(2026, 12, 18)
        d_prev_14 = date(2026, 12, 2)
        d_prev_60 = date(2026, 10, 10)

        alex_s5 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=d5,
            natural_shift_key="alex-d5",
            driving_seconds=10_800,  # 3h00m (<4h)
            break_seconds=900,
            on_duty_seconds=14_400,
            speeding_seconds=60,
            speed_tracked_seconds=10_000,
            on_duty_start_at=_pt_utc(d5, 6, 0),
            first_drive_departure_at=_pt_utc(d5, 6, 10),
            last_drive_return_at=_pt_utc(d5, 9, 30),
            off_duty_at=_pt_utc(d5, 10, 0),
            duty_record_incomplete=False,
            source_import_batch_id=batch.id,
            last_updated_batch_id=batch.id,
        )
        db.add_all(
            [
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=d1,
                    natural_shift_key="alex-d1",
                    driving_seconds=25_200,  # 7h00m (>=7h)
                    break_seconds=1_800,
                    on_duty_seconds=28_800,
                    speeding_seconds=120,
                    speed_tracked_seconds=20_000,
                    on_duty_start_at=_pt_utc(d1, 6, 0),
                    first_drive_departure_at=_pt_utc(d1, 6, 15),
                    last_drive_return_at=_pt_utc(d1, 13, 45),
                    off_duty_at=_pt_utc(d1, 14, 0),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=d2,
                    natural_shift_key="alex-d2",
                    driving_seconds=23_400,  # 6h30m (>=6h30)
                    break_seconds=1_800,
                    on_duty_seconds=27_000,
                    speeding_seconds=80,
                    speed_tracked_seconds=20_000,
                    on_duty_start_at=_pt_utc(d2, 6, 0),
                    first_drive_departure_at=_pt_utc(d2, 6, 5),
                    last_drive_return_at=_pt_utc(d2, 13, 0),
                    off_duty_at=_pt_utc(d2, 13, 30),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=d3,
                    natural_shift_key="alex-d3",
                    driving_seconds=21_600,  # 6h00m (>=6h)
                    break_seconds=1_800,
                    on_duty_seconds=None,
                    speeding_seconds=100,
                    speed_tracked_seconds=20_000,
                    on_duty_start_at=_pt_utc(d3, 6, 0),
                    first_drive_departure_at=_pt_utc(d3, 6, 10),
                    duty_record_incomplete=True,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=d4,
                    natural_shift_key="alex-d4",
                    driving_seconds=18_000,  # 5h00m (<6h)
                    break_seconds=1_200,
                    on_duty_seconds=21_600,
                    speeding_seconds=40,
                    speed_tracked_seconds=10_000,
                    on_duty_start_at=_pt_utc(d4, 6, 0),
                    first_drive_departure_at=_pt_utc(d4, 6, 0),
                    last_drive_return_at=_pt_utc(d4, 11, 30),
                    off_duty_at=_pt_utc(d4, 12, 0),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                alex_s5,
                # Prior period shift for 14-day window (2026-11-25..2026-12-08)
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=d_prev_14,
                    natural_shift_key="alex-prev14",
                    driving_seconds=21_600,
                    break_seconds=1_800,
                    on_duty_seconds=25_200,
                    speeding_seconds=200,
                    speed_tracked_seconds=20_000,
                    on_duty_start_at=_pt_utc(d_prev_14, 6, 0),
                    first_drive_departure_at=_pt_utc(d_prev_14, 6, 10),
                    last_drive_return_at=_pt_utc(d_prev_14, 12, 30),
                    off_duty_at=_pt_utc(d_prev_14, 13, 0),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                # Prior period shift for 60-day window (2026-08-25..2026-10-23)
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=d_prev_60,
                    natural_shift_key="alex-prev60",
                    driving_seconds=19_800,
                    break_seconds=1_800,
                    on_duty_seconds=23_400,
                    speeding_seconds=300,
                    speed_tracked_seconds=20_000,
                    on_duty_start_at=_pt_utc(d_prev_60, 6, 0),
                    first_drive_departure_at=_pt_utc(d_prev_60, 6, 10),
                    last_drive_return_at=_pt_utc(d_prev_60, 12, 0),
                    off_duty_at=_pt_utc(d_prev_60, 12, 30),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                # Blake: Afternoon driver, missing speed-tracked denominator (UNAVAILABLE!)
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:blake",
                    shift_date=d1,
                    natural_shift_key="blake-d1",
                    driving_seconds=23_400,
                    break_seconds=1_800,
                    on_duty_seconds=27_000,
                    speeding_seconds=180,
                    speed_tracked_seconds=None,
                    on_duty_start_at=_pt_utc(d1, 14, 30),
                    first_drive_departure_at=_pt_utc(d1, 14, 45),
                    last_drive_return_at=_pt_utc(d1, 21, 30),
                    off_duty_at=_pt_utc(d1, 22, 0),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                # Cara: Missing speed_tracked_seconds BUT has a VALIDATED CSV 1 bridge!
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:cara",
                    shift_date=d1,
                    natural_shift_key="cara-d1",
                    driving_seconds=23_400,
                    break_seconds=1_800,
                    on_duty_seconds=27_000,
                    speeding_seconds=180,
                    speed_tracked_seconds=None,
                    on_duty_start_at=_pt_utc(d1, 6, 0),
                    first_drive_departure_at=_pt_utc(d1, 6, 10),
                    last_drive_return_at=_pt_utc(d1, 13, 0),
                    off_duty_at=_pt_utc(d1, 13, 30),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                # Archived D18: 2 shifts (one in 14d, one 45d ago)
                SamsaraShiftRecordORM(
                    canonical_driver_key=f"archived:{arch_d18.id}",
                    shift_date=d1,
                    natural_shift_key="d18-d1",
                    driving_seconds=22_200,
                    break_seconds=1_500,
                    on_duty_seconds=25_800,
                    speeding_seconds=90,
                    speed_tracked_seconds=20_000,
                    on_duty_start_at=_pt_utc(d1, 13, 15),
                    first_drive_departure_at=_pt_utc(d1, 13, 25),
                    last_drive_return_at=_pt_utc(d1, 19, 55),
                    off_duty_at=_pt_utc(d1, 20, 25),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key=f"archived:{arch_d18.id}",
                    shift_date=date(2026, 11, 10),
                    natural_shift_key="d18-old45",
                    driving_seconds=21_600,
                    break_seconds=1_500,
                    on_duty_seconds=25_200,
                    speeding_seconds=60,
                    speed_tracked_seconds=20_000,
                    on_duty_start_at=_pt_utc(date(2026, 11, 10), 13, 15),
                    first_drive_departure_at=_pt_utc(date(2026, 11, 10), 13, 25),
                    last_drive_return_at=_pt_utc(date(2026, 11, 10), 19, 45),
                    off_duty_at=_pt_utc(date(2026, 11, 10), 20, 15),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
            ]
        )
        await db.flush()

        # Exception on Alex's d5 short shift (vehicle_failure -> excluded from drive time, target, incomplete)
        db.add(
            PerformanceExceptionORM(
                canonical_driver_key="scheduler:alex",
                shift_date=d5,
                samsara_shift_record_id=alex_s5.id,
                logical_shift_key="alex-d5",
                category="vehicle_failure",
                is_excused=True,
                exclude_from_attendance=False,
                exclude_from_punctuality=False,
                exclude_from_drive_time=True,
                exclude_from_target_rate=True,
                exclude_from_incomplete_rate=True,
                notes="Alternator failure mid-route",
                is_active=True,
                version=1,
                created_by="fleet.manager@example.com",
                updated_by="fleet.manager@example.com",
            )
        )

        # Validated CSV 1 bridge for Cara over the 60-day window [2026-10-24..2026-12-22]
        win_60 = DateWindow(date(2026, 10, 24), _TODAY)
        cara_shift_dto = SamsaraShiftRecordDTO(
            driver_identity=CanonicalDriverIdentity.for_scheduler("Cara"),
            shift_date=d1,
            driving_seconds=23_400,
            break_seconds=1_800,
            speeding_seconds=180,
            natural_shift_key="cara-d1",
            on_duty_seconds=27_000,
            speed_tracked_seconds=None,
            version=1,
        )
        cara_fp = compute_covered_row_fingerprint((cara_shift_dto,), win_60)
        db.add(
            SamsaraDriverSummaryORM(
                batch_id=batch.id,
                source_identity_key="cara",
                source_driver_name="Cara",
                resolved_driver_key="scheduler:cara",
                driver_status="Active",
                window_start_date=win_60.start_date,
                window_end_date=win_60.end_date,
                total_shifts_worked=1,
                total_drive_seconds=23_400,
                avg_drive_seconds=23_400,
                avg_on_duty_seconds=27_000,
                avg_break_seconds=1_800,
                total_speeding_seconds=180,
                pooled_speeding_pct=Decimal("0.85"),
                speeding_pct_precision=2,
                validation_result="validated",
                covered_row_fingerprint=cara_fp,
            )
        )

        # Scheduled assignments & verified attendance for Alex (6 scheduled shifts in Dec 14-19)
        for offset, (d_lbl, cal_d) in enumerate(
            [
                ("Mon", d1),
                ("Tue", d2),
                ("Wed", d3),
                ("Thu", d4),
                ("Fri", d5),
                ("Sat", date(2026, 12, 19)),
            ],
            start=1,
        ):
            db.add(
                AssignmentRecordORM(
                    day_idx=offset,
                    week_num=1,
                    day_label=d_lbl,
                    calendar_date=cal_d.isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                )
            )

        # 1 unexcused call-out on Dec 19, 1 unexcused tardy (15 min) on Dec 14, 1 excused tardy on Dec 15
        db.add_all(
            [
                CallOutRecordORM(
                    week_of="2026-12-13",
                    day_idx=6,
                    day_label="Sat",
                    calendar_date=date(2026, 12, 19).isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                    is_excused=False,
                    incident_category="unexcused_callout",
                    notice_minutes=45,
                    notes="Called out 45m prior",
                ),
                TardinessRecordORM(
                    week_of="2026-12-13",
                    day_idx=1,
                    day_label="Mon",
                    calendar_date=d1.isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                    minutes_late=15,
                    is_excused=False,
                    incident_category="unexcused_tardy",
                ),
                TardinessRecordORM(
                    week_of="2026-12-13",
                    day_idx=2,
                    day_label="Tue",
                    calendar_date=d2.isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                    minutes_late=8,
                    is_excused=True,
                    incident_category="excused_tardy",
                ),
                # Chronological PTO and giveaway requests (never counted as proven absences!)
                SwapRequest(
                    id="req-pto-alex-1",
                    submittedAt="2026-12-10",
                    weekOf="2026-12-13",
                    driver1="Alex",
                    driver2="PTO",
                    driver1DayIdx=4,
                    driver1Day="Thu",
                    driver1Shift="Morning",
                    driver1Vehicle="101",
                    openShiftRequestMode="swap",
                    request_kind="time_off",
                    pto_day_indices=[4],
                    status="Pending",
                    notes="Family appointment",
                ),
                SwapRequest(
                    id="req-giveaway-alex-2",
                    submittedAt="2026-12-11",
                    weekOf="2026-12-13",
                    driver1="Alex",
                    driver2="Blake",
                    driver1DayIdx=5,
                    driver1Day="Fri",
                    driver1Shift="Morning",
                    driver1Vehicle="101",
                    openShiftRequestMode="giveaway",
                    request_kind="giveaway",
                    status="Approved",
                    notes="Shift giveaway to Blake",
                ),
            ]
        )

        await db.commit()
        return {"arch_d18_id": int(arch_d18.id), "batch_id": int(batch.id)}


# ---------------------------------------------------------------------------
# 1. Layer Boundaries & Session Key Hygiene
# ---------------------------------------------------------------------------


def test_scorecard_view_has_no_raw_sqlalchemy_imports() -> None:
    source_path = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "ui"
        / "driver_scorecard_view.py"
    )
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported_modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.append(node.module)
    assert not any(
        mod == "sqlalchemy" or mod.startswith("sqlalchemy.") for mod in imported_modules
    )
    assert "src.database" not in imported_modules


def test_scorecard_session_keys_use_only_scorecard_prefix_and_purge_on_logout(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    recorded = _install_fake_widgets(monkeypatch)

    result = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    assert result is not None
    written_keys = recorded["session_keys_written"]
    assert written_keys
    assert all(k.startswith("scorecard_") for k in written_keys)
    # Also check all state keys added by view
    added_state_keys = [str(k) for k in st.session_state if str(k) != "db_read_error"]
    assert all(k.startswith("scorecard_") for k in added_state_keys)

    # Logout must scrub all scorecard_* keys
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    logout_manager(session_state=st.session_state)
    assert not any(str(k).startswith("scorecard_") for k in st.session_state)


# ---------------------------------------------------------------------------
# 2. Fail-Closed Manager Guard Before ANY SQL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "auth_ctx"),
    [
        ("none", None),
        ("unauthenticated", _UNAUTH),
        ("driver_no_pin", _DRV_NO_PIN),
        ("driver_with_pin", _DRV_PIN),
    ],
)
def test_scorecard_fails_closed_before_any_sql_for_non_managers(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    label: str,
    auth_ctx: AuthContext | None,
) -> None:
    engine, sf = sqlite_env
    # Even if ambient session state holds a manager email, explicit None must fail closed!
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    win = DateWindow(date(2026, 12, 9), _TODAY)
    with pytest.raises(AuthorizationError):
        sc_mod.load_driver_scorecard_projection(
            "scheduler:alex",
            window=win,
            auth_context=auth_ctx,
            session_factory=sf,
            as_of_date=_TODAY,
        )
    assert sql_count == 0, (
        f"Unexpected SQL executed on load_driver_scorecard for {label}"
    )

    with pytest.raises(AuthorizationError):
        sc_mod.load_scorecard_driver_options(
            window=win,
            auth_context=auth_ctx,
            session_factory=sf,
            as_of_date=_TODAY,
        )
    assert sql_count == 0, f"Unexpected SQL executed on load_driver_options for {label}"

    recorded = _install_fake_widgets(monkeypatch)
    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=auth_ctx,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is None
    assert sql_count == 0, f"Unexpected SQL executed during render for {label}"
    assert len(recorded["errors"]) == 1
    assert "Manager authorization" in recorded["errors"][0]
    assert recorded["metrics"] == []
    assert recorded["dataframes"] == []


# ---------------------------------------------------------------------------
# 3. Active Driver Full Scorecard Sections (Attendance, Productivity, Safety, Deltas)
# ---------------------------------------------------------------------------


def test_active_driver_full_scorecard_renders_exact_metrics_badges_and_cancellations(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    recorded = _install_fake_widgets(
        monkeypatch,
        inputs={"scorecard_date_preset": "Last 14 days"},
    )

    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    assert res is not None
    assert res.driver_key == "scheduler:alex"
    assert res.window == DateWindow(date(2026, 12, 9), _TODAY)
    vm = res.view_model
    assert vm.status_badge == "Active"
    assert vm.shift_badge == "AM"

    # 1. Verified Attendance & Cancellation History
    att = vm.attendance
    assert att.total_scheduled_shifts == 6
    assert att.unexcused_absences == 1
    assert att.excused_absences == 0
    assert att.unexcused_tardies == 1
    assert att.excused_tardies == 1
    assert att.verified_worked_opportunities == 5
    # 1 unexcused tardy out of 5 worked opportunities -> 80.0%
    assert att.on_time_pct_text == "80.0%"
    assert "never inferred from departure delay" in att.on_time_source_note.lower()
    assert att.reliability_pct_text != "Unavailable"
    # Cancellations include call-out + PTO request + giveaway request, with requests NOT proven absences
    assert att.cancellation_count == 3
    kinds = {row["Type"] for row in att.cancellation_rows}
    assert "Time-Off Request" in kinds
    assert "Shift Giveaway" in kinds
    assert "Call-Out" in kinds
    for row in att.cancellation_rows:
        if row["Type"] in ("Time-Off Request", "Shift Giveaway"):
            assert "not counted as absence" in row["Absence Impact"].lower()

    # 2. Productivity, Duty & Departure Delay
    prod = vm.productivity
    assert prod.total_shifts == 5
    # Total raw drive = 99,000s = 27:30 (>24h verbatim!)
    assert prod.raw_total_driving_hm == "27:30"
    # Raw avg = 99,000 / 5 = 19,800s = 05:30
    assert prod.raw_avg_driving_hm == "05:30"
    # Adjusted excludes d5 (10,800s) -> n=4, total=88,200s, avg=22,050s = 06:08 (367.5m -> half-up 368m = 06:08)
    assert prod.adjusted_eligible_drive_n == 4
    assert prod.adjusted_avg_driving_hm == "06:08"
    # Credited caps d1 (25,200 -> 23,400): (23400 + 23400 + 21600 + 18000) / 4 = 21,600s = 06:00
    assert prod.credited_avg_driving_hm == "06:00"
    # Fixed thresholds
    assert prod.shifts_gte_7h == 1
    assert prod.shifts_gte_6h30_fixed == 2
    assert prod.shifts_gte_6h == 3
    assert prod.shifts_lt_6h == 2
    assert prod.shifts_lt_4h == 1
    # Duty incomplete badge (1 incomplete shift excluded from duty only; drive rows kept!)
    assert prod.duty_eligible_n == 4
    assert prod.duty_incomplete_n == 1
    assert prod.duty_incomplete_badge is not None
    assert "Duty log incomplete" in prod.duty_incomplete_badge
    # Departure delay: informational, non-ranking, non-attendance
    assert "qualifying" in prod.departure_delay_text.lower()
    assert "non-ranking" in prod.departure_delay_disclaimer.lower()
    assert "attendance" in prod.departure_delay_disclaimer.lower()

    # 3. Safety (Exact Pooled)
    safety = vm.safety
    assert safety.eligible_n == 5
    # Total speeding = 120+80+100+40+60 = 400s -> 00:07
    assert safety.total_speeding_hm == "00:07"
    # Tracked = 20000+20000+20000+10000+10000 = 80000s -> 400/80000 = 0.50%
    assert safety.pooled_speeding_text == "0.50%"
    assert safety.provenance_label == SPEEDING_EXACT_LABEL

    # 4. Prior-period deltas present (seeded d_prev_14 on Dec 2)
    assert vm.period_deltas["avg_driving_seconds"] != "No prior data"
    assert vm.period_deltas["pooled_speeding_pct"] != "No prior data"

    # Rendered UI includes cancellation history dataframe and key disclaimers
    assert len(recorded["dataframes"]) >= 1
    cancel_df: pd.DataFrame = recorded["dataframes"][0]
    assert set(cancel_df["Type"]) >= {"Call-Out", "Time-Off Request", "Shift Giveaway"}
    all_captions = " ".join(recorded["captions"] + recorded["markdowns"])
    assert SPEEDING_EXACT_LABEL in all_captions
    assert "Duty log incomplete" in " ".join(
        recorded["warnings"] + recorded["infos"] + recorded["captions"]
    )


# ---------------------------------------------------------------------------
# 4. Archived Driver (D18) Without Roster Promotion
# ---------------------------------------------------------------------------


def test_archived_driver_d18_renders_cleanly_without_promoting_to_active_roster(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_scorecard_fixture(sf))
    d18_key = f"archived:{ids['arch_d18_id']}"

    async def _count_active_profiles() -> int:
        async with sf() as db:
            rows = (await db.execute(select(DriverProfileORM))).scalars().all()
            return len(rows)

    before_count = asyncio.run(_count_active_profiles())
    recorded = _install_fake_widgets(monkeypatch)
    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key=d18_key,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    assert res is not None
    assert res.driver_key == d18_key
    assert res.view_model.display_label == "D18"
    assert res.view_model.status_badge == "Archived"
    assert res.view_model.shift_badge == "PM"
    assert res.view_model.productivity.total_shifts == 2
    assert asyncio.run(_count_active_profiles()) == before_count
    assert any(
        "Archived" in txt
        for txt in recorded["captions"] + recorded["subheaders"] + recorded["markdowns"]
    )


# ---------------------------------------------------------------------------
# 5. Missing Metrics & Speeding Provenance Edge Cases
# ---------------------------------------------------------------------------


def test_missing_speeding_denominator_never_invents_percentage(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    _install_fake_widgets(monkeypatch)

    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:blake",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    safety = res.view_model.safety
    assert safety.provenance is SpeedingProvenance.UNAVAILABLE
    assert safety.pooled_speeding_text == "Unavailable"
    assert safety.provenance_label == SPEEDING_UNAVAILABLE_LABEL
    assert safety.eligibility_badge == "Unavailable"
    assert res.view_model.period_deltas["avg_driving_seconds"] == "No prior data"


def test_validated_csv1_speeding_bridge_shows_batch_provenance(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_scorecard_fixture(sf))
    _install_fake_widgets(monkeypatch)

    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:cara",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    safety = res.view_model.safety
    assert safety.provenance is SpeedingProvenance.VALIDATED_CSV1_BRIDGE
    assert safety.pooled_speeding_text == "0.85%"
    assert (
        safety.provenance_label == f"{SPEEDING_BRIDGE_LABEL} (Batch #{ids['batch_id']})"
    )
    # Cara has only 1 shift (< min_performance_shifts=5) -> Insufficient sample badge
    assert safety.eligibility_badge == "Insufficient sample"


def test_zero_shifts_and_zero_scheduled_driver_renders_clean_unavailable_and_no_prior(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    _install_fake_widgets(monkeypatch)

    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:dana",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    vm = res.view_model
    assert vm.driver_key == "scheduler:dana"
    assert vm.productivity.total_shifts == 0
    assert vm.productivity.raw_avg_driving_hm == "Unavailable"
    assert vm.productivity.adjusted_avg_driving_hm == "Unavailable"
    assert vm.productivity.credited_drive_score_text == "Unavailable"
    assert vm.productivity.avg_on_duty_hm == "Unavailable"
    assert vm.productivity.avg_break_hm == "Unavailable"
    assert "N/A" in vm.productivity.departure_delay_text
    assert vm.attendance.on_time_pct_text == "Unavailable"
    assert vm.attendance.reliability_pct_text == "Unavailable"
    assert vm.safety.pooled_speeding_text == "Unavailable"
    assert all(val == "No prior data" for val in vm.period_deltas.values())


# ---------------------------------------------------------------------------
# 6. Repeated Identity Change & Date Range Change (Zero Stale Leakage)
# ---------------------------------------------------------------------------


def test_repeated_identity_change_clears_transient_state_with_zero_stale_leakage(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_scorecard_fixture(sf))
    d18_key = f"archived:{ids['arch_d18_id']}"

    # 1. Load Alex + inject transient scorecard_* UI state
    _install_fake_widgets(monkeypatch)
    res_a = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_a is not None
    assert res_a.driver_key == "scheduler:alex"
    assert (
        res_a.view_model.productivity.total_shifts == 6
    )  # 5 in Dec + 1 on Dec 2 in 60d
    st.session_state["scorecard_transient_shift_target"] = "alex-d5"

    # 2. Switch to Blake -> transient key must be cleared and Blake's data rendered
    _install_fake_widgets(monkeypatch)
    res_b = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:blake",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_b is not None
    assert res_b.driver_key == "scheduler:blake"
    assert res_b.state_was_reset is True
    assert "scorecard_transient_shift_target" not in st.session_state
    assert res_b.view_model.productivity.total_shifts == 1
    assert res_b.view_model.attendance.cancellation_count == 0
    st.session_state["scorecard_transient_shift_target"] = "blake-d1"

    # 3. Switch to Archived D18 -> transient key cleared again, D18 rendered
    _install_fake_widgets(monkeypatch)
    res_c = sc_mod.render_driver_scorecard_view(
        selected_driver_key=d18_key,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_c is not None
    assert res_c.driver_key == d18_key
    assert res_c.state_was_reset is True
    assert "scorecard_transient_shift_target" not in st.session_state
    assert res_c.view_model.status_badge == "Archived"
    assert res_c.view_model.productivity.total_shifts == 2


def test_sticky_selected_driver_key_does_not_snap_back_after_dropdown_switch_and_date_change(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))

    # Rerun 1: router passes sticky selected_driver_key="scheduler:alex" -> views Alex
    _install_fake_widgets(monkeypatch)
    res_1 = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_1 is not None
    assert res_1.driver_key == "scheduler:alex"

    # Rerun 2: Manager switches Driver dropdown to Blake while router still passes Alex
    _install_fake_widgets(
        monkeypatch,
        inputs={"scorecard_driver_key": "scheduler:blake"},
    )
    res_2 = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_2 is not None
    assert res_2.driver_key == "scheduler:blake"
    assert res_2.state_was_reset is True

    # Rerun 3: Manager changes date preset while router STILL passes sticky Alex -> stays on Blake!
    _install_fake_widgets(
        monkeypatch,
        inputs={"scorecard_date_preset": "Last 14 days"},
    )
    res_3 = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_3 is not None
    assert res_3.driver_key == "scheduler:blake"
    assert res_3.window == DateWindow(date(2026, 12, 9), _TODAY)

    # Rerun 4: Router clears target (None) -> stays on Blake, then later re-navigates to Alex -> switches!
    _install_fake_widgets(monkeypatch)
    res_4 = sc_mod.render_driver_scorecard_view(
        selected_driver_key=None,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_4 is not None
    assert res_4.driver_key == "scheduler:blake"

    _install_fake_widgets(monkeypatch)
    res_5 = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_5 is not None
    assert res_5.driver_key == "scheduler:alex"
    assert res_5.state_was_reset is True


def test_date_range_changes_and_inverted_custom_range_rejection(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    ids = asyncio.run(_seed_scorecard_fixture(sf))
    d18_key = f"archived:{ids['arch_d18_id']}"

    # 60d -> D18 has 2 shifts (Dec 14 + Nov 10)
    _install_fake_widgets(monkeypatch, inputs={"scorecard_date_preset": "Last 60 days"})
    res_60 = sc_mod.render_driver_scorecard_view(
        selected_driver_key=d18_key,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_60 is not None
    assert res_60.view_model.productivity.total_shifts == 2
    st.session_state["scorecard_transient_drawer"] = "open-60d"

    # 14d -> D18 has 1 shift (Dec 14 only); transient state cleared
    _install_fake_widgets(monkeypatch, inputs={"scorecard_date_preset": "Last 14 days"})
    res_14 = sc_mod.render_driver_scorecard_view(
        selected_driver_key=d18_key,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_14 is not None
    assert res_14.window == DateWindow(date(2026, 12, 9), _TODAY)
    assert res_14.state_was_reset is True
    assert "scorecard_transient_drawer" not in st.session_state
    assert res_14.view_model.productivity.total_shifts == 1

    # Valid custom range covering Nov 1..Nov 15 -> D18 has 1 shift (Nov 10 only)
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Custom range",
            "scorecard_custom_start": date(2026, 11, 1),
            "scorecard_custom_end": date(2026, 11, 15),
        },
    )
    res_custom = sc_mod.render_driver_scorecard_view(
        selected_driver_key=d18_key,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_custom is not None
    assert res_custom.window == DateWindow(date(2026, 11, 1), date(2026, 11, 15))
    assert res_custom.view_model.productivity.total_shifts == 1

    # Inverted custom range must be rejected BEFORE ANY SQL
    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    rec_inv = _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Custom range",
            "scorecard_custom_start": date(2026, 12, 20),
            "scorecard_custom_end": date(2026, 12, 10),
        },
    )
    res_inv = sc_mod.render_driver_scorecard_view(
        selected_driver_key=d18_key,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_inv is None
    assert sql_count == 0
    assert any("start date" in e.lower() for e in rec_inv["errors"])


# ---------------------------------------------------------------------------
# 7. Degraded DB Safety (Zero Secret/DSN Leakage)
# ---------------------------------------------------------------------------


def test_scorecard_degraded_db_flag_renders_sanitized_banner_without_sql(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    st.session_state["db_read_error"] = True
    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    recorded = _install_fake_widgets(monkeypatch)
    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is None
    assert sql_count == 0
    assert any("degraded" in w.lower() for w in recorded["warnings"])
    assert recorded["metrics"] == []


def test_scorecard_db_exception_renders_sanitized_banner_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_dsn = "postgresql+asyncpg://admin:SuperSecretPass99@db.neon.tech:5432/fleet?sslmode=require"

    class _BrokenSessionFactory:
        def __call__(self) -> Any:
            raise RuntimeError(f"Connection failed for DATABASE_URL={secret_dsn}")

    recorded = _install_fake_widgets(monkeypatch)
    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=_BrokenSessionFactory(),  # type: ignore[arg-type]
        as_of_date=_TODAY,
    )
    assert res is None
    combined = " ".join(recorded["errors"] + recorded["warnings"])
    assert combined
    assert "SuperSecretPass99" not in combined
    assert "postgresql" not in combined.lower()
    assert "DATABASE_URL" not in combined


def test_scorecard_second_session_db_failure_renders_sanitized_banner_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    secret_dsn = "postgresql+asyncpg://admin:SecondSessionSecret77@db.neon.tech:5432/fleet?sslmode=require"

    calls = 0

    class _SecondSessionFailingFactory:
        def __call__(self) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                return sf()
            raise RuntimeError(f"Projection query failed for DATABASE_URL={secret_dsn}")

    recorded = _install_fake_widgets(monkeypatch)
    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=_SecondSessionFailingFactory(),  # type: ignore[arg-type]
        as_of_date=_TODAY,
    )
    assert res is None
    assert calls == 2
    combined = " ".join(recorded["errors"] + recorded["warnings"])
    assert combined
    assert "SecondSessionSecret77" not in combined
    assert "postgresql" not in combined.lower()
    assert "DATABASE_URL" not in combined
