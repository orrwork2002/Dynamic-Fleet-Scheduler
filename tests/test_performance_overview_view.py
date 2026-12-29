"""Tests for Manager-only Hub Performance Overview view (`src/ui/performance_overview_view.py`, Row 29a).

Executes against real async SQLite and real `src/performance_service.load_hub_overview`,
mocking only the Streamlit UI widget boundary.
"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Self
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event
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
    SamsaraDriverSummaryORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    TardinessRecordORM,
    VehicleSpecORM,
)
from src.performance_engine import (
    SPEEDING_EXACT_LABEL,
    SPEEDING_UNAVAILABLE_LABEL,
    DailyTrendPointDTO,
)
from src.performance_models import (
    DataCoverageDTO,
    DateWindow,
    HubOverviewProjection,
    IdentityDecision,
    IdentityResolutionAction,
    PeriodDeltaDTO,
    SpeedingProvenance,
)
from src.samsara_csv import RawCsvUpload
from src.samsara_import_service import (
    SamsaraImportAcknowledgement,
    commit_samsara_import,
)
from src.samsara_preview import build_samsara_import_preview
from src.ui import performance_overview_view as ov_mod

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
    db_file = tmp_path / "perf_overview_test.db"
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
    monkeypatch.setattr(ov_mod, "run_async", lambda coro: asyncio.run(coro))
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
        "captions": [],
        "subheaders": [],
        "buttons": [],
        "dataframes": [],
        "metrics": [],
        "line_charts": [],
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
    monkeypatch.setattr(st, "markdown", lambda *_a, **_kw: None)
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
    monkeypatch.setattr(
        st,
        "line_chart",
        lambda data, **_kw: recorded["line_charts"].append(data.copy()),
    )

    def _record_key(key: str | None, val: Any) -> None:
        if key:
            st.session_state[key] = val
            recorded["session_keys_written"].append(key)

    def _fake_checkbox(label: str, value: bool = False, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        res = bool(values[key]) if key in values else bool(value)
        _record_key(kw.get("key"), res)
        return res

    def _fake_radio(label: str, options: list[Any], index: int = 0, **kw: Any) -> Any:
        key = str(kw.get("key") or label)
        res = values[key] if key in values else options[index]
        _record_key(kw.get("key"), res)
        return res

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

    def _fake_text_input(label: str, value: str = "", **kw: Any) -> str:
        key = str(kw.get("key") or label)
        res = str(values[key]) if key in values else value
        _record_key(kw.get("key"), res)
        return res

    def _fake_date_input(label: str, value: date | None = None, **kw: Any) -> date:
        key = str(kw.get("key") or label)
        res = values.get(key, value)
        assert isinstance(res, date)
        _record_key(kw.get("key"), res)
        return res

    def _fake_button(label: str, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        disabled = bool(kw.get("disabled", False))
        recorded["buttons"].append({"label": label, "key": key, "disabled": disabled})
        return bool(clicks.get(key, False)) and not disabled

    monkeypatch.setattr(st, "checkbox", _fake_checkbox)
    monkeypatch.setattr(st, "radio", _fake_radio)
    monkeypatch.setattr(st, "selectbox", _fake_selectbox)
    monkeypatch.setattr(st, "text_input", _fake_text_input)
    monkeypatch.setattr(st, "date_input", _fake_date_input)
    monkeypatch.setattr(st, "button", _fake_button)
    return recorded


def _pt_utc(d: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(d, time(hour, minute), tzinfo=_PT_TZ).astimezone(UTC)


async def _seed_overview_fixture(
    factory: async_sessionmaker[AsyncSession],
) -> dict[str, int]:
    """Seeds active AM/PM roster drivers and archived AM/PM/similar-name drivers."""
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
                    name="Alex M",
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
            window_start_date=date(2026, 11, 1),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["shifts.csv"],
            file_sha256_hashes_json={"shifts.csv": "sha-29a"},
            content_set_digest="digest_overview_29a",
            preview_digest="preview_overview_29a",
            inserted_shift_count=7,
            actor="fleet.manager@example.com",
            committed_at=_pt_utc(date(2026, 12, 22), 16, 0),
        )
        db.add(batch)
        await db.flush()

        arch_am = PerformanceArchivedDriverORM(
            display_label="Devon Arch",
            normalized_label="devon arch",
            samsara_driver_id="samsara-devon",
            created_by="fleet.manager@example.com",
        )
        arch_pm = PerformanceArchivedDriverORM(
            display_label="Alex Legacy",
            normalized_label="alex legacy",
            samsara_driver_id="samsara-alex-leg",
            created_by="fleet.manager@example.com",
        )
        db.add_all([arch_am, arch_pm])
        await db.flush()

        # Scheduled assignments & attendance for Alex (2 shifts, 1 tardy) and Blake (2 shifts, 0 tardies)
        # Alex M has NO scheduled/attendance records -> on_time_pct=None, reliability=None
        d1 = date(2026, 12, 18)
        d2 = date(2026, 12, 19)
        d_old_45 = date(2026, 11, 10)  # inside 60d window, outside 14d/30d window
        db.add_all(
            [
                AssignmentRecordORM(
                    day_idx=5,
                    week_num=1,
                    day_label="Fri",
                    calendar_date=d1.isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                ),
                AssignmentRecordORM(
                    day_idx=6,
                    week_num=1,
                    day_label="Sat",
                    calendar_date=d2.isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                ),
                TardinessRecordORM(
                    week_of="2026-12-13",
                    day_idx=5,
                    day_label="Fri",
                    calendar_date=d1.isoformat(),
                    vehicle="101",
                    shift="Morning",
                    driver="Alex",
                    minutes_late=12,
                    is_excused=False,
                    incident_category="unexcused_tardy",
                ),
                AssignmentRecordORM(
                    day_idx=5,
                    week_num=1,
                    day_label="Fri",
                    calendar_date=d1.isoformat(),
                    vehicle="101",
                    shift="Afternoon",
                    driver="Blake",
                ),
                AssignmentRecordORM(
                    day_idx=6,
                    week_num=1,
                    day_label="Sat",
                    calendar_date=d2.isoformat(),
                    vehicle="101",
                    shift="Afternoon",
                    driver="Blake",
                ),
                CallOutRecordORM(
                    week_of="2026-12-13",
                    day_idx=6,
                    day_label="Sat",
                    calendar_date=d2.isoformat(),
                    vehicle="101",
                    shift="Afternoon",
                    driver="Blake",
                    is_excused=False,
                    incident_category="unexcused_callout",
                ),
            ]
        )

        # Shift records:
        # - Alex (active Morning): even with a 12:30 PT start, stays Morning via DriverProfile.shift_type!
        # - Alex M (active Morning): missing speed_tracked_seconds & incomplete duty -> pooled_speeding_pct=None, avg_on_duty_seconds=None
        # - Blake (active Afternoon): 2 shifts, highest drive time
        # - Devon Arch (archived): 07:30 PT (< 12:00 cutoff -> Morning!)
        # - Alex Legacy (archived): 13:15 PT (>= 12:00 cutoff -> Afternoon!), also 1 shift 45 days ago
        db.add_all(
            [
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=d1,
                    natural_shift_key="alex-d1",
                    driving_seconds=21_600,  # 6h00m
                    break_seconds=1_800,
                    on_duty_seconds=25_200,
                    speeding_seconds=120,
                    speed_tracked_seconds=20_000,
                    on_duty_start_at=_pt_utc(d1, 12, 30),
                    first_drive_departure_at=_pt_utc(d1, 12, 40),
                    last_drive_return_at=_pt_utc(d1, 19, 10),
                    off_duty_at=_pt_utc(d1, 19, 30),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex",
                    shift_date=d2,
                    natural_shift_key="alex-d2",
                    driving_seconds=23_400,  # 6h30m -> avg 22500s
                    break_seconds=1_800,
                    on_duty_seconds=27_000,
                    speeding_seconds=80,
                    speed_tracked_seconds=20_000,
                    on_duty_start_at=_pt_utc(d2, 6, 0),
                    first_drive_departure_at=_pt_utc(d2, 6, 10),
                    last_drive_return_at=_pt_utc(d2, 13, 10),
                    off_duty_at=_pt_utc(d2, 13, 30),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:alex m",
                    shift_date=d1,
                    natural_shift_key="alexm-d1",
                    driving_seconds=18_000,  # 5h00m
                    break_seconds=1_200,
                    on_duty_seconds=None,
                    speeding_seconds=60,
                    speed_tracked_seconds=None,
                    on_duty_start_at=_pt_utc(d1, 6, 15),
                    first_drive_departure_at=_pt_utc(d1, 6, 25),
                    duty_record_incomplete=True,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key="scheduler:blake",
                    shift_date=d1,
                    natural_shift_key="blake-d1",
                    driving_seconds=25_200,  # 7h00m
                    break_seconds=1_800,
                    on_duty_seconds=28_800,
                    speeding_seconds=400,
                    speed_tracked_seconds=20_000,
                    on_duty_start_at=_pt_utc(d1, 14, 30),
                    first_drive_departure_at=_pt_utc(d1, 14, 40),
                    last_drive_return_at=_pt_utc(d1, 22, 10),
                    off_duty_at=_pt_utc(d1, 22, 30),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key=f"archived:{arch_am.id}",
                    shift_date=d1,
                    natural_shift_key="devon-d1",
                    driving_seconds=19_800,  # 5h30m
                    break_seconds=1_500,
                    on_duty_seconds=23_400,
                    speeding_seconds=0,
                    speed_tracked_seconds=19_800,
                    on_duty_start_at=_pt_utc(d1, 7, 30),
                    first_drive_departure_at=_pt_utc(d1, 7, 45),
                    last_drive_return_at=_pt_utc(d1, 13, 45),
                    off_duty_at=_pt_utc(d1, 14, 0),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key=f"archived:{arch_pm.id}",
                    shift_date=d1,
                    natural_shift_key="alexleg-d1",
                    driving_seconds=20_400,  # 5h40m
                    break_seconds=1_500,
                    on_duty_seconds=24_000,
                    speeding_seconds=300,
                    speed_tracked_seconds=None,
                    on_duty_start_at=_pt_utc(d1, 13, 15),
                    first_drive_departure_at=_pt_utc(d1, 13, 25),
                    last_drive_return_at=_pt_utc(d1, 19, 30),
                    off_duty_at=_pt_utc(d1, 19, 55),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
                SamsaraShiftRecordORM(
                    canonical_driver_key=f"archived:{arch_pm.id}",
                    shift_date=d_old_45,
                    natural_shift_key="alexleg-old45",
                    driving_seconds=21_600,
                    break_seconds=1_500,
                    on_duty_seconds=25_200,
                    speeding_seconds=100,
                    speed_tracked_seconds=None,
                    on_duty_start_at=_pt_utc(d_old_45, 13, 15),
                    first_drive_departure_at=_pt_utc(d_old_45, 13, 25),
                    last_drive_return_at=_pt_utc(d_old_45, 19, 55),
                    off_duty_at=_pt_utc(d_old_45, 20, 15),
                    duty_record_incomplete=False,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                ),
            ]
        )
        await db.commit()
        return {"arch_am_id": int(arch_am.id), "arch_pm_id": int(arch_pm.id)}


# ---------------------------------------------------------------------------
# 1. Layer Boundaries & Session Key Hygiene
# ---------------------------------------------------------------------------


def test_overview_view_has_no_raw_sqlalchemy_imports() -> None:
    source_path = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "ui"
        / "performance_overview_view.py"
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


def test_overview_session_keys_use_only_perf_overview_prefix_and_purge_on_logout(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_overview_fixture(sf))
    recorded = _install_fake_widgets(monkeypatch)

    result = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    assert result is not None
    written_keys = recorded["session_keys_written"]
    assert written_keys
    assert all(k.startswith("perf_overview_") for k in written_keys)

    # Logout must scrub all perf_overview_* keys
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    logout_manager(session_state=st.session_state)
    assert not any(str(k).startswith("perf_overview_") for k in st.session_state)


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
def test_overview_fails_closed_before_any_sql_for_non_managers(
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

    with pytest.raises(AuthorizationError):
        ov_mod.load_overview_projection(
            window=DateWindow(date(2026, 12, 9), date(2026, 12, 22)),
            auth_context=auth_ctx,
            session_factory=sf,
            as_of_date=_TODAY,
        )
    assert sql_count == 0, f"Unexpected SQL executed for {label}"

    recorded = _install_fake_widgets(monkeypatch)
    res = ov_mod.render_performance_overview_view(
        auth_context=auth_ctx,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is None
    assert sql_count == 0, f"Unexpected SQL executed during render for {label}"
    assert len(recorded["errors"]) == 1
    assert "Manager authorization" in recorded["errors"][0]
    assert recorded["dataframes"] == []
    assert recorded["buttons"] == []


# ---------------------------------------------------------------------------
# 3. Degraded DB Safety (Zero Secret/URL Leaks)
# ---------------------------------------------------------------------------


def test_overview_degraded_db_flag_renders_sanitized_banner_without_sql(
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
    res = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is None
    assert sql_count == 0
    assert any("degraded" in w.lower() for w in recorded["warnings"])
    assert recorded["dataframes"] == []


def test_overview_db_exception_renders_sanitized_error_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_dsn = "postgresql+asyncpg://admin:SuperSecretPass99@db.neon.tech:5432/fleet?sslmode=require"

    class _BrokenSessionFactory:
        def __call__(self) -> Any:
            raise RuntimeError(f"Connection failed for DATABASE_URL={secret_dsn}")

    recorded = _install_fake_widgets(monkeypatch)
    res = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=_BrokenSessionFactory(),  # type: ignore[arg-type]
        as_of_date=_TODAY,
    )
    assert res is None
    combined_msgs = " ".join(recorded["errors"] + recorded["warnings"])
    assert combined_msgs
    assert "SuperSecretPass99" not in combined_msgs
    assert "postgresql" not in combined_msgs.lower()
    assert "DATABASE_URL" not in combined_msgs


# ---------------------------------------------------------------------------
# 4. Date Presets & Custom Range Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("preset", "expected_days", "expected_start"),
    [
        ("14", 14, date(2026, 12, 9)),
        ("30", 30, date(2026, 11, 23)),
        ("60", 60, date(2026, 10, 24)),
        ("90", 90, date(2026, 9, 24)),
    ],
)
def test_resolve_overview_date_window_presets(
    preset: str,
    expected_days: int,
    expected_start: date,
) -> None:
    win = ov_mod.resolve_overview_date_window(preset, today=_TODAY)
    assert win == DateWindow(start_date=expected_start, end_date=_TODAY)
    assert win.num_days == expected_days


def test_overview_default_preset_is_60_days_and_presets_change_loaded_counts(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_overview_fixture(sf))
    arch_pm_key = f"archived:{ids['arch_pm_id']}"

    # Default render uses 60-day window (includes Alex Legacy shift from 45 days ago -> 2 shifts)
    rec_60 = _install_fake_widgets(monkeypatch)
    res_60 = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_60 is not None
    assert res_60.window == DateWindow(date(2026, 10, 24), _TODAY)
    df_60: pd.DataFrame = rec_60["dataframes"][0]
    row_60 = df_60.loc[df_60["Driver"] == "Alex Legacy"].iloc[0]
    assert int(row_60["Shifts"]) == 2

    # 14-day preset excludes the shift from 45 days ago -> 1 shift for Alex Legacy
    rec_14 = _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_date_preset": "Last 14 days"},
    )
    res_14 = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_14 is not None
    assert res_14.window == DateWindow(date(2026, 12, 9), _TODAY)
    assert arch_pm_key in res_14.visible_driver_keys
    df_14: pd.DataFrame = rec_14["dataframes"][0]
    row_14 = df_14.loc[df_14["Driver"] == "Alex Legacy"].iloc[0]
    assert int(row_14["Shifts"]) == 1


def test_overview_custom_date_range_valid_and_inverted_rejection(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_overview_fixture(sf))

    # Valid custom window covering only d_old_45 (2026-11-10)
    rec_ok = _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_overview_date_preset": "Custom range",
            "perf_overview_custom_start": date(2026, 11, 1),
            "perf_overview_custom_end": date(2026, 11, 15),
        },
    )
    res_ok = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_ok is not None
    assert res_ok.window == DateWindow(date(2026, 11, 1), date(2026, 11, 15))
    assert list(rec_ok["dataframes"][0]["Driver"]) == ["Alex Legacy"]

    # Inverted custom range must fail cleanly BEFORE any SQL
    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    rec_bad = _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_overview_date_preset": "Custom range",
            "perf_overview_custom_start": date(2026, 12, 20),
            "perf_overview_custom_end": date(2026, 12, 10),
        },
    )
    res_bad = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_bad is None
    assert sql_count == 0
    assert any("start date" in err.lower() for err in rec_bad["errors"])


# ---------------------------------------------------------------------------
# 5. AM/PM Roster vs Archived Cutoff, Population Toggle, Search & Sorting
# ---------------------------------------------------------------------------


def test_overview_shift_filtering_active_roster_vs_archived_noon_cutoff(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_overview_fixture(sf))
    arch_am_key = f"archived:{ids['arch_am_id']}"
    arch_pm_key = f"archived:{ids['arch_pm_id']}"

    # AM filter: includes Alex (active Morning even w/ 12:30 PT shift), Alex M, Devon Arch (<12:00 PT)
    rec_am = _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_shift_filter": "AM"},
    )
    res_am = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_am is not None
    assert set(res_am.visible_driver_keys) == {
        "scheduler:alex",
        "scheduler:alex m",
        arch_am_key,
    }
    df_am: pd.DataFrame = rec_am["dataframes"][0]
    assert (
        df_am.loc[df_am["Driver"] == "Devon Arch", "Status"].iloc[0]
        == "Archived / Inactive"
    )
    assert df_am.loc[df_am["Driver"] == "Alex", "Status"].iloc[0] == "Active"

    # PM filter: includes Blake (active Afternoon) and Alex Legacy (>=12:00 PT archived)
    _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_shift_filter": "PM"},
    )
    res_pm = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_pm is not None
    assert set(res_pm.visible_driver_keys) == {"scheduler:blake", arch_pm_key}


def test_overview_inactive_archived_toggle_hides_and_shows_archived_drivers(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_overview_fixture(sf))
    arch_am_key = f"archived:{ids['arch_am_id']}"
    arch_pm_key = f"archived:{ids['arch_pm_id']}"

    # Active-only mode excludes archived drivers cleanly without promoting them
    _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_include_inactive": False},
    )
    res_active_only = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_active_only is not None
    assert set(res_active_only.visible_driver_keys) == {
        "scheduler:alex",
        "scheduler:alex m",
        "scheduler:blake",
    }
    assert arch_am_key not in res_active_only.visible_driver_keys
    assert arch_pm_key not in res_active_only.visible_driver_keys


def test_overview_search_and_empty_search_graceful_handling(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_overview_fixture(sf))
    arch_pm_key = f"archived:{ids['arch_pm_id']}"

    _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_search_query": "  aLeX  "},
    )
    res_alex = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_alex is not None
    assert set(res_alex.visible_driver_keys) == {
        "scheduler:alex",
        "scheduler:alex m",
        arch_pm_key,
    }

    rec_empty = _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_search_query": "NoSuchDriverXYZ"},
    )
    res_empty = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_empty is not None
    assert res_empty.visible_driver_keys == ()
    assert res_empty.selected_driver_key is None
    assert any("no drivers match" in msg.lower() for msg in rec_empty["infos"])


@pytest.mark.parametrize("sort_asc", [True, False])
@pytest.mark.parametrize(
    "sort_by",
    [
        "adjusted_avg_driving_seconds",
        "pooled_speeding_pct",
        "on_time_pct",
        "attendance_reliability_pct",
        "avg_on_duty_seconds",
    ],
)
def test_overview_sorting_places_none_at_bottom_for_both_directions(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    sort_by: str,
    sort_asc: bool,
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_overview_fixture(sf))

    _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_overview_sort_by": sort_by,
            "perf_overview_sort_asc": sort_asc,
        },
    )
    res = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    assert len(res.visible_driver_keys) == 5

    # Verify via pure helper against real projection rows that None metrics are strictly last
    proj = ov_mod.load_overview_projection(
        window=res.window,
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    sorted_rows = ov_mod.filter_and_sort_overview_rows(
        proj.rows,
        sort_by=sort_by,
        sort_ascending=sort_asc,
    )
    assert (
        tuple(r.driver_identity.canonical_key for r in sorted_rows)
        == res.visible_driver_keys
    )

    vals = [getattr(r, sort_by) for r in sorted_rows]
    seen_none = False
    non_nulls: list[float] = []
    for v in vals:
        if v is None:
            seen_none = True
        else:
            assert not seen_none, (
                f"Non-null {v} appeared after None for {sort_by} asc={sort_asc}"
            )
            non_nulls.append(float(v))
    assert non_nulls == sorted(non_nulls, reverse=not sort_asc)


def test_overview_shift_type_sorting_orders_am_pm_and_keeps_none_last(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    from src.performance_models import CanonicalDriverIdentity, HubOverviewRowDTO

    def _row(key_name: str, shift_type: str | None) -> HubOverviewRowDTO:
        return HubOverviewRowDTO(
            driver_identity=CanonicalDriverIdentity.for_scheduler(key_name),
            shift_type=shift_type,
            is_active_roster=True,
            total_shifts=1,
            raw_avg_driving_seconds=21_600.0,
            adjusted_avg_driving_seconds=21_600.0,
            credited_drive_score_pct=90.0,
            avg_on_duty_seconds=24_000.0,
            duty_eligible_n=1,
            avg_break_seconds=1_800.0,
            pooled_speeding_pct=0.0,
            speeding_provenance=SpeedingProvenance.EXACT_SHIFT,
            on_time_pct=100.0,
            attendance_reliability_pct=100.0,
            target_attainment_pct=100.0,
        )

    sample = (
        _row("Unk", None),
        _row("PmDrv", "Afternoon"),
        _row("AmDrv", "Morning"),
    )
    asc_rows = ov_mod.filter_and_sort_overview_rows(
        sample, sort_by="shift_type", sort_ascending=True
    )
    assert [r.shift_type for r in asc_rows] == ["Morning", "Afternoon", None]

    desc_rows = ov_mod.filter_and_sort_overview_rows(
        sample, sort_by="shift_type", sort_ascending=False
    )
    assert [r.shift_type for r in desc_rows] == ["Afternoon", "Morning", None]

    # Full SQLite render check with Morning (AM) before Afternoon (PM) when ascending
    _, sf = sqlite_env
    asyncio.run(_seed_overview_fixture(sf))
    rec_asc = _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_sort_by": "shift_type", "perf_overview_sort_asc": True},
    )
    res_asc = ov_mod.render_performance_overview_view(
        auth_context=_MGR, session_factory=sf, as_of_date=_TODAY
    )
    assert res_asc is not None
    assert list(rec_asc["dataframes"][0]["Shift"]) == ["AM", "AM", "AM", "PM", "PM"]

    rec_desc = _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_sort_by": "shift_type", "perf_overview_sort_asc": False},
    )
    res_desc = ov_mod.render_performance_overview_view(
        auth_context=_MGR, session_factory=sf, as_of_date=_TODAY
    )
    assert res_desc is not None
    assert list(rec_desc["dataframes"][0]["Shift"]) == ["PM", "PM", "AM", "AM", "AM"]


# ---------------------------------------------------------------------------
# 6. Exact Driver Selection Under Active Filters & Sorting
# ---------------------------------------------------------------------------


def test_overview_driver_selection_returns_exact_canonical_key_under_filter_and_sort(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    ids = asyncio.run(_seed_overview_fixture(sf))
    arch_pm_key = f"archived:{ids['arch_pm_id']}"

    # 1. No click -> selected_driver_key is None
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_overview_search_query": "alex",
            "perf_overview_sort_by": "adjusted_avg_driving_seconds",
            "perf_overview_sort_asc": False,
        },
    )
    res_idle = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_idle is not None
    assert res_idle.selected_driver_key is None
    # Descending avg drive time among Alex* drivers: Alex (22500s) > Alex Legacy (21000s) > Alex M (18000s)
    assert res_idle.visible_driver_keys == (
        "scheduler:alex",
        arch_pm_key,
        "scheduler:alex m",
    )

    # 2. Clicking Open button on the filtered/sorted row returns exact archived canonical key
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_overview_search_query": "alex",
            "perf_overview_sort_by": "adjusted_avg_driving_seconds",
            "perf_overview_sort_asc": False,
            "perf_overview_selected_driver_key": arch_pm_key,
        },
        button_clicks={"perf_overview_btn_open_scorecard": True},
    )
    res_btn = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_btn is not None
    assert res_btn.selected_driver_key == arch_pm_key

    # 3. Clicking per-row button for "Alex M" returns "scheduler:alex m" even if selectbox held another driver
    _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_overview_search_query": "alex",
            "perf_overview_sort_by": "adjusted_avg_driving_seconds",
            "perf_overview_sort_asc": False,
            "perf_overview_selected_driver_key": "scheduler:alex",
        },
        button_clicks={"perf_overview_open_row_scheduler:alex m": True},
    )
    res_row = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_row is not None
    assert res_row.selected_driver_key == "scheduler:alex m"


def test_overview_stale_selected_driver_not_returned_when_filtered_out(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_overview_fixture(sf))

    # Session holds Blake, but filter is switched to AM (Blake is not visible)
    st.session_state["perf_overview_selected_driver_key"] = "scheduler:blake"
    rec = _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_shift_filter": "AM"},
        button_clicks={"perf_overview_btn_open_scorecard": True},
    )
    res = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    assert "scheduler:blake" not in res.visible_driver_keys
    # Clamped safely to a visible AM driver rather than returning filtered-out Blake
    assert res.selected_driver_key in res.visible_driver_keys
    assert res.selected_driver_key != "scheduler:blake"
    assert (
        "scheduler:blake"
        not in rec["selectboxes"]["perf_overview_selected_driver_key"]["options"]
    )


def test_build_overview_comparison_df_formats_missing_and_active_statuses() -> None:
    """Pure table formatter smoke check for active vs archived and missing metric dashes."""
    from src.performance_models import CanonicalDriverIdentity, HubOverviewRowDTO

    rows = (
        HubOverviewRowDTO(
            driver_identity=CanonicalDriverIdentity.for_archived(9, "Sam Archived"),
            shift_type="Afternoon",
            is_active_roster=False,
            total_shifts=2,
            raw_avg_driving_seconds=21_600.0,
            adjusted_avg_driving_seconds=21_600.0,
            credited_drive_score_pct=92.3,
            avg_on_duty_seconds=None,
            duty_eligible_n=0,
            avg_break_seconds=1_800.0,
            pooled_speeding_pct=None,
            speeding_provenance=SpeedingProvenance.UNAVAILABLE,
            on_time_pct=None,
            attendance_reliability_pct=None,
            target_attainment_pct=50.0,
            short_shift_count=1,
            exception_count=0,
        ),
    )
    df = ov_mod.build_overview_comparison_df(rows)
    assert list(df["Driver"]) == ["Sam Archived"]
    assert list(df["Status"]) == ["Archived / Inactive"]
    assert list(df["Shift"]) == ["PM"]
    assert list(df["Avg Drive (Adj)"]) == ["06:00"]
    assert list(df["Avg On-Duty"]) == ["—"]
    assert list(df["On-Time %"]) == ["—"]
    assert list(df["Speeding %"]) == ["Unavailable"]


# ---------------------------------------------------------------------------
# 7. Row 29b: Hub Period KPIs (>24h), Pooled Speeding, Deltas, Coverage & Trends
# ---------------------------------------------------------------------------


async def _seed_real_104_shift_kit_via_import(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """Seeds active Fixture Driver 01..17 and commits real `tests/fixtures/scorecards/` CSVs."""
    from src.models import DriverProfile

    fixture_dir = Path(__file__).resolve().parent / "fixtures" / "scorecards"
    uploads = [
        RawCsvUpload(name, (fixture_dir / name).read_bytes())
        for name in ("drivers.csv", "shifts.csv", "hub.csv")
    ]
    driver_profiles = [
        DriverProfile(
            name=f"Fixture Driver {i:02d}",
            shift_type="Morning" if i <= 9 else "Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            hard_min_wkly=2,
        )
        for i in range(1, 18)
    ]

    async with factory() as db:
        db.add_all(
            [
                DriverProfileORM(
                    name=d.name,
                    shift_type=d.shift_type,
                    status=d.status,
                    avail_days_per_wk=d.avail_days_per_wk,
                    min_wkly=d.min_wkly,
                    max_wkly=d.max_wkly,
                    target_2wk=d.target_2wk,
                    target_w1=d.target_w1,
                    target_w2=d.target_w2,
                    hard_min_wkly=d.hard_min_wkly,
                )
                for d in driver_profiles
            ]
        )
        await db.commit()

    decisions = [
        IdentityDecision(
            source_identity_key=f"id:D{i:02d}",
            action=IdentityResolutionAction.MAP,
            target_scheduler_driver_name=f"Fixture Driver {i:02d}",
            external_samsara_id=f"D{i:02d}",
        )
        for i in range(1, 18)
    ] + [
        IdentityDecision(
            source_identity_key="id:D18",
            action=IdentityResolutionAction.ARCHIVE,
            archived_display_label="Fixture Driver 18",
            external_samsara_id="D18",
        )
    ]
    kit_window = DateWindow(date(2026, 12, 9), date(2026, 12, 22))
    preview_bundle = await build_samsara_import_preview(
        uploads,
        auth_context=_MGR,
        selected_window=kit_window,
        identity_decisions=decisions,
        drivers=driver_profiles,
        as_of_date=_TODAY,
        session_factory=factory,
    )
    assert not preview_bundle.preview.is_blocked
    await commit_samsara_import(
        uploads,
        acknowledgement=SamsaraImportAcknowledgement(
            reviewed_preview_fingerprint=preview_bundle.preview.preview_fingerprint,
            explicitly_acknowledged=bool(preview_bundle.preview.requires_yellow_ack),
            acknowledged_yellow_issue_ids=preview_bundle.preview.yellow_issue_ids,
        ),
        auth_context=_MGR,
        selected_window=kit_window,
        identity_decisions=decisions,
        drivers=driver_profiles,
        as_of_date=_TODAY,
        session_factory=factory,
    )


async def _seed_104_shift_kit_fixture(
    factory: async_sessionmaker[AsyncSession],
    *,
    include_prior_period: bool = False,
    omit_speed_tracked: bool = False,
) -> None:
    """Seeds the canonical 104-shift / 99-duty kit fixture across 18 drivers."""
    drive_minutes_list: list[int] = (
        [210] * 9
        + [314] * 15
        + [370] * 1
        + [375] * 27
        + [380] * 1
        + [395] * 41
        + [420] * 10
    )
    assert len(drive_minutes_list) == 104
    missing_duty_targets = [210, 375, 375, 380, 395]
    base_date = date(2026, 12, 9)

    async with factory() as db:
        drivers = [
            DriverProfileORM(
                name=f"D{i:02d}",
                shift_type="Morning" if i <= 9 else "Afternoon",
                status="Active",
                avail_days_per_wk=5,
                min_wkly=3,
                max_wkly=5,
                target_2wk=8,
                target_w1=4,
                target_w2=4,
                hard_min_wkly=2,
            )
            for i in range(1, 19)
        ]
        db.add_all(drivers)
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=date(2026, 12, 9),
            window_end_date=date(2026, 12, 22),
            source_basenames_json=["shifts.csv"],
            file_sha256_hashes_json={"shifts.csv": "sha-104"},
            content_set_digest="digest_104_kit",
            preview_digest="preview_104_kit",
            inserted_shift_count=104,
            actor="fleet.manager@example.com",
            committed_at=_pt_utc(date(2026, 12, 22), 18, 0),
        )
        db.add(batch)
        await db.flush()

        shifts: list[SamsaraShiftRecordORM] = []
        for idx, drive_min in enumerate(drive_minutes_list):
            is_missing_duty = False
            if drive_min in missing_duty_targets:
                missing_duty_targets.remove(drive_min)
                is_missing_duty = True
            s_date = base_date + timedelta(days=idx % 14)
            drv_name = f"D{(idx % 18) + 1:02d}"
            start_hr = 6 if (idx % 18) < 9 else 14
            shifts.append(
                SamsaraShiftRecordORM(
                    canonical_driver_key=f"scheduler:{drv_name.lower()}",
                    shift_date=s_date,
                    natural_shift_key=f"kit-s{idx + 1:03d}",
                    driving_seconds=drive_min * 60,
                    break_seconds=64 * 60,
                    on_duty_seconds=None if is_missing_duty else (drive_min + 64) * 60,
                    speeding_seconds=80,
                    speed_tracked_seconds=None if omit_speed_tracked else 20_000,
                    on_duty_start_at=_pt_utc(s_date, start_hr, 0),
                    first_drive_departure_at=_pt_utc(s_date, start_hr, 10),
                    duty_record_incomplete=is_missing_duty,
                    quality_codes_json=(
                        ["duty_log_incomplete"] if is_missing_duty else []
                    ),
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                )
            )

        if omit_speed_tracked:
            # Add a validated CSV 1 bridge for D01 to prove HUB level NEVER uses CSV 1 bridge!
            db.add(
                SamsaraDriverSummaryORM(
                    batch_id=batch.id,
                    source_identity_key="name:d01",
                    source_driver_name="D01",
                    resolved_driver_key="scheduler:d01",
                    driver_status="Active",
                    window_start_date=date(2026, 12, 9),
                    window_end_date=date(2026, 12, 22),
                    total_shifts_worked=6,
                    total_drive_seconds=126_000,
                    pooled_speeding_pct=Decimal("0.40"),
                    speeding_pct_precision=2,
                    validation_result="validated",
                )
            )

        if include_prior_period:
            # Prior 14-day window (2026-11-25 .. 2026-12-08): 2 shifts with 05:30 avg drive,
            # 06:30 avg on-duty, 01:00 avg break, 0.20% speeding.
            for p_idx, p_date in enumerate((date(2026, 11, 28), date(2026, 12, 5))):
                shifts.append(
                    SamsaraShiftRecordORM(
                        canonical_driver_key="scheduler:d01",
                        shift_date=p_date,
                        natural_shift_key=f"kit-prev-{p_idx}",
                        driving_seconds=330 * 60,  # 05:30
                        break_seconds=60 * 60,  # 01:00
                        on_duty_seconds=390 * 60,  # 06:30
                        speeding_seconds=40,
                        speed_tracked_seconds=20_000,  # 0.20%
                        on_duty_start_at=_pt_utc(p_date, 6, 0),
                        first_drive_departure_at=_pt_utc(p_date, 6, 10),
                        duty_record_incomplete=False,
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                    )
                )

        db.add_all(shifts)
        await db.commit()


def test_overview_104_shift_kit_long_durations_exact_pooled_speed_and_trends(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_real_104_shift_kit_via_import(sf))

    rec = _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_date_preset": "Last 14 days"},
    )
    res = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    summary = getattr(res, "period_summary", None)
    assert summary is not None

    # Real tests/fixtures/scorecards/ kit (17 active + 1 archived D18, 8,880 / 2,205,660 = 0.4026% -> 0.40%)
    assert summary.total_driving_hm == "631:10"
    assert summary.mean_driving_hm == "06:04"
    assert summary.mean_driving_n == 104
    assert summary.mean_on_duty_hm == "07:09"
    assert summary.mean_on_duty_n == 99
    assert summary.duty_incomplete_n == 5
    assert summary.mean_break_hm == "01:04"
    assert summary.mean_break_n == 104
    assert summary.pooled_speeding_text == "0.40%"
    assert summary.speeding_provenance_label == SPEEDING_EXACT_LABEL
    assert summary.speeding_tracked_n == 104
    assert summary.speeding_total_n == 104
    assert summary.active_drivers_with_activity == 17
    assert summary.archived_drivers_with_activity == 1
    assert summary.coverage_status == "partial_metrics"  # 5 incomplete duty logs

    # Absent prior data -> explicit "No prior data" (never fake 0.0)
    assert summary.deltas["hub_avg_driving_seconds"] == "No prior data"
    assert summary.deltas["hub_pooled_speeding_pct"] == "No prior data"

    metric_values = {m["label"]: m for m in rec["metrics"]}
    assert any("631:10" in m["value"] for m in metric_values.values())
    assert any("06:04" in m["value"] for m in metric_values.values())
    assert any("07:09" in m["value"] for m in metric_values.values())
    assert any("01:04" in m["value"] for m in metric_values.values())
    assert any("0.40%" in m["value"] for m in metric_values.values())
    assert any(SPEEDING_EXACT_LABEL in c for c in rec["captions"])

    # Daily trends rendered over all 14 dates via real load_daily_trend_points
    assert getattr(res, "daily_trend_count", 0) == 14
    assert len(rec["line_charts"]) == 1
    assert len(rec["line_charts"][0]) == 14
    # Roster comparison df + Daily trend df both rendered
    assert len(rec["dataframes"]) == 2
    assert len(rec["dataframes"][1]) == 14


def test_overview_hub_speeding_unavailable_when_tracked_denominator_missing(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_104_shift_kit_fixture(sf, omit_speed_tracked=True))

    rec = _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_date_preset": "Last 14 days"},
    )
    res = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    summary = getattr(res, "period_summary", None)
    assert summary is not None
    assert summary.pooled_speeding_text == "Unavailable"
    assert summary.speeding_provenance_label == SPEEDING_UNAVAILABLE_LABEL
    assert summary.speeding_tracked_n == 0
    assert any(
        SPEEDING_UNAVAILABLE_LABEL in m for m in rec["captions"] + rec["warnings"]
    )

    # Even if a HubOverviewProjection carries a non-EXACT provenance or missing pct,
    # build_overview_period_summary never emits contradictory provenance vs text.
    contradictory_proj = HubOverviewProjection(
        window=DateWindow(date(2026, 12, 9), date(2026, 12, 22)),
        rows=(),
        coverage=DataCoverageDTO(
            window=DateWindow(date(2026, 12, 9), date(2026, 12, 22)),
            latest_shift_date=date(2026, 12, 22),
            days_with_data=1,
            total_shifts=1,
            complete_duty_shifts=1,
            incomplete_duty_shifts=0,
            speed_tracked_shifts=0,
            is_stale=False,
            is_incomplete=True,
        ),
        total_active_drivers_with_activity=1,
        total_archived_drivers_with_activity=0,
        total_shifts=1,
        hub_total_driving_seconds=21_600,
        hub_avg_driving_seconds=21_600.0,
        hub_duty_eligible_n=1,
        hub_avg_on_duty_seconds=24_000.0,
        hub_avg_break_seconds=1_800.0,
        hub_total_speeding_seconds=60,
        hub_total_speed_tracked_seconds=None,
        hub_pooled_speeding_pct=0.5,
        hub_speeding_provenance=SpeedingProvenance.VALIDATED_CSV1_BRIDGE,
    )
    clamped_summary = ov_mod.build_overview_period_summary(contradictory_proj)
    assert clamped_summary.pooled_speeding_text == "Unavailable"
    assert clamped_summary.speeding_provenance_label == SPEEDING_UNAVAILABLE_LABEL


def test_overview_populated_prior_period_deltas_formatted_accurately(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_104_shift_kit_fixture(sf, include_prior_period=True))

    rec = _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_date_preset": "Last 14 days"},
    )
    res = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    summary = getattr(res, "period_summary", None)
    assert summary is not None
    # Current avg drive 06:04 vs prior 05:30 -> +00:34 vs prior
    assert summary.deltas["hub_avg_driving_seconds"] == "+00:34 vs prior"
    # Current avg on-duty 07:09 vs prior 06:30 -> +00:39 vs prior
    assert summary.deltas["hub_avg_on_duty_seconds"] == "+00:39 vs prior"
    # Current avg break 01:04 vs prior 01:00 -> +00:04 vs prior
    assert summary.deltas["hub_avg_break_seconds"] == "+00:04 vs prior"
    # Current speeding 0.40% vs prior 0.20% -> +0.20 pp vs prior
    assert summary.deltas["hub_pooled_speeding_pct"] == "+0.20 pp vs prior"
    assert any(m["delta"] == "+00:34 vs prior" for m in rec["metrics"])


def test_overview_stale_and_uncovered_windows_render_explicit_warnings(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_overview_fixture(sf))

    # 1. Seeded fixture latest shift in Dec is 2026-12-19; window ending 2026-12-22 lags by 3 days!
    rec_stale = _install_fake_widgets(
        monkeypatch,
        inputs={"perf_overview_date_preset": "Last 14 days"},
    )
    res_stale = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_stale is not None
    stale_summary = getattr(res_stale, "period_summary", None)
    assert stale_summary is not None
    assert stale_summary.coverage_status == "stale_or_partial"
    assert stale_summary.latest_shift_date == date(2026, 12, 19)
    assert any("2026-12-19" in w and "2026-12-22" in w for w in rec_stale["warnings"])

    # 2. Complete historical custom window (latest_shift_date == window.end_date == 2026-12-19)
    # must NOT falsely emit "before selected window end"
    rec_hist = _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_overview_date_preset": "Custom range",
            "perf_overview_custom_start": date(2026, 12, 18),
            "perf_overview_custom_end": date(2026, 12, 19),
        },
    )
    res_hist = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_hist is not None
    hist_summary = getattr(res_hist, "period_summary", None)
    assert hist_summary is not None
    assert hist_summary.latest_shift_date == date(2026, 12, 19)
    assert not any("before selected window end" in w for w in rec_hist["warnings"])

    # 3. Completely uncovered window (2026-10-01 .. 2026-10-14)
    rec_empty = _install_fake_widgets(
        monkeypatch,
        inputs={
            "perf_overview_date_preset": "Custom range",
            "perf_overview_custom_start": date(2026, 10, 1),
            "perf_overview_custom_end": date(2026, 10, 14),
        },
    )
    res_empty = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_empty is not None
    empty_summary = getattr(res_empty, "period_summary", None)
    assert empty_summary is not None
    assert empty_summary.coverage_status == "uncovered"
    assert getattr(res_empty, "daily_trend_count", -1) == 0
    assert any("no samsara" in w.lower() for w in rec_empty["warnings"])
    assert any("no daily trend" in i.lower() for i in rec_empty["infos"])


def test_overview_daily_trends_auth_guard_and_db_error_sanitization(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_overview_fixture(sf))
    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    assert hasattr(ov_mod, "load_overview_daily_trends")
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    for bad_ctx in (None, _UNAUTH, _DRV_NO_PIN, _DRV_PIN):
        with pytest.raises(AuthorizationError):
            ov_mod.load_overview_daily_trends(
                window=DateWindow(date(2026, 12, 9), date(2026, 12, 22)),
                auth_context=bad_ctx,
                session_factory=sf,
                as_of_date=_TODAY,
            )
    assert sql_count == 0

    # Pure trend formatter checks
    assert hasattr(ov_mod, "build_daily_trend_df")
    assert ov_mod.build_daily_trend_df(()).empty
    trend_df = ov_mod.build_daily_trend_df(
        (
            DailyTrendPointDTO(
                shift_date=date(2026, 12, 18),
                total_shifts=2,
                total_driving_seconds=43_200,
                avg_driving_seconds=21_600.0,
                duty_eligible_n=0,
                avg_on_duty_seconds=None,
                total_speeding_seconds=100,
                pooled_speeding_pct=None,
                speeding_provenance=SpeedingProvenance.UNAVAILABLE,
            ),
        )
    )
    assert list(trend_df["Date"]) == ["2026-12-18"]
    assert list(trend_df["Total Drive"]) == ["12:00"]
    assert list(trend_df["Avg On-Duty"]) == ["—"]
    assert list(trend_df["Speeding %"]) == ["Unavailable"]

    # Delta formatter checks
    assert hasattr(ov_mod, "format_period_delta")
    assert ov_mod.format_period_delta(None) == "No prior data"
    assert (
        ov_mod.format_period_delta(
            PeriodDeltaDTO(
                metric_key="hub_avg_driving_seconds",
                current_value=21_000.0,
                previous_value=21_900.0,
                delta_value=-900.0,
                unit="s",
            )
        )
        == "-00:15 vs prior"
    )

    # Trend loader failure via real session_factory (1st call succeeds for hub overview,
    # 2nd call raises DB error with secret DSN during real load_daily_trend_points)
    secret_dsn = "postgresql+asyncpg://mgr:SecretPass123@db.internal:5432/prod"
    session_calls = 0

    def _fail_on_second_session() -> Any:
        nonlocal session_calls
        session_calls += 1
        if session_calls >= 2:
            raise RuntimeError(f"Trend query failed for DATABASE_URL={secret_dsn}")
        return sf()

    rec_err = _install_fake_widgets(monkeypatch)
    res_err = ov_mod.render_performance_overview_view(
        auth_context=_MGR,
        session_factory=_fail_on_second_session,  # type: ignore[arg-type]
        as_of_date=_TODAY,
    )
    assert session_calls == 2
    assert res_err is None
    msgs = " ".join(rec_err["errors"] + rec_err["warnings"])
    assert msgs
    assert "SecretPass123" not in msgs
    assert "postgresql" not in msgs.lower()
    assert "DATABASE_URL" not in msgs
