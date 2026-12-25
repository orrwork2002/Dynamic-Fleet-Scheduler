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
import streamlit.components.v1 as st_components
from sqlalchemy import event, select, text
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
    DriverCoachingRecordORM,
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionORM,
    PerformanceReviewSnapshotORM,
    RankingPolicyConfigORM,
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
    CoachingStatus,
    DateWindow,
    ExceptionExclusionFlags,
    PerformanceExceptionCategory,
    SamsaraShiftRecordDTO,
    SpeedingProvenance,
)
from src.performance_service import (
    PerformanceConflictError,
    create_coaching_record,
    export_employee_print_document,
    load_driver_scorecard,
)
from src.ui import driver_scorecard_view as sc_mod
from src.ui import scorecard_coaching as coach_mod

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
    monkeypatch.setattr(coach_mod, "run_async", lambda coro: asyncio.run(coro))
    return state


def _install_fake_widgets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    button_clicks: dict[str, bool] | None = None,
    inputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clicks = button_clicks or {}
    values = inputs or {}
    recorded: dict[str, Any] = {
        "errors": [],
        "warnings": [],
        "infos": [],
        "successes": [],
        "captions": [],
        "subheaders": [],
        "markdowns": [],
        "dataframes": [],
        "metrics": [],
        "buttons": [],
        "download_buttons": [],
        "html_previews": [],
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
        st, "success", lambda msg, **_kw: recorded["successes"].append(str(msg))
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

    def _fake_checkbox(label: str, value: bool = False, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        if key in values:
            res = bool(values[key])
        elif key in st.session_state:
            res = bool(st.session_state[key])
        else:
            res = bool(value)
        _record_key(kw.get("key"), res)
        return res

    def _fake_text_input(label: str, value: str = "", **kw: Any) -> str:
        key = str(kw.get("key") or label)
        if key in values:
            res = str(values[key])
        elif key in st.session_state:
            res = str(st.session_state[key])
        else:
            res = value
        _record_key(kw.get("key"), res)
        return res

    def _fake_text_area(label: str, value: str = "", **kw: Any) -> str:
        return _fake_text_input(label, value=value, **kw)

    def _fake_button(label: str, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        disabled = bool(kw.get("disabled", False))
        recorded["buttons"].append({"label": label, "key": key, "disabled": disabled})
        return bool(clicks.get(key, False)) and not disabled

    def _fake_download_button(label: str, data: Any = b"", **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        disabled = bool(kw.get("disabled", False))
        recorded["download_buttons"].append(
            {
                "label": label,
                "key": key,
                "data": data,
                "file_name": kw.get("file_name"),
                "mime": kw.get("mime"),
                "disabled": disabled,
            }
        )
        return bool(clicks.get(key, False)) and not disabled

    def _fake_components_html(html: str, **kw: Any) -> None:
        recorded["html_previews"].append(
            {"html": html, "height": kw.get("height"), "scrolling": kw.get("scrolling")}
        )

    monkeypatch.setattr(st, "selectbox", _fake_selectbox)
    monkeypatch.setattr(st, "date_input", _fake_date_input)
    monkeypatch.setattr(st, "checkbox", _fake_checkbox)
    monkeypatch.setattr(st, "text_input", _fake_text_input)
    monkeypatch.setattr(st, "text_area", _fake_text_area)
    monkeypatch.setattr(st, "button", _fake_button)
    monkeypatch.setattr(st, "download_button", _fake_download_button)
    monkeypatch.setattr(st_components, "html", _fake_components_html)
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
    assert all(k.startswith(("scorecard_", "coaching_")) for k in written_keys)
    # Also check all state keys added by view
    added_state_keys = [str(k) for k in st.session_state if str(k) != "db_read_error"]
    assert all(k.startswith(("scorecard_", "coaching_")) for k in added_state_keys)

    # Logout must scrub all scorecard_* and coaching_* keys
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    logout_manager(session_state=st.session_state)
    assert not any(
        str(k).startswith(("scorecard_", "coaching_")) for k in st.session_state
    )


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


def test_scheduled_active_driver_with_zero_samsara_shifts_distinguishes_telemetry_across_all_surfaces(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))

    async def _seed_dana_schedule_and_tardy() -> None:
        async with sf() as db:
            day_labels = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
            for offset, d_lbl in enumerate(day_labels):
                cal_d = date(2026, 12, 13 + offset)
                db.add(
                    AssignmentRecordORM(
                        day_idx=offset,
                        week_num=1 if offset < 7 else 2,
                        day_label=d_lbl,
                        calendar_date=cal_d.isoformat(),
                        vehicle="101",
                        shift="Afternoon",
                        driver="Dana",
                    )
                )
            db.add(
                TardinessRecordORM(
                    week_of="2026-12-13",
                    day_idx=1,
                    day_label="Mon",
                    calendar_date="2026-12-14",
                    vehicle="101",
                    shift="Afternoon",
                    driver="Dana",
                    minutes_late=12,
                    is_excused=False,
                    incident_category="unexcused_tardy",
                )
            )
            await db.commit()

    asyncio.run(_seed_dana_schedule_and_tardy())

    recorded = _install_fake_widgets(
        monkeypatch,
        inputs={"scorecard_date_preset": "Last 14 days"},
    )
    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:dana",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    vm = res.view_model

    # Intact scheduler attendance metrics despite 0 Samsara telemetry shifts
    assert vm.total_shifts == 0
    assert vm.attendance.total_scheduled_shifts == 8
    assert vm.attendance.effective_scheduled_shifts == 8
    assert vm.attendance.verified_worked_opportunities == 8
    assert vm.attendance.unexcused_tardies == 1
    assert vm.attendance.on_time_pct_text == "87.5%"
    assert vm.attendance.reliability_pct_text == "93.8%"
    assert vm.attendance.avg_minutes_late_text == "12.0 min (n=1)"
    assert vm.productivity.total_shifts == 0
    assert vm.productivity.raw_avg_driving_hm == "Unavailable"

    # Surface 1: Driver dropdown fallback label (active + archived)
    driver_select = recorded["selectboxes"]["scorecard_driver_key"]
    dropdown_label = driver_select["format_func"]("scheduler:dana")
    assert "(Active · No Samsara shifts in window)" in dropdown_label
    assert (
        sc_mod._fallback_driver_option("archived:42").formatted_label
        == "Archived #42 (Archived · No Samsara shifts in window)"
    )

    # Surface 2: Coverage warning banner with Samsara wording + scheduler-attendance note
    assert len(recorded["warnings"]) == 1
    warning_text = recorded["warnings"][0]
    assert "No Samsara shift telemetry recorded in selected window." in warning_text
    assert "scheduler attendance metrics" in warning_text.lower()
    assert "hub schedule" in warning_text.lower()
    assert "8 scheduled shift" in warning_text.lower()

    # Surface 3: Header caption distinguishing Samsara telemetry vs Scheduled shifts
    header_caption = recorded["captions"][0]
    assert "Samsara days with data: 0" in header_caption
    assert "Samsara shifts: 0" in header_caption
    assert "Scheduled shifts: 8" in header_caption

    # Surface 4: Section 4 empty state (preserving "no shift records" case-insensitively)
    assert any(
        info == "No shift records (Samsara telemetry) in the selected reporting window."
        and "no shift records" in info.lower()
        for info in recorded["infos"]
    )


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


# ---------------------------------------------------------------------------
# 8. Row 30b — Chronological Shift History & Targeted Add Reason / Excuse
# ---------------------------------------------------------------------------


async def _seed_same_day_two_short_shifts(
    factory: async_sessionmaker[AsyncSession],
    *,
    batch_id: int,
) -> dict[str, int]:
    """Seeds two short shifts on the same PT date (2026-12-20) for Alex plus a 2nd exception on alex-d5."""
    same_day = date(2026, 12, 20)
    async with factory() as db:
        alex_d5 = (
            await db.execute(
                select(SamsaraShiftRecordORM).where(
                    SamsaraShiftRecordORM.natural_shift_key == "alex-d5"
                )
            )
        ).scalar_one()
        # Add a second exception on alex-d5 to verify multiple explanations are preserved
        db.add(
            PerformanceExceptionORM(
                canonical_driver_key="scheduler:alex",
                shift_date=date(2026, 12, 18),
                samsara_shift_record_id=alex_d5.id,
                logical_shift_key="alex-d5",
                category="management_directed",
                is_excused=True,
                exclude_from_attendance=False,
                exclude_from_punctuality=False,
                exclude_from_drive_time=True,
                exclude_from_target_rate=True,
                exclude_from_incomplete_rate=True,
                notes="Dispatch pulled driver back early",
                is_active=True,
                version=1,
                created_by="fleet.manager@example.com",
                updated_by="fleet.manager@example.com",
            )
        )

        s1 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=same_day,
            natural_shift_key="alex-same-day-s1",
            driving_seconds=10_800,  # 3h00m (short shift)
            break_seconds=900,
            on_duty_seconds=12_600,
            speeding_seconds=30,
            speed_tracked_seconds=10_000,
            on_duty_start_at=_pt_utc(same_day, 6, 0),
            first_drive_departure_at=_pt_utc(same_day, 6, 12),
            last_drive_return_at=_pt_utc(same_day, 9, 30),
            off_duty_at=_pt_utc(same_day, 9, 45),
            duty_record_incomplete=False,
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
        )
        s2 = SamsaraShiftRecordORM(
            canonical_driver_key="scheduler:alex",
            shift_date=same_day,
            natural_shift_key="alex-same-day-s2",
            driving_seconds=12_600,  # 3h30m (short shift)
            break_seconds=900,
            on_duty_seconds=14_400,
            speeding_seconds=0,
            speed_tracked_seconds=12_000,
            on_duty_start_at=_pt_utc(same_day, 10, 0),
            first_drive_departure_at=_pt_utc(same_day, 10, 15),
            last_drive_return_at=_pt_utc(same_day, 13, 45),
            off_duty_at=_pt_utc(same_day, 14, 0),
            duty_record_incomplete=False,
            source_import_batch_id=batch_id,
            last_updated_batch_id=batch_id,
        )
        db.add_all([s1, s2])
        await db.commit()
        return {"s1_id": int(s1.id), "s2_id": int(s2.id)}


def test_chronological_shift_history_renders_multiple_explanations_duty_incomplete_and_short_shift_badge(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_scorecard_fixture(sf))
    asyncio.run(_seed_same_day_two_short_shifts(sf, batch_id=ids["batch_id"]))

    recorded = _install_fake_widgets(
        monkeypatch, inputs={"scorecard_date_preset": "Last 14 days"}
    )
    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    shift_rows = res.view_model.shift_rows
    assert len(shift_rows) == 7
    # Chronological order verified
    dates = [r.shift_date for r in shift_rows]
    assert dates == sorted(dates)

    by_key = {r.logical_shift_key: r for r in shift_rows}
    # d3 has Duty log incomplete
    assert by_key["alex-d3"].duty_incomplete is True
    assert by_key["alex-d3"].on_duty_text == "Duty log incomplete"
    # d4 is an unexplained short shift (<6h)
    assert by_key["alex-d4"].is_short_shift is True
    assert by_key["alex-d4"].needs_reason_prompt is True
    assert "short shift" in by_key["alex-d4"].short_shift_badge.lower()
    # d5 has BOTH vehicle_failure and management_directed explanations preserved!
    assert len(by_key["alex-d5"].exception_reasons) == 2
    assert "vehicle_failure" in by_key["alex-d5"].explanations_text
    assert "management_directed" in by_key["alex-d5"].explanations_text
    assert by_key["alex-d5"].needs_reason_prompt is False
    # Same-day secondary shift S2 has N/A departure delay (only first qualifying shift on date gets delay)
    assert by_key["alex-same-day-s1"].departure_delay_text != "N/A"
    assert by_key["alex-same-day-s2"].departure_delay_text == "N/A"
    # Button keys are keyed by stable shift identity (not positional index)
    assert "alex-same-day-s2" in by_key["alex-same-day-s2"].action_button_key
    assert len(recorded["dataframes"]) >= 2


def test_same_day_two_short_shifts_targets_exact_shift_s2_leaving_s1_untouched(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_scorecard_fixture(sf))
    same_ids = asyncio.run(
        _seed_same_day_two_short_shifts(sf, batch_id=ids["batch_id"])
    )

    # Rerun 1: discover S2's stable action button key
    _install_fake_widgets(monkeypatch, inputs={"scorecard_date_preset": "Last 14 days"})
    res_1 = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_1 is not None
    by_key_1 = {r.logical_shift_key: r for r in res_1.view_model.shift_rows}
    s2_btn_key = by_key_1["alex-same-day-s2"].action_button_key

    # Rerun 2: click Add Reason / Excuse on S2
    _install_fake_widgets(
        monkeypatch,
        inputs={"scorecard_date_preset": "Last 14 days"},
        button_clicks={s2_btn_key: True},
    )
    res_2 = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_2 is not None
    assert res_2.active_shift_target is not None
    assert res_2.active_shift_target.shift_record_id == same_ids["s2_id"]
    assert res_2.active_shift_target.logical_shift_key == "alex-same-day-s2"

    # Rerun 3: submit Weather Interruption reason for S2
    rec_3 = _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Last 14 days",
            "scorecard_reason_category": PerformanceExceptionCategory.WEATHER_INTERRUPTION.value,
            "scorecard_reason_notes": "Heavy snow closed mountain pass",
        },
        button_clicks={"scorecard_reason_submit": True},
    )
    res_3 = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_3 is not None
    assert res_3.created_exception is not None
    assert res_3.created_exception.linked_shift_record_id == same_ids["s2_id"]
    assert res_3.created_exception.linked_logical_shift_key == "alex-same-day-s2"
    assert res_3.active_shift_target is None
    assert all(
        k.startswith(("scorecard_", "coaching_")) for k in rec_3["session_keys_written"]
    )

    # Verify in real SQLite: ONLY S2 got the new exception; S1 is completely untouched!
    async def _load_same_day_excs() -> list[PerformanceExceptionORM]:
        async with sf() as db:
            rows = (
                (
                    await db.execute(
                        select(PerformanceExceptionORM).where(
                            PerformanceExceptionORM.shift_date == date(2026, 12, 20)
                        )
                    )
                )
                .scalars()
                .all()
            )
            return list(rows)

    db_excs = asyncio.run(_load_same_day_excs())
    assert len(db_excs) == 1
    assert db_excs[0].samsara_shift_record_id == same_ids["s2_id"]
    assert db_excs[0].logical_shift_key == "alex-same-day-s2"

    by_key_3 = {r.logical_shift_key: r for r in res_3.view_model.shift_rows}
    assert by_key_3["alex-same-day-s1"].needs_reason_prompt is True
    assert by_key_3["alex-same-day-s1"].exception_reasons == ()
    assert by_key_3["alex-same-day-s2"].needs_reason_prompt is False
    assert "weather_interruption" in by_key_3["alex-same-day-s2"].explanations_text


def test_mid_action_identity_switch_clears_target_and_blocks_stale_submission(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_scorecard_fixture(sf))
    same_ids = asyncio.run(
        _seed_same_day_two_short_shifts(sf, batch_id=ids["batch_id"])
    )

    # Open Add Reason / Excuse on Alex's S2
    _install_fake_widgets(monkeypatch, inputs={"scorecard_date_preset": "Last 14 days"})
    res_1 = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_1 is not None
    s2_btn_key = next(
        r.action_button_key
        for r in res_1.view_model.shift_rows
        if r.logical_shift_key == "alex-same-day-s2"
    )
    _install_fake_widgets(
        monkeypatch,
        inputs={"scorecard_date_preset": "Last 14 days"},
        button_clicks={s2_btn_key: True},
    )
    res_open = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_open is not None
    stale_target = res_open.active_shift_target
    assert stale_target is not None
    assert stale_target.shift_record_id == same_ids["s2_id"]

    # Switch driver to Blake mid-action (even with submit clicked!) -> target cleared, 0 writes!
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Last 14 days",
            "scorecard_driver_key": "scheduler:blake",
        },
        button_clicks={"scorecard_reason_submit": True},
    )
    res_blake = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_blake is not None
    assert res_blake.driver_key == "scheduler:blake"
    assert res_blake.state_was_reset is True
    assert res_blake.active_shift_target is None
    assert res_blake.created_exception is None

    # Direct stale submission against Blake's projection also fails closed with ValueError!
    with pytest.raises(ValueError, match="stale"):
        sc_mod.submit_shift_exception_reason(
            target=stale_target,
            projection=res_blake.projection,
            category=PerformanceExceptionCategory.WEATHER_INTERRUPTION,
            is_excused=True,
            exclusion_flags=ExceptionExclusionFlags.default_for_category(
                PerformanceExceptionCategory.WEATHER_INTERRUPTION
            ),
            auth_context=_MGR,
            session_factory=sf,
        )

    async def _count_same_day_excs() -> int:
        async with sf() as db:
            return len(
                (
                    await db.execute(
                        select(PerformanceExceptionORM).where(
                            PerformanceExceptionORM.shift_date == date(2026, 12, 20)
                        )
                    )
                )
                .scalars()
                .all()
            )

    assert asyncio.run(_count_same_day_excs()) == 0


def test_mid_action_date_range_switch_clears_target_and_blocks_stale_submission(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_scorecard_fixture(sf))
    d18_key = f"archived:{ids['arch_d18_id']}"

    # Open Add Reason on D18's Nov 10 shift in 60d window
    _install_fake_widgets(monkeypatch, inputs={"scorecard_date_preset": "Last 60 days"})
    res_1 = sc_mod.render_driver_scorecard_view(
        selected_driver_key=d18_key,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_1 is not None
    old_btn_key = next(
        r.action_button_key
        for r in res_1.view_model.shift_rows
        if r.logical_shift_key == "d18-old45"
    )
    _install_fake_widgets(
        monkeypatch,
        inputs={"scorecard_date_preset": "Last 60 days"},
        button_clicks={old_btn_key: True},
    )
    res_open = sc_mod.render_driver_scorecard_view(
        selected_driver_key=d18_key,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_open is not None
    stale_target = res_open.active_shift_target
    assert stale_target is not None
    assert stale_target.logical_shift_key == "d18-old45"

    # Switch to Last 14 days (excludes Nov 10) mid-action -> target cleared, 0 writes!
    _install_fake_widgets(
        monkeypatch,
        inputs={"scorecard_date_preset": "Last 14 days"},
        button_clicks={"scorecard_reason_submit": True},
    )
    res_14 = sc_mod.render_driver_scorecard_view(
        selected_driver_key=d18_key,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_14 is not None
    assert res_14.state_was_reset is True
    assert res_14.active_shift_target is None
    assert res_14.created_exception is None

    with pytest.raises(ValueError, match="stale"):
        sc_mod.submit_shift_exception_reason(
            target=stale_target,
            projection=res_14.projection,
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            is_excused=True,
            exclusion_flags=ExceptionExclusionFlags.default_for_category(
                PerformanceExceptionCategory.VEHICLE_FAILURE
            ),
            auth_context=_MGR,
            session_factory=sf,
        )

    async def _count_d18_excs() -> int:
        async with sf() as db:
            return len(
                (
                    await db.execute(
                        select(PerformanceExceptionORM).where(
                            PerformanceExceptionORM.canonical_driver_key == d18_key
                        )
                    )
                )
                .scalars()
                .all()
            )

    assert asyncio.run(_count_d18_excs()) == 0


@pytest.mark.parametrize(
    ("label", "auth_ctx"),
    [
        ("none", None),
        ("unauthenticated", _UNAUTH),
        ("driver_no_pin", _DRV_NO_PIN),
        ("driver_with_pin", _DRV_PIN),
    ],
)
def test_submit_shift_exception_reason_fails_closed_for_non_managers_with_zero_sql(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    label: str,
    auth_ctx: AuthContext | None,
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    win = DateWindow(date(2026, 12, 9), _TODAY)
    proj = sc_mod.load_driver_scorecard_projection(
        "scheduler:alex",
        window=win,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    target = sc_mod.ScorecardShiftTargetDTO(
        canonical_driver_key="scheduler:alex",
        window_start=win.start_date,
        window_end=win.end_date,
        shift_record_id=proj.shifts[0].shift_record_id,
        logical_shift_key=proj.shifts[0].natural_shift_key,
        shift_date=proj.shifts[0].shift_date,
    )

    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    with pytest.raises(AuthorizationError):
        sc_mod.submit_shift_exception_reason(
            target=target,
            projection=proj,
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            is_excused=True,
            exclusion_flags=ExceptionExclusionFlags.default_for_category(
                PerformanceExceptionCategory.VEHICLE_FAILURE
            ),
            auth_context=auth_ctx,
            session_factory=sf,
        )
    assert sql_count == 0, f"Unexpected SQL executed for {label}"


def test_submit_shift_exception_reason_blocks_when_degraded_db(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    win = DateWindow(date(2026, 12, 9), _TODAY)
    proj = sc_mod.load_driver_scorecard_projection(
        "scheduler:alex",
        window=win,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    target = sc_mod.ScorecardShiftTargetDTO(
        canonical_driver_key="scheduler:alex",
        window_start=win.start_date,
        window_end=win.end_date,
        shift_record_id=proj.shifts[0].shift_record_id,
        logical_shift_key=proj.shifts[0].natural_shift_key,
        shift_date=proj.shifts[0].shift_date,
    )

    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    with pytest.raises(RuntimeError, match="degraded"):
        sc_mod.submit_shift_exception_reason(
            target=target,
            projection=proj,
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            is_excused=True,
            exclusion_flags=ExceptionExclusionFlags.default_for_category(
                PerformanceExceptionCategory.VEHICLE_FAILURE
            ),
            db_degraded=True,
            auth_context=_MGR,
            session_factory=sf,
        )
    assert sql_count == 0


# ---------------------------------------------------------------------------
# 6. Row 31a — Private Coaching, Attached/Standalone Frozen Reviews & Isolation
# ---------------------------------------------------------------------------


def test_scorecard_coaching_module_has_no_raw_sqlalchemy_imports() -> None:
    source_path = (
        Path(__file__).resolve().parent.parent / "src" / "ui" / "scorecard_coaching.py"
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


def test_coaching_section_uses_only_coaching_prefix_and_purges_on_logout(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    win = DateWindow(date(2026, 12, 9), _TODAY)
    proj = sc_mod.load_driver_scorecard_projection(
        "scheduler:alex",
        window=win,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    recorded = _install_fake_widgets(monkeypatch)
    res = coach_mod.render_scorecard_coaching_section(
        projection=proj,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    assert recorded["session_keys_written"]
    assert all(k.startswith("coaching_") for k in recorded["session_keys_written"])
    added_keys = [str(k) for k in st.session_state if str(k) != "db_read_error"]
    assert added_keys
    assert all(k.startswith("coaching_") for k in added_keys)

    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    logout_manager(session_state=st.session_state)
    assert not any(str(k).startswith("coaching_") for k in st.session_state)


@pytest.mark.parametrize(
    ("label", "auth_ctx"),
    [
        ("none_with_ambient_mgr", None),
        ("unauthenticated", _UNAUTH),
        ("driver_no_pin", _DRV_NO_PIN),
        ("driver_with_pin", _DRV_PIN),
    ],
)
def test_coaching_and_review_actions_fail_closed_before_sql(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    label: str,
    auth_ctx: AuthContext | None,
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    win = DateWindow(date(2026, 12, 9), _TODAY)
    proj = sc_mod.load_driver_scorecard_projection(
        "scheduler:alex",
        window=win,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    recorded = _install_fake_widgets(monkeypatch)
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    # 1. Render section fails closed with 0 SQL
    render_res = coach_mod.render_scorecard_coaching_section(
        projection=proj,
        auth_context=auth_ctx,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert render_res is None
    assert recorded["errors"], f"Expected auth error banner for {label}"

    # 2. Direct create coaching fails closed with 0 SQL
    with pytest.raises(AuthorizationError):
        coach_mod.submit_create_coaching_record(
            driver_key="scheduler:alex",
            projection=proj,
            coaching_date=_TODAY,
            agreed_objectives="Maintain 6h30 target",
            manager_notes="Private manager note",
            auth_context=auth_ctx,
            session_factory=sf,
        )

    # 3. Direct update coaching fails closed with 0 SQL
    with pytest.raises(AuthorizationError):
        coach_mod.submit_update_coaching_record(
            coaching_id=1,
            expected_version=1,
            driver_key="scheduler:alex",
            projection=proj,
            status=CoachingStatus.COMPLETED,
            auth_context=auth_ctx,
            session_factory=sf,
        )

    # 4. Direct save frozen review fails closed with 0 SQL
    with pytest.raises(AuthorizationError):
        coach_mod.submit_save_frozen_review(
            driver_key="scheduler:alex",
            projection=proj,
            as_of_date=_TODAY,
            auth_context=auth_ctx,
            session_factory=sf,
        )

    assert sql_count == 0, f"Unexpected SQL executed for {label}"


def test_create_coaching_with_attached_frozen_review_persists_both_and_reloads(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))

    rec = _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Last 14 days",
            "coaching_date": _TODAY,
            "coaching_status": CoachingStatus.IN_PROGRESS.value,
            "coaching_has_follow_up": True,
            "coaching_follow_up_date": date(2027, 1, 5),
            "coaching_agreed_objectives": "Hit 6h30 driving target on 4 of 5 shifts",
            "coaching_manager_notes": "PRIVATE_CANARY_ALEX_NOTE: review morning departure prep",
            "coaching_attach_review_snapshot": True,
        },
        button_clicks={"coaching_create_submit_btn": True},
    )
    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    assert res.coaching_result is not None
    assert res.coaching_result.created_coaching is not None
    assert res.coaching_result.saved_review_snapshot is not None
    created = res.coaching_result.created_coaching
    snap = res.coaching_result.saved_review_snapshot
    assert created.attached_review_snapshot_id == snap.snapshot_id
    assert snap.coaching_record_id == created.coaching_id
    assert created.follow_up_date == date(2027, 1, 5)
    assert created.status is CoachingStatus.IN_PROGRESS
    assert "PRIVATE_CANARY_ALEX_NOTE" in created.manager_notes
    assert rec["successes"]

    # Reload via real performance_service.load_driver_scorecard and confirm both persisted
    reloaded = asyncio.run(
        load_driver_scorecard(
            "scheduler:alex",
            window=res.window,
            as_of_date=_TODAY,
            auth_context=_MGR,
            session_factory=sf,
        )
    )
    assert len(reloaded.coaching_records) == 1
    assert reloaded.coaching_records[0].coaching_id == created.coaching_id
    assert reloaded.coaching_records[0].follow_up_date == date(2027, 1, 5)
    assert reloaded.coaching_records[0].status is CoachingStatus.IN_PROGRESS
    assert (
        reloaded.coaching_records[0].agreed_objectives
        == "Hit 6h30 driving target on 4 of 5 shifts"
    )
    assert len(reloaded.review_snapshots) == 1
    assert reloaded.review_snapshots[0].snapshot_id == snap.snapshot_id
    assert reloaded.review_snapshots[0].coaching_record_id == created.coaching_id


def test_update_coaching_record_and_optimistic_version_conflict_handled_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    win = DateWindow(date(2026, 12, 9), _TODAY)
    proj = sc_mod.load_driver_scorecard_projection(
        "scheduler:alex",
        window=win,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    created, _ = coach_mod.submit_create_coaching_record(
        driver_key="scheduler:alex",
        projection=proj,
        coaching_date=_TODAY,
        agreed_objectives="Initial objective",
        manager_notes="Initial private note",
        follow_up_date=date(2027, 1, 2),
        status=CoachingStatus.OPEN,
        attach_review_snapshot=False,
        auth_context=_MGR,
        session_factory=sf,
    )
    assert created.coaching_id is not None
    assert created.version == 1

    proj_with_rec = sc_mod.load_driver_scorecard_projection(
        "scheduler:alex",
        window=win,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    # Open edit mode via UI button
    _install_fake_widgets(
        monkeypatch,
        button_clicks={f"coaching_edit_btn_{created.coaching_id}": True},
    )
    coach_mod.render_scorecard_coaching_section(
        projection=proj_with_rec,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert st.session_state["coaching_edit_record_id"] == created.coaching_id
    assert st.session_state["coaching_edit_expected_version"] == 1

    # Save valid update -> version becomes 2
    rec_save = _install_fake_widgets(
        monkeypatch,
        inputs={
            "coaching_edit_date": _TODAY,
            "coaching_edit_status": CoachingStatus.COMPLETED.value,
            "coaching_edit_has_follow_up": True,
            "coaching_edit_follow_up_date": date(2027, 1, 10),
            "coaching_edit_agreed_objectives": "Completed objective with follow-up",
            "coaching_edit_manager_notes": "Updated private note",
        },
        button_clicks={"coaching_edit_save_btn": True},
    )
    res_upd = coach_mod.render_scorecard_coaching_section(
        projection=proj_with_rec,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_upd is not None
    assert res_upd.updated_coaching is not None
    assert res_upd.updated_coaching.version == 2
    assert res_upd.updated_coaching.status is CoachingStatus.COMPLETED
    assert res_upd.updated_coaching.follow_up_date == date(2027, 1, 10)
    assert rec_save["successes"]
    assert st.session_state.get(coach_mod.COACHING_PENDING_EDIT_RESET_KEY) is True

    # Simulate the post-save Streamlit rerun: pre-widget reset clears edit state & shows flash banner
    rec_rerun = _install_fake_widgets(monkeypatch)
    coach_mod.render_scorecard_coaching_section(
        projection=proj_with_rec,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert "coaching_edit_record_id" not in st.session_state
    assert coach_mod.COACHING_PENDING_EDIT_RESET_KEY not in st.session_state
    assert any("Updated coaching record" in s for s in rec_rerun["successes"])

    # Direct stale-version update raises PerformanceConflictError
    with pytest.raises(PerformanceConflictError):
        coach_mod.submit_update_coaching_record(
            coaching_id=created.coaching_id,
            expected_version=1,
            driver_key="scheduler:alex",
            projection=proj_with_rec,
            status=CoachingStatus.OPEN,
            auth_context=_MGR,
            session_factory=sf,
        )

    # UI stale-version conflict surfaces sanitized error banner cleanly
    st.session_state["coaching_edit_record_id"] = created.coaching_id
    st.session_state["coaching_edit_expected_version"] = 1
    st.session_state["coaching_edit_driver_key"] = "scheduler:alex"
    rec_conflict = _install_fake_widgets(
        monkeypatch,
        inputs={
            "coaching_edit_date": _TODAY,
            "coaching_edit_status": CoachingStatus.OPEN.value,
            "coaching_edit_has_follow_up": False,
            "coaching_edit_agreed_objectives": "Stale edit",
            "coaching_edit_manager_notes": "Stale note",
        },
        button_clicks={"coaching_edit_save_btn": True},
    )
    res_conflict = coach_mod.render_scorecard_coaching_section(
        projection=proj_with_rec,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_conflict is not None
    assert res_conflict.updated_coaching is None
    assert res_conflict.error_message is not None
    assert "updated by another session" in res_conflict.error_message.lower()
    assert rec_conflict["errors"]

    # Partial update (status only, current version=2) preserves manager_notes and follow_up_date
    partial_upd = coach_mod.submit_update_coaching_record(
        coaching_id=created.coaching_id,
        expected_version=2,
        driver_key="scheduler:alex",
        projection=proj_with_rec,
        status=CoachingStatus.IN_PROGRESS,
        auth_context=_MGR,
        session_factory=sf,
    )
    assert partial_upd.version == 3
    assert partial_upd.status is CoachingStatus.IN_PROGRESS
    assert partial_upd.manager_notes == "Updated private note"
    assert partial_upd.follow_up_date == date(2027, 1, 10)

    # Explicit follow_up_date=None clears follow_up_date while preserving manager_notes
    cleared_fu = coach_mod.submit_update_coaching_record(
        coaching_id=created.coaching_id,
        expected_version=3,
        driver_key="scheduler:alex",
        projection=proj_with_rec,
        follow_up_date=None,
        auth_context=_MGR,
        session_factory=sf,
    )
    assert cleared_fu.version == 4
    assert cleared_fu.follow_up_date is None
    assert cleared_fu.manager_notes == "Updated private note"


def test_standalone_frozen_review_remains_immutable_after_policy_target_change(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))

    # 1. Click standalone "Save Frozen Review" under default 390-minute (6h30) target
    _install_fake_widgets(
        monkeypatch,
        inputs={"scorecard_date_preset": "Last 14 days"},
        button_clicks={"coaching_save_frozen_review_btn": True},
    )
    res_save = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_save is not None
    assert res_save.coaching_result is not None
    assert res_save.coaching_result.saved_review_snapshot is not None
    snap = res_save.coaching_result.saved_review_snapshot
    assert snap.kpi_payload["policy"]["driving_target_minutes"] == 390
    orig_credited_pct = snap.kpi_payload["productivity"]["credited_drive_score_pct"]
    orig_target_att_pct = snap.kpi_payload["productivity"][
        "adjusted_target_attainment_pct"
    ]

    # 2. Mutate RankingPolicyConfigORM.driving_target_minutes to 420 (7h00)
    async def _change_target_to_420() -> None:
        async with sf() as db:
            row = (await db.execute(select(RankingPolicyConfigORM))).scalars().first()
            if row is None:
                db.add(RankingPolicyConfigORM(driving_target_minutes=420))
            else:
                row.driving_target_minutes = 420
            await db.commit()

    asyncio.run(_change_target_to_420())

    # 3. Reload Driver Scorecard & inspect comparison against the prior frozen review
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Last 14 days",
            "coaching_compare_snapshot_id": snap.snapshot_id,
        },
    )
    res_after = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_after is not None
    assert res_after.projection.productivity.driving_target_minutes == 420
    assert res_after.coaching_result is not None
    compared = res_after.coaching_result.compared_review_summary
    assert compared is not None
    assert compared.snapshot_id == snap.snapshot_id
    # Frozen review MUST display its exact original 390m (06:30) target & original KPIs!
    assert compared.driving_target_minutes == 390
    assert compared.driving_target_hm == "06:30"
    assert res_after.view_model.productivity.driving_target_minutes == 420
    assert res_after.view_model.productivity.driving_target_hm == "07:00"
    assert (
        res_after.projection.productivity.adjusted_target_attainment_pct
        != orig_target_att_pct
    )
    assert (
        res_after.projection.productivity.credited_drive_score_pct != orig_credited_pct
    )

    comp_df = coach_mod.build_frozen_review_comparison_df(
        res_after.projection.review_snapshots[0],
        res_after.projection,
    )
    target_row = comp_df.loc[comp_df["Metric"] == "Driving Target"].iloc[0]
    frozen_col = next(c for c in comp_df.columns if c.startswith("Frozen Review"))
    current_col = next(c for c in comp_df.columns if c.startswith("Current Scorecard"))
    assert "06:30" in str(target_row[frozen_col])
    assert "07:00" in str(target_row[current_col])


def test_attached_review_second_write_failure_rolls_back_atomically_with_sanitized_error(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))

    # Install real SQLite BEFORE INSERT trigger on performance_review_snapshots to abort 2nd write
    async def _install_abort_trigger() -> None:
        async with sf() as db:
            await db.execute(
                text(
                    "CREATE TRIGGER abort_review_snapshot "
                    "BEFORE INSERT ON performance_review_snapshots "
                    "BEGIN "
                    "SELECT RAISE(ABORT, 'postgres://secret_user:super_secret_pw@db.internal/prod snapshot failed'); "
                    "END;"
                )
            )
            await db.commit()

    asyncio.run(_install_abort_trigger())

    rec = _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Last 14 days",
            "coaching_date": _TODAY,
            "coaching_status": CoachingStatus.OPEN.value,
            "coaching_has_follow_up": True,
            "coaching_follow_up_date": date(2027, 1, 6),
            "coaching_agreed_objectives": "Atomic rollback objective",
            "coaching_manager_notes": "Private note that must not persist",
            "coaching_attach_review_snapshot": True,
        },
        button_clicks={"coaching_create_submit_btn": True},
    )
    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    assert res.coaching_result is not None
    assert res.coaching_result.created_coaching is None
    assert res.coaching_result.saved_review_snapshot is None
    assert res.coaching_result.error_message is not None
    assert rec["warnings"] or rec["errors"]

    # Verify zero secret/DSN leakage in all UI messages
    all_ui_text = " ".join(
        rec["warnings"] + rec["errors"] + [res.coaching_result.error_message]
    )
    assert "postgres://" not in all_ui_text
    assert "super_secret_pw" not in all_ui_text
    assert "secret_user" not in all_ui_text

    # Fresh SQLite check: 0 coaching records AND 0 review snapshots persisted!
    async def _count_rows() -> tuple[int, int]:
        async with sf() as db:
            c_rows = (await db.execute(select(DriverCoachingRecordORM))).scalars().all()
            s_rows = (
                (await db.execute(select(PerformanceReviewSnapshotORM))).scalars().all()
            )
            return len(c_rows), len(s_rows)

    assert asyncio.run(_count_rows()) == (0, 0)


def test_mid_form_driver_switch_clears_coaching_draft_and_blocks_stale_submit(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))

    # 1. Populate Alex's private coaching draft without submitting
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Last 14 days",
            "coaching_agreed_objectives": "ALEX_PRIVATE_OBJECTIVE_DRAFT",
            "coaching_manager_notes": "ALEX_CONFIDENTIAL_MANAGER_NOTE_DO_NOT_LEAK",
            "coaching_has_follow_up": True,
            "coaching_follow_up_date": date(2027, 1, 8),
            "coaching_status": CoachingStatus.IN_PROGRESS.value,
            "coaching_attach_review_snapshot": True,
        },
    )
    res_alex = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_alex is not None
    assert (
        st.session_state["coaching_manager_notes"]
        == "ALEX_CONFIDENTIAL_MANAGER_NOTE_DO_NOT_LEAK"
    )
    assert st.session_state["coaching_active_driver_key"] == "scheduler:alex"

    # 2. Switch active driver to Blake mid-form -> coaching_* draft MUST be cleared immediately!
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Last 14 days",
            "scorecard_driver_key": "scheduler:blake",
        },
    )
    res_blake = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_blake is not None
    assert res_blake.driver_key == "scheduler:blake"
    assert res_blake.coaching_result is not None
    assert res_blake.coaching_result.state_was_reset is True
    assert st.session_state["coaching_active_driver_key"] == "scheduler:blake"
    assert st.session_state.get("coaching_manager_notes", "") == ""
    assert st.session_state.get("coaching_agreed_objectives", "") == ""
    assert st.session_state.get("coaching_attach_review_snapshot", False) is False

    # 3. Attempting stale submit targeting Alex while viewing Blake MUST fail with 0 writes!
    with pytest.raises(ValueError, match="stale"):
        coach_mod.submit_create_coaching_record(
            driver_key="scheduler:alex",
            projection=res_blake.projection,
            coaching_date=_TODAY,
            agreed_objectives="ALEX_PRIVATE_OBJECTIVE_DRAFT",
            manager_notes="ALEX_CONFIDENTIAL_MANAGER_NOTE_DO_NOT_LEAK",
            auth_context=_MGR,
            session_factory=sf,
        )
    with pytest.raises(ValueError, match="stale"):
        coach_mod.submit_save_frozen_review(
            driver_key="scheduler:alex",
            projection=res_blake.projection,
            as_of_date=_TODAY,
            auth_context=_MGR,
            session_factory=sf,
        )

    async def _count_all() -> tuple[int, int]:
        async with sf() as db:
            c_rows = (await db.execute(select(DriverCoachingRecordORM))).scalars().all()
            s_rows = (
                (await db.execute(select(PerformanceReviewSnapshotORM))).scalars().all()
            )
            return len(c_rows), len(s_rows)

    assert asyncio.run(_count_all()) == (0, 0)


def test_coaching_degraded_db_disables_buttons_and_refuses_writes_with_zero_sql(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    win = DateWindow(date(2026, 12, 9), _TODAY)
    proj = sc_mod.load_driver_scorecard_projection(
        "scheduler:alex",
        window=win,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    st.session_state["db_read_error"] = True
    rec = _install_fake_widgets(
        monkeypatch,
        button_clicks={
            "coaching_create_submit_btn": True,
            "coaching_save_frozen_review_btn": True,
        },
    )

    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    res = coach_mod.render_scorecard_coaching_section(
        projection=proj,
        db_degraded=True,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    assert res.created_coaching is None
    assert res.saved_review_snapshot is None
    submit_buttons = {
        b["key"]: b["disabled"]
        for b in rec["buttons"]
        if b["key"] in ("coaching_create_submit_btn", "coaching_save_frozen_review_btn")
    }
    assert submit_buttons["coaching_create_submit_btn"] is True
    assert submit_buttons["coaching_save_frozen_review_btn"] is True

    with pytest.raises(RuntimeError, match="degraded"):
        coach_mod.submit_create_coaching_record(
            driver_key="scheduler:alex",
            projection=proj,
            coaching_date=_TODAY,
            agreed_objectives="Blocked objective",
            db_degraded=True,
            auth_context=_MGR,
            session_factory=sf,
        )
    with pytest.raises(RuntimeError, match="degraded"):
        coach_mod.submit_update_coaching_record(
            coaching_id=1,
            expected_version=1,
            driver_key="scheduler:alex",
            projection=proj,
            status=CoachingStatus.COMPLETED,
            db_degraded=True,
            auth_context=_MGR,
            session_factory=sf,
        )
    with pytest.raises(RuntimeError, match="degraded"):
        coach_mod.submit_save_frozen_review(
            driver_key="scheduler:alex",
            projection=proj,
            as_of_date=_TODAY,
            db_degraded=True,
            auth_context=_MGR,
            session_factory=sf,
        )

    assert sql_count == 0


# ---------------------------------------------------------------------------
# 7. Row 31b — Employee 1-on-1 Print Preview & One-Click HTML Download
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "auth_ctx"),
    [
        ("none_with_ambient_mgr", None),
        ("unauthenticated", _UNAUTH),
        ("driver_no_pin", _DRV_NO_PIN),
        ("driver_with_pin", _DRV_PIN),
    ],
)
def test_employee_print_section_fails_closed_before_sql(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    label: str,
    auth_ctx: AuthContext | None,
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    win = DateWindow(date(2026, 12, 9), _TODAY)
    proj = sc_mod.load_driver_scorecard_projection(
        "scheduler:alex",
        window=win,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    recorded = _install_fake_widgets(monkeypatch)
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    res = coach_mod.render_employee_print_section(
        projection=proj,
        auth_context=auth_ctx,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is None
    assert recorded["errors"], f"Expected auth error banner for {label}"
    assert not recorded["html_previews"]
    assert not recorded["download_buttons"]

    with pytest.raises(AuthorizationError):
        coach_mod.load_employee_print_document(
            driver_key="scheduler:alex",
            projection=proj,
            as_of_date=_TODAY,
            auth_context=auth_ctx,
            session_factory=sf,
        )

    assert sql_count == 0, f"Unexpected SQL executed for {label}"


def test_employee_print_preview_and_download_share_identical_task19_bytes_and_pass_canary_scan(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))

    # Seed private canaries: other driver in roster, DB coaching with private note & other-driver mention,
    # raw internal exception note, and ranking metadata
    async def _seed_canaries() -> None:
        async with sf() as db:
            db.add(
                DriverProfileORM(
                    name="CANARY_OTHER_DRIVER",
                    shift_type="Morning",
                    status="Active",
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                )
            )
            db.add(
                PerformanceExceptionORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=date(2026, 12, 17),
                    logical_shift_key="alex-d4",
                    category="other",
                    custom_reason="CANARY_RAW_REASON_INTERNAL",
                    notes="CANARY_RAW_REASON_NOTES CANARY_RANK_TIER CANARY_HARD_FLOOR",
                    is_excused=True,
                    exclude_from_attendance=False,
                    exclude_from_punctuality=False,
                    exclude_from_drive_time=False,
                    exclude_from_target_rate=False,
                    exclude_from_incomplete_rate=False,
                    is_active=True,
                    version=1,
                    created_by="fleet.manager@example.com",
                    updated_by="fleet.manager@example.com",
                )
            )
            await db.commit()

    asyncio.run(_seed_canaries())
    # Safe coaching objective (must appear in employee printout, minus manager_notes)
    asyncio.run(
        create_coaching_record(
            driver_identity="scheduler:alex",
            coaching_date=_TODAY,
            agreed_objectives="Keep 06:30 target consistency",
            manager_notes="CANARY_MGR_NOTE confidential private manager note",
            follow_up_date=date(2027, 1, 9),
            status=CoachingStatus.IN_PROGRESS,
            auth_context=_MGR,
            session_factory=sf,
        )
    )
    # Second coaching record mentioning another driver (must be redacted by Task 19!)
    asyncio.run(
        create_coaching_record(
            driver_identity="scheduler:alex",
            coaching_date=date(2026, 12, 18),
            agreed_objectives="Compare pace with CANARY_OTHER_DRIVER",
            manager_notes="CANARY_MGR_NOTE_2",
            status=CoachingStatus.OPEN,
            auth_context=_MGR,
            session_factory=sf,
        )
    )

    # Also seed an in-memory private draft note in session_state
    st.session_state["coaching_manager_notes"] = "CANARY_DRAFT_MGR_NOTE"

    rec = _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Last 14 days",
            "coaching_print_preview_open": True,
        },
    )
    res = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    assert res.print_result is not None
    assert res.print_result.document is not None
    assert res.print_result.preview_open is True
    assert len(rec["html_previews"]) == 1
    assert len(rec["download_buttons"]) == 1

    preview_html: str = rec["html_previews"][0]["html"]
    dl_btn = rec["download_buttons"][0]
    dl_bytes: bytes = dl_btn["data"]
    assert dl_btn["disabled"] is False
    assert dl_btn["mime"] == "text/html"
    assert str(dl_btn["file_name"]).endswith(".html")

    # Byte-for-byte identity against Task 19 export_employee_print_document!
    direct_doc = asyncio.run(
        export_employee_print_document(
            "scheduler:alex",
            window=res.window,
            as_of_date=_TODAY,
            review_date=_TODAY,
            auth_context=_MGR,
            session_factory=sf,
        )
    )
    assert preview_html.encode("utf-8") == dl_bytes
    assert dl_bytes == direct_doc.html_bytes

    # Positive printable content checks
    assert "Alex" in preview_html
    assert res.window.start_date.isoformat() in preview_html
    assert res.window.end_date.isoformat() in preview_html
    assert "Attendance" in preview_html
    assert "Productivity" in preview_html
    assert "Safety" in preview_html
    assert "Keep 06:30 target consistency" in preview_html
    assert "2027-01-09" in preview_html
    assert "In Progress" in preview_html
    assert "Hub Average" in preview_html or "Hub" in preview_html
    assert "@media print" in preview_html
    assert "Signature" in preview_html

    # Negative canary & security scan on BOTH preview HTML and downloaded bytes
    decoded_dl = dl_bytes.decode("utf-8")
    for surface in (preview_html, decoded_dl):
        for canary in (
            "CANARY_MGR_NOTE",
            "CANARY_DRAFT_MGR_NOTE",
            "CANARY_OTHER_DRIVER",
            "CANARY_RAW_REASON_INTERNAL",
            "CANARY_RAW_REASON_NOTES",
            "CANARY_RANK_TIER",
            "CANARY_HARD_FLOOR",
            "<script",
            "http://",
            "https://",
        ):
            assert canary not in surface, f"Leaked {canary!r} into employee printout"

    # Key namespace check + logout purge
    assert all(
        k.startswith(("scorecard_", "coaching_")) for k in rec["session_keys_written"]
    )
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    logout_manager(session_state=st.session_state)
    assert not any(
        str(k).startswith(("scorecard_", "coaching_")) for k in st.session_state
    )


def test_employee_print_preview_resets_on_driver_and_window_switch(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))

    # 1. Open preview for Alex in Last 14 days
    rec_alex = _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Last 14 days",
            "coaching_print_preview_open": True,
        },
    )
    res_alex = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_alex is not None
    assert res_alex.print_result is not None
    assert res_alex.print_result.preview_open is True
    assert len(rec_alex["html_previews"]) == 1
    alex_bytes = rec_alex["download_buttons"][0]["data"]
    assert b"Alex" in alex_bytes

    # 2. Switch to Last 60 days (same driver) -> preview toggle resets to False!
    rec_60 = _install_fake_widgets(
        monkeypatch,
        inputs={"scorecard_date_preset": "Last 60 days"},
    )
    res_60 = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_60 is not None
    assert res_60.print_result is not None
    assert res_60.print_result.preview_state_was_reset is True
    assert res_60.print_result.preview_open is False
    assert not rec_60["html_previews"]
    assert rec_60["download_buttons"][0]["data"] != alex_bytes

    # 3. Re-open preview for Alex, then switch driver to Blake -> preview resets & Blake gets Blake's bytes!
    st.session_state["coaching_print_preview_open"] = True
    rec_blake = _install_fake_widgets(
        monkeypatch,
        inputs={
            "scorecard_date_preset": "Last 60 days",
            "scorecard_driver_key": "scheduler:blake",
        },
    )
    res_blake = sc_mod.render_driver_scorecard_view(
        selected_driver_key="scheduler:alex",
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_blake is not None
    assert res_blake.driver_key == "scheduler:blake"
    assert res_blake.print_result is not None
    assert res_blake.print_result.preview_open is False
    assert not rec_blake["html_previews"]
    blake_bytes = rec_blake["download_buttons"][0]["data"]
    assert b"Blake" in blake_bytes
    assert b"Alex" not in blake_bytes


def test_employee_print_degraded_db_and_real_db_failure_disable_controls_with_sanitized_error(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_scorecard_fixture(sf))
    win = DateWindow(date(2026, 12, 9), _TODAY)
    proj = sc_mod.load_driver_scorecard_projection(
        "scheduler:alex",
        window=win,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    # 1. Degraded DB -> disabled controls and 0 SQL
    st.session_state["db_read_error"] = True
    rec_deg = _install_fake_widgets(
        monkeypatch,
        inputs={"coaching_print_preview_open": True},
    )
    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    res_deg = coach_mod.render_employee_print_section(
        projection=proj,
        db_degraded=True,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_deg is not None
    assert res_deg.document is None
    assert res_deg.preview_open is False
    assert not rec_deg["html_previews"]
    assert len(rec_deg["download_buttons"]) == 1
    assert rec_deg["download_buttons"][0]["disabled"] is True

    with pytest.raises(RuntimeError, match="degraded"):
        coach_mod.load_employee_print_document(
            driver_key="scheduler:alex",
            projection=proj,
            db_degraded=True,
            auth_context=_MGR,
            session_factory=sf,
        )
    assert sql_count == 0

    # 2. Real DB failure during export -> sanitized warning (zero DSN leak) and disabled controls
    st.session_state["db_read_error"] = False
    rec_err = _install_fake_widgets(
        monkeypatch,
        inputs={"coaching_print_preview_open": True},
    )

    def _broken_session_factory() -> Any:
        raise RuntimeError(
            "postgres://db_admin:top_secret_dsn_pw@neon.internal:5432/fleet_prod connection refused"
        )

    res_err = coach_mod.render_employee_print_section(
        projection=proj,
        db_degraded=False,
        auth_context=_MGR,
        session_factory=_broken_session_factory,
        as_of_date=_TODAY,
    )
    assert res_err is not None
    assert res_err.document is None
    assert res_err.error_message is not None
    assert not rec_err["html_previews"]
    assert len(rec_err["download_buttons"]) == 1
    assert rec_err["download_buttons"][0]["disabled"] is True
    combined_msgs = " ".join(
        rec_err["warnings"] + rec_err["errors"] + [res_err.error_message]
    )
    assert "postgres://" not in combined_msgs
    assert "top_secret_dsn_pw" not in combined_msgs
    assert "db_admin" not in combined_msgs


# ---------------------------------------------------------------------------
# 8. Real Streamlit 1.68.0 AppTest Regressions — Pre-Widget Pending Resets
# ---------------------------------------------------------------------------


def _run_scorecard_apptest_script(
    *,
    db_url_arg: str,
    selected_driver_key: str = "scheduler:alex",
    initial_window_days: int | None = 14,
) -> None:
    """Real Streamlit 1.68.0 AppTest harness for `render_driver_scorecard_view`."""
    import asyncio
    from contextlib import asynccontextmanager
    from datetime import date, timedelta

    from sqlalchemy import event as sa_event
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )
    from sqlalchemy.pool import NullPool

    from src.auth import AuthContext
    from src.performance_models import DateWindow
    from src.ui.driver_scorecard_view import render_driver_scorecard_view

    today = date(2026, 12, 22)
    initial_window = (
        DateWindow(today - timedelta(days=initial_window_days - 1), today)
        if initial_window_days is not None
        else None
    )

    @asynccontextmanager
    async def _session_cm():  # type: ignore[no-untyped-def]
        engine = create_async_engine(db_url_arg, poolclass=NullPool)

        @sa_event.listens_for(engine.sync_engine, "connect")
        def _on_connect(dbapi_connection, _conn_record):  # type: ignore[no-untyped-def]
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        factory = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
        try:
            async with factory() as session:
                yield session
        finally:
            await engine.dispose()

    mgr = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
    render_driver_scorecard_view(
        selected_driver_key=selected_driver_key,
        initial_window=initial_window,
        auth_context=mgr,
        session_factory=_session_cm,  # type: ignore[arg-type]
        as_of_date=today,
        async_runner=asyncio.run,
    )


def _setup_apptest_sqlite_db(
    tmp_path: Path, filename: str
) -> tuple[str, dict[str, int]]:
    db_file = tmp_path / filename
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _init() -> dict[str, int]:
        engine = create_async_engine(db_url)
        _enable_sqlite_fks(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
        try:
            return await _seed_scorecard_fixture(factory)
        finally:
            await engine.dispose()

    return db_url, asyncio.run(_init())


def test_apptest_create_coaching_then_toggle_print_preview_no_keyerror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real Streamlit 1.68.0 AppTest: create coaching -> reset form -> toggle Print Preview."""
    from streamlit.testing.v1 import AppTest

    monkeypatch.undo()
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url, _ = _setup_apptest_sqlite_db(tmp_path, "apptest_create_coaching.db")
    at = AppTest.from_function(
        _run_scorecard_apptest_script,
        kwargs={"db_url_arg": db_url},
        default_timeout=30,
    )
    at.run()
    assert at.exception == []

    # Fill create coaching form and submit
    at.text_area(key="coaching_agreed_objectives").set_value(
        "Hit 6h30 driving target on 4 of 5 shifts"
    )
    at.text_area(key="coaching_manager_notes").set_value(
        "Private follow-up note for Alex"
    )
    at.button(key="coaching_create_submit_btn").click().run()
    assert at.exception == []

    # Form fields must actually reset on rerun AND success notice must remain visible
    assert at.text_area(key="coaching_agreed_objectives").value == ""
    assert at.text_area(key="coaching_manager_notes").value == ""
    assert any("Saved coaching record" in s.value for s in at.success)

    # Next widget interaction (toggling Employee 1-on-1 Print Preview) must NOT raise KeyError!
    at.checkbox(key="coaching_print_preview_open").set_value(True).run()
    assert at.exception == []
    assert at.checkbox(key="coaching_print_preview_open").value is True


def test_apptest_edit_coaching_cancel_and_save_then_interact_no_keyerror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real Streamlit 1.68.0 AppTest: cancel and save coaching edit -> next widget interaction."""
    from streamlit.testing.v1 import AppTest

    monkeypatch.undo()
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url, _ = _setup_apptest_sqlite_db(tmp_path, "apptest_edit_coaching.db")

    # Seed one coaching record in the SQLite DB so Edit button renders
    async def _seed_coaching() -> int:
        engine = create_async_engine(db_url)
        _enable_sqlite_fks(engine)
        factory = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        try:
            rec, _ = await create_coaching_record(
                driver_identity="scheduler:alex",
                coaching_date=_TODAY,
                agreed_objectives="Initial coaching goal",
                manager_notes="Initial private manager note",
                status=CoachingStatus.OPEN,
                auth_context=_MGR,
                session_factory=factory,
            )
            assert rec.coaching_id is not None
            return int(rec.coaching_id)
        finally:
            await engine.dispose()

    coaching_id = asyncio.run(_seed_coaching())

    at = AppTest.from_function(
        _run_scorecard_apptest_script,
        kwargs={"db_url_arg": db_url},
        default_timeout=30,
    )
    at.run()
    assert at.exception == []

    # 1. Open edit -> Cancel edit -> interact with Print Preview checkbox (must NOT KeyError)
    at.button(key=f"coaching_edit_btn_{coaching_id}").click().run()
    assert at.exception == []
    assert at.text_area(key="coaching_edit_agreed_objectives").value == (
        "Initial coaching goal"
    )

    at.button(key="coaching_edit_cancel_btn").click().run()
    assert at.exception == []
    assert "coaching_edit_record_id" not in at.session_state

    at.checkbox(key="coaching_print_preview_open").set_value(True).run()
    assert at.exception == []

    # 2. Re-open edit -> Save edit -> verify success banner & closed edit form -> interact again
    at.button(key=f"coaching_edit_btn_{coaching_id}").click().run()
    assert at.exception == []
    at.text_area(key="coaching_edit_agreed_objectives").set_value(
        "Updated coaching goal after 1-on-1"
    )
    at.button(key="coaching_edit_save_btn").click().run()
    assert at.exception == []
    assert "coaching_edit_record_id" not in at.session_state
    assert any("Updated coaching record" in s.value for s in at.success)

    # Next widget interaction must NOT raise KeyError!
    at.checkbox(key="coaching_print_preview_open").set_value(False).run()
    assert at.exception == []


def test_apptest_shift_reason_cancel_and_save_then_interact_no_keyerror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real Streamlit 1.68.0 AppTest: cancel and save Shift Reason/Excuse -> next widget interaction."""
    from streamlit.testing.v1 import AppTest

    monkeypatch.undo()
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    db_url, _ = _setup_apptest_sqlite_db(tmp_path, "apptest_shift_reason.db")
    at = AppTest.from_function(
        _run_scorecard_apptest_script,
        kwargs={"db_url_arg": db_url},
        default_timeout=30,
    )
    at.run()
    assert at.exception == []

    # Locate the unexplained short shift button for alex-d4
    reason_btns = [
        b
        for b in at.button
        if b.key is not None and b.key.startswith("scorecard_add_reason_")
    ]
    assert reason_btns, "Expected at least one shift Add Reason / Excuse button"
    target_btn_key = reason_btns[0].key
    assert target_btn_key is not None

    # 1. Open Shift Reason form -> Cancel -> interact with Print Preview (must NOT KeyError)
    at.button(key=target_btn_key).click().run()
    assert at.exception == []
    assert "scorecard_reason_target" in at.session_state

    at.button(key="scorecard_reason_cancel").click().run()
    assert at.exception == []
    assert "scorecard_reason_target" not in at.session_state

    at.checkbox(key="coaching_print_preview_open").set_value(True).run()
    assert at.exception == []

    # 2. Re-open Shift Reason form -> Save -> verify reset & success banner -> interact again
    at.button(key=target_btn_key).click().run()
    assert at.exception == []
    at.text_area(key="scorecard_reason_notes").set_value(
        "Confirmed vehicle check delay"
    )
    at.button(key="scorecard_reason_submit").click().run()
    assert at.exception == []
    assert "scorecard_reason_target" not in at.session_state
    assert any("Saved exception for shift" in s.value for s in at.success)

    # Next widget interaction must NOT raise KeyError!
    at.checkbox(key="coaching_print_preview_open").set_value(False).run()
    assert at.exception == []
