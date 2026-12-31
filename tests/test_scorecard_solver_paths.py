"""Real SQLite + real CP-SAT verification of all 6 solver trigger paths for scorecard ranking inputs (Row 40a).

Proves with ZERO mocked local `src/` services and ZERO ambient DB fallback:
1. Exact AST verification of all 6 production `FleetScheduleSolver` / `solve_schedule` trigger sites:
   - `src/state_persistence.py` (`_persist_and_sync_state_async`)
   - `src/schedule_manager.py` (`build_next_block_schedule_for_stack`)
   - `src/ui/control_panel_tab.py` (`_render_control_panel_tab` -> Solve & Stack)
   - `src/ui/control_panel_tab.py` (`_render_control_panel_tab` -> Solve into Draft Sandbox)
   - `src/ui/sidebar.py` (`render_sidebar` -> Draft Solve)
   - `src/ui/draft_sandbox_tab.py` (`_render_draft_sandbox_tab` -> Save Draft Parameters & Run CP-SAT)
2. Off-mode parity (`use_scorecard_ranking_inputs=False`): all 6 paths pass the exact
   `DriverRankingSnapshot` map matching `load_rankings_bundle_db` with ZERO Samsara/scorecard
   table SQL queries, and un-published / stacked / draft solves leave primary published
   `AssignmentRecordORM` and `ActiveScheduleMetadataORM(id=1)` untouched.
3. Enabled-mode parity (`use_scorecard_ranking_inputs=True`, activated strictly in isolated
   SQLite via reviewed `activate_scorecard_ranking_inputs`): all 6 paths pass the exact
   scorecard-backed `DriverRankingSnapshot` map matching `load_rankings_bundle_db` preview
   and produce deterministic ranking-driven assignments that actually reverse seat/van
   priority relative to off-mode when scorecard metrics invert a driver pair.
4. Vehicle/seat shortage and manual pin overrides (`upsert_driver_rank_override`): Tier 1 &
   Grace > Tier 2 hierarchy, rank waterfall, D-013a spillover, and D-013c pin precedence
   hold cleanly in both off-mode and enabled-mode without breaking schedule invariants.
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Self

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
from sqlalchemy.pool import NullPool

import src.database as db_mod
from src.auth import SESSION_MANAGER_EMAIL_KEY, AuthContext
from src.database import (
    DRAFT_SANDBOX_META_ID,
    PRIMARY_ACTIVE_META_ID,
    STACKED_BLOCKS_META_ID,
    ActiveScheduleMetadataORM,
    AssignmentRecordORM,
    Base,
    CallOutRecordORM,
    CycleDateConfigORM,
    DriverProfileORM,
    DriverRankingValueORM,
    RankingMetricDefinitionORM,
    RankingPolicyConfigORM,
    SamsaraDriverMappingORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SolverConfigORM,
    SystemConstraintParamsORM,
    VehicleSpecORM,
    reset_engine_cache,
)
from src.models import (
    OPEN_SHIFT_LABEL,
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
    get_hub_today,
    is_worked_driver_lookup_entry,
)
from src.ranking_engine import (
    BUILTIN_METRIC_ON_TIME,
    DIRECTION_HIGHER_IS_BETTER,
    NORM_MODE_PERCENT_0_100,
    DriverRankingSnapshot,
)
from src.ranking_store import (
    activate_scorecard_ranking_inputs,
    load_rankings_bundle_db,
    upsert_driver_rank_override,
)
from src.schedule_manager import (
    _refresh_session_cache_from_db,
    build_next_block_schedule_for_stack,
)
from src.scorecard_comparison import compute_scorecard_mode_comparison
from src.serialization import _deserialize_schedule_result, _serialize_schedule_result
from src.solver import FleetScheduleSolver
from src.state_persistence import _persist_and_sync_state, _save_draft_bundle_to_db
from src.ui.control_panel_tab import _render_control_panel_tab
from src.ui.draft_sandbox_tab import _render_draft_sandbox_tab
from src.ui.sidebar import render_sidebar
from tests.conftest import install_thread_isolated_session_state

REPO_ROOT = Path(__file__).resolve().parent.parent
_MGR_EMAIL = "fleet.manager@example.com"
_MGR_CTX = AuthContext.manager(_MGR_EMAIL)

_SCORECARD_TABLE_TOKENS: tuple[str, ...] = (
    "samsara_shift_records",
    "samsara_driver_summaries",
    "samsara_hub_summaries",
    "samsara_import_batches",
    "samsara_driver_mappings",
    "performance_archived_drivers",
    "performance_exceptions",
)


class _RerunSignal(BaseException):
    """Sentinel raised by fake `st.rerun()` to match real Streamlit script-halt semantics."""


@dataclass(frozen=True)
class _CapturedSolve:
    """Transparent spy record captured from real `FleetScheduleSolver` execution."""

    caller_file: str
    caller_func: str
    caller_line: int
    ranking_snapshots: dict[str, DriverRankingSnapshot] | None
    config: SolverConfig
    cycle_dates: CycleDateConfig
    result: ScheduleResult


def _recent_cycle_starts() -> tuple[date, date]:
    """Returns `(primary_start, next_start)` anchored to real `get_hub_today()`.

    - `primary_start` is the Sunday 14 days before the current week's Sunday so all
      14 days of the primary cycle fall strictly before `get_hub_today()` and inside
      the 60-day lookback window without any clock patching.
    - `next_start` is next week's Sunday (strictly after `get_hub_today()`), so
      stacking it never overlaps primary AND never injects new historical shifts
      `<= get_hub_today()` into subsequent paths' attendance lookback.
    """
    today = get_hub_today()
    days_since_sunday = (today.weekday() + 1) % 7
    this_sunday = today - timedelta(days=days_since_sunday)
    primary_start = this_sunday - timedelta(days=14)
    next_start = this_sunday + timedelta(days=7)
    return primary_start, next_start


def _make_driver(
    name: str,
    *,
    shift_type: str = "Morning",
    status: str = "Active",
    min_wkly: int = 3,
    max_wkly: int = 5,
    hard_min_wkly: int = 2,
    preferred_vehicles: list[str] | None = None,
    available_weekdays: list[int] | None = None,
) -> DriverProfile:
    avail = list(range(7)) if available_weekdays is None else list(available_weekdays)
    target_w = max(min_wkly, min(max_wkly, 4))
    return DriverProfile(
        name=name,
        shift_type=shift_type,
        status=status,
        avail_days_per_wk=len(avail),
        min_wkly=min_wkly,
        max_wkly=max_wkly,
        hard_min_wkly=hard_min_wkly,
        target_2wk=target_w * 2,
        target_w1=target_w,
        target_w2=target_w,
        preferred_vehicles=list(preferred_vehicles or []),
        available_weekdays=avail,
        unavailable_days=[],
        require_consecutive_days=False,
        min_weekend_days_off=1,
        max_consecutive_days=6,
        two_person_qualified=True,
        is_fill_in=False,
    )


def _make_van(
    vehicle_id: str,
    *,
    status: str = "Active",
    grounded_from_day_idx: int | None = None,
) -> VehicleSpec:
    return VehicleSpec(
        vehicle_id=vehicle_id,
        status=status,
        shifts_per_day=2,
        grounded_from_day_idx=grounded_from_day_idx,
        crew_size=1,
    )


def _weekly_worked_counts(result: ScheduleResult, driver_name: str) -> tuple[int, int]:
    w1 = sum(
        1
        for t in range(7)
        if is_worked_driver_lookup_entry(
            result.driver_lookup.get((driver_name, t), ("OFF", "—"))
        )
    )
    w2 = sum(
        1
        for t in range(7, 14)
        if is_worked_driver_lookup_entry(
            result.driver_lookup.get((driver_name, t), ("OFF", "—"))
        )
    )
    return w1, w2


def _count_open_slots(
    result: ScheduleResult,
    *,
    shift: str | None = None,
) -> int:
    count = 0
    for (t, vid, s_key), cell in result.grid_lookup.items():
        if shift is not None and s_key != shift:
            continue
        van = next((v for v in result.fleet if v.vehicle_id == vid), None)
        if van is None or not van.is_active_on_day(t):
            continue
        txt = str(cell).strip()
        if txt == OPEN_SHIFT_LABEL or txt.upper().startswith("OPEN"):
            count += 1
    return count


def _assert_schedule_invariants(result: ScheduleResult) -> None:
    """Asserts core schedule integrity: no double-booked drivers, <=6 consecutive days, and hard ceilings."""
    assert result.status.startswith(
        ("OPTIMAL", "FEASIBLE", "DRAFT — OPTIMAL", "DRAFT — FEASIBLE")
    ), f"Unexpected solver status: {result.status}"
    num_days = int(result.cycle_dates.cycle_length_days)
    for t in range(num_days):
        seen_drivers: set[str] = set()
        for v in result.fleet:
            for s in ("Morning", "Afternoon"):
                cell = str(result.grid_lookup.get((t, v.vehicle_id, s), "")).strip()
                if not v.is_active_on_day(t):
                    assert cell == "GROUNDED", (
                        f"Inactive van {v.vehicle_id} day {t} {s} had {cell!r}"
                    )
                    continue
                if (
                    cell
                    and cell != OPEN_SHIFT_LABEL
                    and not cell.upper().startswith("OPEN")
                ):
                    assert cell not in seen_drivers, (
                        f"Driver {cell} double-booked on day {t}"
                    )
                    seen_drivers.add(cell)

    for drv in result.driver_profiles:
        if drv.status != "Active":
            continue
        w1, w2 = _weekly_worked_counts(result, drv.name)
        assert w1 <= drv.max_wkly, (
            f"{drv.name} exceeded W1 max_wkly ({w1} > {drv.max_wkly})"
        )
        assert w2 <= drv.max_wkly, (
            f"{drv.name} exceeded W2 max_wkly ({w2} > {drv.max_wkly})"
        )
        streak = 0
        for t in range(num_days):
            if is_worked_driver_lookup_entry(
                result.driver_lookup.get((drv.name, t), ("OFF", "—"))
            ):
                streak += 1
                assert streak <= drv.max_consecutive_days, (
                    f"{drv.name} exceeded max consecutive days ({streak})"
                )
            else:
                streak = 0


def _capture_sql(engine: AsyncEngine) -> tuple[list[str], Callable[..., None]]:
    statements: list[str] = []

    def _listener(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _params: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _listener)
    return statements, _listener


def _samsara_sql_hits(statements: list[str]) -> list[str]:
    return [
        stmt
        for stmt in statements
        if any(tok in stmt.lower() for tok in _SCORECARD_TABLE_TOKENS)
    ]


def _install_solver_spy(monkeypatch: pytest.MonkeyPatch) -> list[_CapturedSolve]:
    """Transparent pass-through spy on `FleetScheduleSolver.__init__` and `.solve()`.

    Executes the real OR-Tools CP-SAT solver completely unmodified while recording
    the exact caller site, `ranking_snapshots` argument, and returned `ScheduleResult`.
    """
    records: list[_CapturedSolve] = []
    orig_init = FleetScheduleSolver.__init__
    orig_solve = FleetScheduleSolver.solve

    def _spying_init(self: FleetScheduleSolver, *args: Any, **kwargs: Any) -> None:
        caller_file = "<unknown>"
        caller_func = "<unknown>"
        caller_line = 0
        for frame_info in inspect.stack()[1:]:
            resolved = Path(frame_info.filename).resolve()
            try:
                rel = resolved.relative_to(REPO_ROOT).as_posix()
            except ValueError:
                continue
            if rel.startswith("src/") and rel != "src/solver.py":
                caller_file = rel
                caller_func = frame_info.function
                caller_line = frame_info.lineno
                break
        orig_init(self, *args, **kwargs)
        raw_snaps = self.ranking_snapshots
        self._spy_meta = (  # type: ignore[attr-defined]
            caller_file,
            caller_func,
            caller_line,
            dict(raw_snaps) if raw_snaps is not None else None,
        )

    def _spying_solve(
        self: FleetScheduleSolver, *args: Any, **kwargs: Any
    ) -> ScheduleResult:
        res = orig_solve(self, *args, **kwargs)
        caller_file, caller_func, caller_line, snaps_copy = getattr(
            self, "_spy_meta", ("<unknown>", "<unknown>", 0, None)
        )
        records.append(
            _CapturedSolve(
                caller_file=caller_file,
                caller_func=caller_func,
                caller_line=caller_line,
                ranking_snapshots=snaps_copy,
                config=self.config,
                cycle_dates=self.cycle_dates,
                result=res,
            )
        )
        return res

    monkeypatch.setattr(FleetScheduleSolver, "__init__", _spying_init)
    monkeypatch.setattr(FleetScheduleSolver, "solve", _spying_solve)
    return records


class _FakeSidebar:
    """Minimal context manager mirroring `st.sidebar` with `_id` required by `st.cache_data`."""

    _id: str = "sidebar"

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _install_streamlit_widget_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    button_clicks: Mapping[str, bool] | None = None,
    button_label_clicks: Mapping[str, bool] | None = None,
    radio_values: Mapping[str, Any] | None = None,
    date_values: Mapping[str, date] | None = None,
    checkbox_values: Mapping[str, bool] | None = None,
    selectbox_values: Mapping[str, Any] | None = None,
) -> dict[str, list[str]]:
    """Patches ONLY Streamlit widget primitives (ZERO `src/` modules mocked).

    Raises `_RerunSignal` on `st.rerun()` to replicate real Streamlit rerun halting.
    """
    clicks_by_key = dict(button_clicks or {})
    clicks_by_label = dict(button_label_clicks or {})
    radios = dict(radio_values or {})
    dates = dict(date_values or {})
    checkboxes = dict(checkbox_values or {})
    selects = dict(selectbox_values or {})
    messages: dict[str, list[str]] = {"errors": [], "successes": [], "warnings": []}

    def _ctx(*_a: Any, **_kw: Any) -> Any:
        return nullcontext()

    def _columns(spec: Any, **_kw: Any) -> list[Any]:
        count = int(spec) if isinstance(spec, int) else len(list(spec))
        return [nullcontext() for _ in range(count)]

    def _tabs(labels: list[str], **_kw: Any) -> list[Any]:
        return [nullcontext() for _ in labels]

    def _button(label: str, *, key: str | None = None, **_kw: Any) -> bool:
        if key and key in clicks_by_key:
            return bool(clicks_by_key[key])
        if label in clicks_by_label:
            return bool(clicks_by_label[label])
        return False

    def _radio(
        _label: str,
        options: list[Any],
        *,
        index: int = 0,
        key: str | None = None,
        **_kw: Any,
    ) -> Any:
        if key and key in radios:
            return radios[key]
        return options[index]

    def _date_input(
        _label: str,
        value: date | None = None,
        *,
        key: str | None = None,
        **_kw: Any,
    ) -> date:
        if key and key in dates:
            return dates[key]
        assert value is not None
        return value

    def _checkbox(
        _label: str,
        value: bool = False,
        *,
        key: str | None = None,
        **_kw: Any,
    ) -> bool:
        if key and key in checkboxes:
            return bool(checkboxes[key])
        return bool(value)

    def _selectbox(
        _label: str,
        options: list[Any],
        *,
        index: int = 0,
        key: str | None = None,
        **_kw: Any,
    ) -> Any:
        if key and key in selects:
            return selects[key]
        return options[index] if options else None

    def _multiselect(
        _label: str,
        options: list[Any] | None = None,
        default: list[Any] | None = None,
        **_kw: Any,
    ) -> list[Any]:
        _ = options
        return list(default or [])

    def _slider(
        _label: str,
        _min: Any = 0,
        _max: Any = 10,
        value: Any = 5,
        *_rest: Any,
        **_kw: Any,
    ) -> Any:
        return value

    def _number_input(
        _label: str,
        *_args: Any,
        value: Any = 0,
        **_kw: Any,
    ) -> Any:
        return value

    def _text_input(_label: str, value: str = "", **_kw: Any) -> str:
        return value

    def _data_editor(df: pd.DataFrame, **_kw: Any) -> pd.DataFrame:
        return df.copy()

    def _rerun() -> None:
        raise _RerunSignal()

    monkeypatch.setattr(st, "sidebar", _FakeSidebar())
    monkeypatch.setattr(st, "columns", _columns)
    monkeypatch.setattr(st, "tabs", _tabs)
    monkeypatch.setattr(st, "container", _ctx)
    monkeypatch.setattr(st, "expander", _ctx)
    monkeypatch.setattr(st, "form", _ctx)
    monkeypatch.setattr(st, "button", _button)
    monkeypatch.setattr(st, "form_submit_button", lambda *_a, **_kw: False)
    monkeypatch.setattr(st, "download_button", lambda *_a, **_kw: False)
    monkeypatch.setattr(st, "radio", _radio)
    monkeypatch.setattr(st, "date_input", _date_input)
    monkeypatch.setattr(st, "checkbox", _checkbox)
    monkeypatch.setattr(st, "selectbox", _selectbox)
    monkeypatch.setattr(st, "multiselect", _multiselect)
    monkeypatch.setattr(st, "slider", _slider)
    monkeypatch.setattr(st, "number_input", _number_input)
    monkeypatch.setattr(st, "text_input", _text_input)
    monkeypatch.setattr(st, "text_area", lambda _lbl, value="", **_kw: value)
    monkeypatch.setattr(st, "file_uploader", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "data_editor", _data_editor)
    monkeypatch.setattr(st, "dataframe", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "info", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "caption", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "markdown", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "subheader", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "header", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "divider", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "write", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        st, "error", lambda msg, *_a, **_kw: messages["errors"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "success", lambda msg, *_a, **_kw: messages["successes"].append(str(msg))
    )
    monkeypatch.setattr(
        st, "warning", lambda msg, *_a, **_kw: messages["warnings"].append(str(msg))
    )
    monkeypatch.setattr(st, "rerun", _rerun)
    return messages


@pytest_asyncio.fixture
async def isolated_sqlite_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    """Binds `src.database` to a fresh file-backed SQLite DB (`NullPool`) with zero ambient DB fallback."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LOCAL_DEV_DATABASE_URL", raising=False)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", _MGR_EMAIL)
    monkeypatch.setenv("MANAGER_PIN", "246810")

    db_file = tmp_path / "scorecard_solver_paths.sqlite"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        poolclass=NullPool,
        future=True,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite(dbapi_conn: Any, _conn_rec: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    reset_engine_cache()
    db_mod.engine = engine
    db_mod._session_factory = factory
    db_mod._session_factory_engine = engine
    db_mod._db_initialized = True
    try:
        yield engine, factory
    finally:
        reset_engine_cache()
        await engine.dispose()


async def _read_primary_published_state(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[
    list[tuple[int, str, str, str]],
    dict[str, str],
    dict[str, list[str]],
]:
    """Reads authoritative published primary rows from SQLite (`AssignmentRecordORM` + `id=1`)."""
    async with factory() as db:
        rows = (
            (
                await db.execute(
                    select(AssignmentRecordORM).order_by(
                        AssignmentRecordORM.day_idx,
                        AssignmentRecordORM.vehicle,
                        AssignmentRecordORM.shift,
                    )
                )
            )
            .scalars()
            .all()
        )
        meta = await db.get(ActiveScheduleMetadataORM, PRIMARY_ACTIVE_META_ID)
        assert meta is not None
        assign_tuples = [
            (int(r.day_idx), str(r.vehicle), str(r.shift), str(r.driver)) for r in rows
        ]
        return (
            assign_tuples,
            dict(meta.grid_lookup_serialized or {}),
            {str(k): list(v) for k, v in (meta.driver_lookup_serialized or {}).items()},
        )


async def _read_draft_schedule_from_db(
    factory: async_sessionmaker[AsyncSession],
) -> ScheduleResult | None:
    """Reads persisted draft schedule payload (`ActiveScheduleMetadataORM(id=2)`)."""
    async with factory() as db:
        row = await db.get(ActiveScheduleMetadataORM, DRAFT_SANDBOX_META_ID)
        if row is None or not row.grid_lookup_serialized:
            return None
        raw_json = row.grid_lookup_serialized.get(db_mod.PAYLOAD_JSON_KEY)
        if not raw_json:
            return None
        import json

        payload = json.loads(raw_json)
        if not isinstance(payload, dict) or not payload.get("cycle_dates"):
            return None
        return _deserialize_schedule_result(payload)


async def _read_stacked_blocks_from_db(
    factory: async_sessionmaker[AsyncSession],
) -> list[dict[str, Any]]:
    """Reads persisted stacked blocks (`ActiveScheduleMetadataORM(id=3)`)."""
    async with factory() as db:
        row = await db.get(ActiveScheduleMetadataORM, STACKED_BLOCKS_META_ID)
        if row is None or not row.grid_lookup_serialized:
            return []
        raw_json = row.grid_lookup_serialized.get(db_mod.PAYLOAD_JSON_KEY)
        if not raw_json:
            return []
        import json

        wrapper = json.loads(raw_json)
        if isinstance(wrapper, dict) and isinstance(wrapper.get("blocks"), list):
            return list(wrapper["blocks"])
        return []


async def _seed_inversion_fixture(
    factory: async_sessionmaker[AsyncSession],
    *,
    primary_start: date,
) -> tuple[list[VehicleSpec], list[DriverProfile], CycleDateConfig, SolverConfig]:
    """Seeds real SQLite DB with off-mode vs scorecard-mode rank inversion on (Alex, Blair).

    - Off-mode (`use_scorecard_ranking_inputs=False`):
      `Blair` (`legacy_quality=98`) is Morning #1, `Alex` (`legacy_quality=20`) is Morning #4.
    - Enabled-mode (`use_scorecard_ranking_inputs=True`):
      `Alex` (390m drive, 0.10% speeding) is Morning #1, `Blair` (300m drive, 4.00% speeding)
      is Morning #4.
    - Both Alex and Blair prefer Van `101`, so reversing their rank changes BOTH weekly
      shift allocation (`5/wk` vs `<=3/wk`) and Van `101` seat priority!
    """
    fleet = [_make_van("101"), _make_van("102")]
    drivers = [
        _make_driver(
            "Alex",
            shift_type="Morning",
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4],
        ),
        _make_driver(
            "Blair",
            shift_type="Morning",
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4],
        ),
        _make_driver(
            "Cara",
            shift_type="Morning",
            preferred_vehicles=["102"],
            available_weekdays=[2, 3, 4, 5, 6],
        ),
        _make_driver(
            "Dana",
            shift_type="Morning",
            preferred_vehicles=["102"],
            available_weekdays=[0, 1, 4, 5, 6],
        ),
        _make_driver(
            "Evan",
            shift_type="Afternoon",
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4],
        ),
        _make_driver(
            "Fran",
            shift_type="Afternoon",
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4],
        ),
        _make_driver(
            "Gabe",
            shift_type="Afternoon",
            preferred_vehicles=["102"],
            available_weekdays=[2, 3, 4, 5, 6],
        ),
        _make_driver(
            "Hana",
            shift_type="Afternoon",
            preferred_vehicles=["102"],
            available_weekdays=[0, 1, 4, 5, 6],
        ),
    ]
    cd = CycleDateConfig(week1_start=primary_start, cycle_length_days=14)
    cfg = SolverConfig(
        use_rank_priority_mode=True,
        num_search_workers=1,
        time_limit_seconds=10.0,
        preserve_existing_schedule=False,
        enforce_exact_weekly_targets=False,
    )
    sys_params = SystemConstraintParams(
        total_driver_headcount=len(drivers),
        morning_drivers_headcount=4,
        afternoon_drivers_headcount=4,
    )
    now_utc = datetime.now(UTC)
    day_meta = {t: (wk, lbl, iso) for t, wk, lbl, iso in cd.day_labels}
    valid_vids = {v.vehicle_id for v in fleet}

    # Build a deterministic primary published schedule (2 vans x 2 shifts x 14 days, 7 shifts each)
    morning_pairs = [("Alex", "Cara"), ("Blair", "Dana")]
    afternoon_pairs = [("Evan", "Gabe"), ("Fran", "Hana")]
    assignments_spec: list[tuple[int, str, str, str]] = []
    for day_idx in range(14):
        m1, m2 = morning_pairs[day_idx % 2]
        a1, a2 = afternoon_pairs[day_idx % 2]
        assignments_spec.append((day_idx, "101", "Morning", m1))
        assignments_spec.append((day_idx, "102", "Morning", m2))
        assignments_spec.append((day_idx, "101", "Afternoon", a1))
        assignments_spec.append((day_idx, "102", "Afternoon", a2))

    async with factory() as db:
        db.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        db.add(CycleDateConfigORM.from_domain(cd, row_id=1))
        db.add(SolverConfigORM.from_domain(cfg, row_id=1))
        for idx, van in enumerate(fleet):
            db.add(VehicleSpecORM.from_domain(van, display_order=idx))
        await db.flush()
        for idx, drv in enumerate(drivers):
            db.add(
                DriverProfileORM.from_domain(
                    drv, roster_order=idx, valid_vehicle_ids=valid_vids
                )
            )

        grid_ser: dict[str, str] = {}
        drv_ser: dict[str, list[str]] = {}
        for day_idx, vid, s_key, d_name in assignments_spec:
            wk_num, day_lbl, iso_dt = day_meta[day_idx]
            db.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=wk_num,
                    day_label=day_lbl,
                    calendar_date=iso_dt,
                    vehicle=vid,
                    shift=s_key,
                    driver=d_name,
                )
            )
            grid_ser[f"{day_idx}|{vid}|{s_key}"] = d_name
            drv_ser[f"{d_name}|{day_idx}"] = [s_key, vid]

        db.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                objective_value=0.0,
                solve_time_seconds=0.05,
                grid_lookup_serialized=grid_ser,
                driver_lookup_serialized=drv_ser,
                saved_at=now_utc,
            )
        )

        # Ranking policy starts in OFF-mode (`use_scorecard_ranking_inputs=False`)
        db.add(
            RankingPolicyConfigORM(
                id=1,
                enabled=True,
                tier1_reliability_threshold=95.0,
                tier2_floor_reliability_pct=70.0,
                tardy_weight=0.5,
                lookback_days=60,
                min_scheduled_shifts_for_tier2=5,
                legacy_review_acknowledged=True,
                use_scorecard_ranking_inputs=False,
                driving_target_minutes=390,
                min_performance_shifts=3,
                morning_shift_start_time=time(6, 0),
                afternoon_shift_start_time=time(14, 30),
                shift_midpoint_cutoff_time=time(12, 0),
                short_shift_display_minutes=360,
                scorecard_drive_weight=Decimal("50.0000"),
                scorecard_on_time_weight=Decimal("30.0000"),
                scorecard_speed_weight=Decimal("20.0000"),
                scorecard_target_weight=Decimal("0.0000"),
                scorecard_incomplete_weight=Decimal("0.0000"),
                updated_by=_MGR_EMAIL,
                updated_at=now_utc,
            )
        )

        # Legacy metrics: Blair (98) > Cara (70) > Dana (50) > Alex (20)
        db.add_all(
            [
                RankingMetricDefinitionORM(
                    metric_key="legacy_quality",
                    display_name="Legacy Quality",
                    is_builtin=False,
                    is_active=True,
                    weight=70.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_PERCENT_0_100,
                    display_order=1,
                ),
                RankingMetricDefinitionORM(
                    metric_key=BUILTIN_METRIC_ON_TIME,
                    display_name="On-Time Arrival %",
                    is_builtin=True,
                    is_active=True,
                    weight=30.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_PERCENT_0_100,
                    display_order=2,
                ),
            ]
        )
        await db.flush()

        legacy_scores = {
            "Blair": 98.0,
            "Cara": 70.0,
            "Dana": 50.0,
            "Alex": 20.0,
            "Fran": 96.0,
            "Gabe": 72.0,
            "Hana": 52.0,
            "Evan": 22.0,
        }
        for d_name, val in legacy_scores.items():
            db.add(
                DriverRankingValueORM(
                    driver_name=d_name,
                    metric_key="legacy_quality",
                    numeric_value=val,
                    updated_by=_MGR_EMAIL,
                    updated_at=now_utc,
                )
            )

        # Committed Samsara scorecard data (deliberately inverted vs legacy!):
        # Alex (390m, 0.10% speed) > Cara (370m, 1.00%) > Dana (350m, 2.00%) > Blair (300m, 4.00%)
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=primary_start,
            window_end_date=primary_start + timedelta(days=13),
            source_basenames_json=["summary.csv", "shifts.csv"],
            file_sha256_hashes_json={
                "summary.csv": "sha-sum-40a",
                "shifts.csv": "sha-shf-40a",
            },
            content_set_digest="digest-40a-inversion",
            preview_digest="preview-40a-inversion",
            inserted_shift_count=len(drivers) * 4,
            updated_shift_count=0,
            unchanged_shift_count=0,
            skipped_shift_count=0,
            actor=_MGR_EMAIL,
            created_at=now_utc,
            committed_at=now_utc,
            version=1,
        )
        db.add(batch)
        await db.flush()

        scorecard_profiles: dict[str, tuple[int, int]] = {
            # (driving_minutes, speeding_seconds out of 20_000 tracked seconds)
            "Alex": (390, 20),  # 100% drive, 0.10% speed -> #1 Morning
            "Cara": (370, 200),  # ~94.9% drive, 1.00% speed -> #2 Morning
            "Dana": (350, 400),  # ~89.7% drive, 2.00% speed -> #3 Morning
            "Blair": (300, 800),  # ~76.9% drive, 4.00% speed -> #4 Morning
            "Evan": (390, 20),  # #1 Afternoon
            "Gabe": (370, 200),  # #2 Afternoon
            "Hana": (350, 400),  # #3 Afternoon
            "Fran": (300, 800),  # #4 Afternoon
        }
        for d_name, (drv_min, spd_sec) in scorecard_profiles.items():
            canon_key = f"scheduler:{d_name.lower()}"
            db.add(
                SamsaraDriverMappingORM(
                    source_key=f"name:{d_name.lower()}",
                    source_label=d_name,
                    scheduler_driver_name=d_name,
                    actor=_MGR_EMAIL,
                )
            )
            for s_idx in range(4):
                s_date = primary_start + timedelta(days=s_idx + 1)
                db.add(
                    SamsaraShiftRecordORM(
                        canonical_driver_key=canon_key,
                        shift_date=s_date,
                        driving_seconds=drv_min * 60,
                        break_seconds=30 * 60,
                        speeding_seconds=spd_sec,
                        on_duty_seconds=(drv_min + 60) * 60,
                        speed_tracked_seconds=20_000,
                        duty_record_incomplete=False,
                        quality_codes_json=[],
                        samsara_shift_id=f"SH-{d_name.upper()}-{s_idx}",
                        natural_shift_key=f"nat:{d_name.lower()}:{s_date.isoformat()}:1",
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                        version=1,
                    )
                )
        await db.commit()

    return fleet, drivers, cd, cfg


def _hydrate_manager_session_state(
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """Installs a thread-isolated manager `st.session_state` hydrated from real SQLite."""
    state = install_thread_isolated_session_state(
        monkeypatch,
        {
            SESSION_MANAGER_EMAIL_KEY: _MGR_EMAIL,
            "db_read_error": False,
        },
        fail_on_foreign_write=True,
    )
    _refresh_session_cache_from_db(auth_context=_MGR_CTX)
    return state


def _assert_pair_priority(
    result: ScheduleResult,
    *,
    winner: str,
    loser: str,
    contested_van: str = "101",
) -> None:
    """Asserts that `winner` receives strictly more shifts AND wins contested preferred van."""
    w_w1, w_w2 = _weekly_worked_counts(result, winner)
    l_w1, l_w2 = _weekly_worked_counts(result, loser)
    assert (w_w1, w_w2) == (5, 5), (
        f"Expected #1 driver {winner} to receive (5, 5) shifts, got {(w_w1, w_w2)}"
    )
    assert (w_w1 + w_w2) > (l_w1 + l_w2), (
        f"Expected {winner} ({w_w1 + w_w2}) > {loser} ({l_w1 + l_w2})"
    )
    contested_days = [
        t
        for t in range(14)
        if is_worked_driver_lookup_entry(
            result.driver_lookup.get((winner, t), ("OFF", "—"))
        )
        and is_worked_driver_lookup_entry(
            result.driver_lookup.get((loser, t), ("OFF", "—"))
        )
    ]
    assert len(contested_days) >= 1
    for t in contested_days:
        assert result.driver_lookup[(winner, t)][1] == contested_van, (
            f"Expected #1 {winner} to win preferred van {contested_van} on day {t}, "
            f"got {result.driver_lookup[(winner, t)]}"
        )


def _run_ui_until_rerun(fn: Callable[[], Any]) -> bool:
    """Runs a real Streamlit render callback and returns whether it triggered `st.rerun()`."""
    try:
        fn()
    except _RerunSignal:
        return True
    return False


# ==============================================================================
# 1. AST CALL-SITE PROOF: EXACT SIX PRODUCTION SOLVER TRIGGER SITES
# ==============================================================================


def test_all_six_production_solver_call_sites_verified() -> None:
    """Verifies via AST that there are precisely 6 production solver trigger sites across `src/` and `app.py`."""
    found: list[tuple[str, str]] = []
    targets = [REPO_ROOT / "app.py", *sorted((REPO_ROOT / "src").rglob("*.py"))]
    for py_path in targets:
        rel = py_path.relative_to(REPO_ROOT).as_posix()
        if rel == "src/solver.py":
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)

        class _Visitor(ast.NodeVisitor):
            def __init__(self, rel_path: str) -> None:
                self.rel_path = rel_path
                self.fn_stack: list[str] = []

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self.fn_stack.append(node.name)
                self.generic_visit(node)
                self.fn_stack.pop()

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self.fn_stack.append(node.name)
                self.generic_visit(node)
                self.fn_stack.pop()

            def visit_Call(self, node: ast.Call) -> None:
                name = ""
                if isinstance(node.func, ast.Name):
                    name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    name = node.func.attr
                if name in {"FleetScheduleSolver", "solve_schedule"}:
                    enclosing = self.fn_stack[-1] if self.fn_stack else "<module>"
                    found.append((self.rel_path, enclosing))
                self.generic_visit(node)

        _Visitor(rel).visit(tree)

    expected = [
        ("src/schedule_manager.py", "build_next_block_schedule_for_stack"),
        ("src/state_persistence.py", "_persist_and_sync_state_async"),
        ("src/ui/control_panel_tab.py", "_render_control_panel_tab"),
        ("src/ui/control_panel_tab.py", "_render_control_panel_tab"),
        ("src/ui/draft_sandbox_tab.py", "_render_draft_sandbox_tab"),
        ("src/ui/sidebar.py", "render_sidebar"),
    ]
    assert sorted(found) == sorted(expected), (
        f"Production solver trigger sites changed! Found={sorted(found)}, Expected={sorted(expected)}"
    )


# ==============================================================================
# 2. ALL 6 TRIGGER PATHS IN OFF-MODE (LEGACY PARITY, 0 SAMSARA SQL, PUBLISHED INTACT)
# ==============================================================================


@pytest.mark.asyncio
async def test_all_six_trigger_paths_off_mode_parity_zero_samsara_sql_and_published_preservation(
    isolated_sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercises all 6 real trigger paths in off-mode (`use_scorecard_ranking_inputs=False`).

    Proves:
    - Exact `DriverRankingSnapshot` parity with `load_rankings_bundle_db` across all 6 paths.
    - ZERO Samsara/scorecard table SQL queries across all 6 paths.
    - Un-published / stacked / draft paths (Paths 2–6) leave primary published assignments
      and `ActiveScheduleMetadataORM(id=1)` 100% unchanged.
    - Legacy ranking order (`Blair` #1 > `Alex` #4) governs every solve cleanly.
    """
    engine, factory = isolated_sqlite_env
    primary_start, next_start = _recent_cycle_starts()
    _fleet, drivers, primary_cd, cfg = await _seed_inversion_fixture(
        factory, primary_start=primary_start
    )

    bundle_policy, _, _, _, _, bundle_off = await load_rankings_bundle_db(
        drivers,
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=factory,
    )
    assert bundle_policy.use_scorecard_ranking_inputs is False
    assert bundle_off["Blair"].final_shift_rank == 1
    assert bundle_off["Alex"].final_shift_rank == 4

    initial_published = await _read_primary_published_state(factory)
    spy_records = _install_solver_spy(monkeypatch)
    sql_log, sql_listener = _capture_sql(engine)

    try:
        state = _hydrate_manager_session_state(monkeypatch)

        # ---- PATH 2: src/schedule_manager.py :: build_next_block_schedule_for_stack ----
        sql_log.clear()
        spy_records.clear()
        stack_helper_res = build_next_block_schedule_for_stack(
            state.schedule_result,
            next_start,
            sync_30d_and_boosts=False,
            solve_immediately=True,
            auth_context=_MGR_CTX,
        )
        assert _samsara_sql_hits(sql_log) == []
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/schedule_manager.py"
        assert spy_records[0].caller_func == "build_next_block_schedule_for_stack"
        assert spy_records[0].ranking_snapshots == bundle_off
        _assert_schedule_invariants(stack_helper_res)
        assert _count_open_slots(stack_helper_res) == 0
        _assert_pair_priority(stack_helper_res, winner="Blair", loser="Alex")
        assert await _read_primary_published_state(factory) == initial_published

        # ---- PATH 3: src/ui/control_panel_tab.py :: Solve & Stack ----
        sql_log.clear()
        spy_records.clear()
        msgs_cp_stack = _install_streamlit_widget_harness(
            monkeypatch,
            button_label_clicks={"➕ Solve & Stack on Top of Current Schedule": True},
            date_values={"cp_start_date_picker": next_start},
        )
        assert _run_ui_until_rerun(_render_control_panel_tab) is True
        assert msgs_cp_stack["errors"] == []
        assert _samsara_sql_hits(sql_log) == []
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/ui/control_panel_tab.py"
        assert spy_records[0].caller_func == "_render_control_panel_tab"
        assert spy_records[0].ranking_snapshots == bundle_off
        _assert_schedule_invariants(spy_records[0].result)
        assert _count_open_slots(spy_records[0].result) == 0
        _assert_pair_priority(spy_records[0].result, winner="Blair", loser="Alex")
        assert await _read_primary_published_state(factory) == initial_published
        stacked_blocks = await _read_stacked_blocks_from_db(factory)
        assert len(stacked_blocks) == 1
        assert stacked_blocks[0]["cycle_dates"]["week1_start"] == next_start.isoformat()

        # ---- PATH 4: src/ui/control_panel_tab.py :: Solve into Draft Sandbox ----
        sql_log.clear()
        spy_records.clear()
        msgs_cp_draft = _install_streamlit_widget_harness(
            monkeypatch,
            button_label_clicks={"🧪 Solve into Draft Sandbox (Private)": True},
            date_values={"cp_start_date_picker": primary_cd.week1_start},
        )
        assert _run_ui_until_rerun(_render_control_panel_tab) is True
        assert msgs_cp_draft["errors"] == []
        assert _samsara_sql_hits(sql_log) == []
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/ui/control_panel_tab.py"
        assert spy_records[0].caller_func == "_render_control_panel_tab"
        assert spy_records[0].ranking_snapshots == bundle_off
        _assert_schedule_invariants(spy_records[0].result)
        assert _count_open_slots(spy_records[0].result) == 0
        _assert_pair_priority(spy_records[0].result, winner="Blair", loser="Alex")
        assert await _read_primary_published_state(factory) == initial_published
        draft_after_cp = await _read_draft_schedule_from_db(factory)
        assert draft_after_cp is not None
        assert draft_after_cp.grid_lookup == spy_records[0].result.grid_lookup

        # ---- PATH 5: src/ui/sidebar.py :: render_sidebar (Draft target) ----
        sql_log.clear()
        spy_records.clear()
        msgs_sb_draft = _install_streamlit_widget_harness(
            monkeypatch,
            button_label_clicks={"🚀 Solve Schedule": True},
            radio_values={"sidebar_solve_target_radio": "draft"},
            checkbox_values={"sidebar_use_rank_priority_mode": True},
        )
        assert _run_ui_until_rerun(render_sidebar) is True
        assert msgs_sb_draft["errors"] == []
        assert _samsara_sql_hits(sql_log) == []
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/ui/sidebar.py"
        assert spy_records[0].caller_func == "render_sidebar"
        assert spy_records[0].ranking_snapshots == bundle_off
        _assert_schedule_invariants(spy_records[0].result)
        assert _count_open_slots(spy_records[0].result) == 0
        _assert_pair_priority(spy_records[0].result, winner="Blair", loser="Alex")
        assert await _read_primary_published_state(factory) == initial_published
        draft_after_sb = await _read_draft_schedule_from_db(factory)
        assert draft_after_sb is not None
        assert draft_after_sb.grid_lookup == spy_records[0].result.grid_lookup

        # ---- PATH 6: src/ui/draft_sandbox_tab.py :: Save & Run CP-SAT on Draft ----
        sql_log.clear()
        spy_records.clear()
        msgs_draft_tab = _install_streamlit_widget_harness(
            monkeypatch,
            button_clicks={"btn_solve_draft_cp_sat": True},
            checkbox_values={
                "draft_use_rank_priority_chk": True,
                "draft_preserve_chk": False,
                "draft_strict_wk_chk": False,
            },
            selectbox_values={"draft_freeze_cutoff_select": 0},
        )
        assert (
            _run_ui_until_rerun(lambda: _render_draft_sandbox_tab(is_manager=True))
            is True
        )
        assert msgs_draft_tab["errors"] == []
        assert _samsara_sql_hits(sql_log) == []
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/ui/draft_sandbox_tab.py"
        assert spy_records[0].caller_func == "_render_draft_sandbox_tab"
        assert spy_records[0].ranking_snapshots == bundle_off
        _assert_schedule_invariants(spy_records[0].result)
        assert _count_open_slots(spy_records[0].result) == 0
        _assert_pair_priority(spy_records[0].result, winner="Blair", loser="Alex")
        assert await _read_primary_published_state(factory) == initial_published
        draft_after_tab = await _read_draft_schedule_from_db(factory)
        assert draft_after_tab is not None
        assert draft_after_tab.grid_lookup == spy_records[0].result.grid_lookup

        # Comparable full-cycle draft solves across Paths 4, 5, 6 are deterministic & identical
        assert (
            draft_after_cp.grid_lookup
            == draft_after_sb.grid_lookup
            == draft_after_tab.grid_lookup
        )

        # ---- PATH 1: src/state_persistence.py :: _persist_and_sync_state(re_solve=True) ----
        sql_log.clear()
        spy_records.clear()
        _persist_and_sync_state(
            re_solve=True,
            anchor_ref=False,
            config_update=cfg,
            auth_context=_MGR_CTX,
        )
        assert _samsara_sql_hits(sql_log) == []
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/state_persistence.py"
        assert spy_records[0].caller_func == "_persist_and_sync_state_async"
        assert spy_records[0].ranking_snapshots == bundle_off
        _assert_schedule_invariants(spy_records[0].result)
        assert _count_open_slots(spy_records[0].result) == 0
        _assert_pair_priority(spy_records[0].result, winner="Blair", loser="Alex")

        persisted_rows, persisted_grid, _ = await _read_primary_published_state(factory)
        assert len(persisted_rows) == 56  # 14 days * 2 vans * 2 shifts
        assert persisted_grid == {
            f"{t}|{v}|{s}": drv
            for (t, v, s), drv in spy_records[0].result.grid_lookup.items()
        }
        assert state.foreign_writes == []
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", sql_listener)


# ==============================================================================
# 3. ALL 6 TRIGGER PATHS IN ENABLED-MODE (REVIEWED ACTIVATION + PRIORITY REVERSAL)
# ==============================================================================


@pytest.mark.asyncio
async def test_all_six_trigger_paths_enabled_mode_parity_and_seat_priority_reversal(
    isolated_sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Activates scorecard ranking inputs via reviewed consent and traces all 6 real trigger paths.

    Proves:
    - Exact `DriverRankingSnapshot` parity with `load_rankings_bundle_db` preview across all 6 paths.
    - Scorecard inputs reverse `(Alex, Blair)` rank order relative to off-mode, AND every single
      one of the 6 trigger paths reverses actual CP-SAT shift/van allocation (`Alex` now wins
      5/wk and contested Van `101` over `Blair`).
    - Paths 2–6 preserve primary published DB assignments; Path 1 persists the enabled-mode solve.
    """
    engine, factory = isolated_sqlite_env
    primary_start, next_start = _recent_cycle_starts()
    _fleet, drivers, primary_cd, cfg = await _seed_inversion_fixture(
        factory, primary_start=primary_start
    )

    _, _, _, _, _, bundle_off = await load_rankings_bundle_db(
        drivers,
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=factory,
    )
    assert bundle_off["Blair"].final_shift_rank == 1
    assert bundle_off["Alex"].final_shift_rank == 4

    # Reviewed activation strictly inside isolated SQLite DB
    shadow = await compute_scorecard_mode_comparison(
        drivers,
        auth_context=_MGR_CTX,
        session_factory=factory,
    )
    assert shadow.current_policy.use_scorecard_ranking_inputs is False
    assert shadow.moved_driver_count >= 2

    act_res = await activate_scorecard_ranking_inputs(
        drivers,
        reviewed_fingerprint=shadow.comparison_fingerprint,
        auth_context=_MGR_CTX,
        event_id="evt-40a-activate",
        session_factory=factory,
    )
    assert act_res.changed is True
    assert act_res.policy.use_scorecard_ranking_inputs is True

    bundle_policy_on, _, _, _, _, bundle_on = await load_rankings_bundle_db(
        drivers,
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=factory,
    )
    assert bundle_policy_on.use_scorecard_ranking_inputs is True
    assert bundle_on["Alex"].final_shift_rank == 1
    assert bundle_on["Blair"].final_shift_rank == 4
    assert bundle_on != bundle_off

    initial_published = await _read_primary_published_state(factory)
    spy_records = _install_solver_spy(monkeypatch)
    sql_log, sql_listener = _capture_sql(engine)

    try:
        state = _hydrate_manager_session_state(monkeypatch)

        # ---- PATH 2: src/schedule_manager.py :: build_next_block_schedule_for_stack ----
        sql_log.clear()
        spy_records.clear()
        stack_helper_res = build_next_block_schedule_for_stack(
            state.schedule_result,
            next_start,
            sync_30d_and_boosts=False,
            solve_immediately=True,
            auth_context=_MGR_CTX,
        )
        assert len(_samsara_sql_hits(sql_log)) >= 1
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/schedule_manager.py"
        assert spy_records[0].ranking_snapshots == bundle_on
        _assert_schedule_invariants(stack_helper_res)
        assert _count_open_slots(stack_helper_res) == 0
        _assert_pair_priority(stack_helper_res, winner="Alex", loser="Blair")
        assert await _read_primary_published_state(factory) == initial_published

        # ---- PATH 3: src/ui/control_panel_tab.py :: Solve & Stack ----
        sql_log.clear()
        spy_records.clear()
        msgs_cp_stack = _install_streamlit_widget_harness(
            monkeypatch,
            button_label_clicks={"➕ Solve & Stack on Top of Current Schedule": True},
            date_values={"cp_start_date_picker": next_start},
        )
        assert _run_ui_until_rerun(_render_control_panel_tab) is True
        assert msgs_cp_stack["errors"] == []
        assert len(_samsara_sql_hits(sql_log)) >= 1
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/ui/control_panel_tab.py"
        assert spy_records[0].ranking_snapshots == bundle_on
        _assert_schedule_invariants(spy_records[0].result)
        assert _count_open_slots(spy_records[0].result) == 0
        _assert_pair_priority(spy_records[0].result, winner="Alex", loser="Blair")
        assert await _read_primary_published_state(factory) == initial_published

        # ---- PATH 4: src/ui/control_panel_tab.py :: Solve into Draft Sandbox ----
        sql_log.clear()
        spy_records.clear()
        msgs_cp_draft = _install_streamlit_widget_harness(
            monkeypatch,
            button_label_clicks={"🧪 Solve into Draft Sandbox (Private)": True},
            date_values={"cp_start_date_picker": primary_cd.week1_start},
        )
        assert _run_ui_until_rerun(_render_control_panel_tab) is True
        assert msgs_cp_draft["errors"] == []
        assert len(_samsara_sql_hits(sql_log)) >= 1
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/ui/control_panel_tab.py"
        assert spy_records[0].ranking_snapshots == bundle_on
        _assert_schedule_invariants(spy_records[0].result)
        assert _count_open_slots(spy_records[0].result) == 0
        _assert_pair_priority(spy_records[0].result, winner="Alex", loser="Blair")
        assert await _read_primary_published_state(factory) == initial_published
        draft_after_cp = await _read_draft_schedule_from_db(factory)
        assert draft_after_cp is not None
        assert draft_after_cp.grid_lookup == spy_records[0].result.grid_lookup

        # ---- PATH 5: src/ui/sidebar.py :: render_sidebar (Draft target) ----
        sql_log.clear()
        spy_records.clear()
        msgs_sb_draft = _install_streamlit_widget_harness(
            monkeypatch,
            button_label_clicks={"🚀 Solve Schedule": True},
            radio_values={"sidebar_solve_target_radio": "draft"},
            checkbox_values={"sidebar_use_rank_priority_mode": True},
        )
        assert _run_ui_until_rerun(render_sidebar) is True
        assert msgs_sb_draft["errors"] == []
        assert len(_samsara_sql_hits(sql_log)) >= 1
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/ui/sidebar.py"
        assert spy_records[0].ranking_snapshots == bundle_on
        _assert_schedule_invariants(spy_records[0].result)
        assert _count_open_slots(spy_records[0].result) == 0
        _assert_pair_priority(spy_records[0].result, winner="Alex", loser="Blair")
        assert await _read_primary_published_state(factory) == initial_published
        draft_after_sb = await _read_draft_schedule_from_db(factory)
        assert draft_after_sb is not None
        assert draft_after_sb.grid_lookup == spy_records[0].result.grid_lookup

        # ---- PATH 6: src/ui/draft_sandbox_tab.py :: Save & Run CP-SAT on Draft ----
        sql_log.clear()
        spy_records.clear()
        msgs_draft_tab = _install_streamlit_widget_harness(
            monkeypatch,
            button_clicks={"btn_solve_draft_cp_sat": True},
            checkbox_values={
                "draft_use_rank_priority_chk": True,
                "draft_preserve_chk": False,
                "draft_strict_wk_chk": False,
            },
            selectbox_values={"draft_freeze_cutoff_select": 0},
        )
        assert (
            _run_ui_until_rerun(lambda: _render_draft_sandbox_tab(is_manager=True))
            is True
        )
        assert msgs_draft_tab["errors"] == []
        assert len(_samsara_sql_hits(sql_log)) >= 1
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/ui/draft_sandbox_tab.py"
        assert spy_records[0].ranking_snapshots == bundle_on
        _assert_schedule_invariants(spy_records[0].result)
        assert _count_open_slots(spy_records[0].result) == 0
        _assert_pair_priority(spy_records[0].result, winner="Alex", loser="Blair")
        assert await _read_primary_published_state(factory) == initial_published
        draft_after_tab = await _read_draft_schedule_from_db(factory)
        assert draft_after_tab is not None
        assert draft_after_tab.grid_lookup == spy_records[0].result.grid_lookup

        # Deterministic enabled-mode assignment parity across full-cycle Paths 4, 5, 6
        assert (
            draft_after_cp.grid_lookup
            == draft_after_sb.grid_lookup
            == draft_after_tab.grid_lookup
        )

        # ---- PATH 1: src/state_persistence.py :: _persist_and_sync_state(re_solve=True) ----
        sql_log.clear()
        spy_records.clear()
        _persist_and_sync_state(
            re_solve=True,
            anchor_ref=False,
            config_update=cfg,
            auth_context=_MGR_CTX,
        )
        assert len(_samsara_sql_hits(sql_log)) >= 1
        assert len(spy_records) == 1
        assert spy_records[0].caller_file == "src/state_persistence.py"
        assert spy_records[0].ranking_snapshots == bundle_on
        _assert_schedule_invariants(spy_records[0].result)
        assert _count_open_slots(spy_records[0].result) == 0
        _assert_pair_priority(spy_records[0].result, winner="Alex", loser="Blair")

        # Exact assignment parity between Path 1 live solve and Paths 4/5/6 draft solves
        assert spy_records[0].result.grid_lookup == draft_after_cp.grid_lookup
        _, persisted_grid, _ = await _read_primary_published_state(factory)
        assert persisted_grid == {
            f"{t}|{v}|{s}": drv
            for (t, v, s), drv in spy_records[0].result.grid_lookup.items()
        }
        assert state.foreign_writes == []
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", sql_listener)


# ==============================================================================
# 4. SHORTAGE & MANUAL PIN PRECEDENCE (BOTH OFF-MODE AND ENABLED-MODE)
# ==============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "enabled"])
async def test_shortage_and_manual_pins_tier_grace_waterfall_both_modes(
    mode: str,
    isolated_sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies Tier 1 / Grace > Tier 2 hierarchy, rank waterfall, shortage spillover, and manual pin precedence.

    Runs identically in both off-mode (`False`) and reviewed enabled-mode (`True`):
    1. Vehicle shortage (1 active van = 7 Morning seats/wk across 4 drivers with `hard_min_wkly=1`):
       Tier 1 + Grace (`in_grace_period=True`, `< 5` scheduled shifts despite 1 unexcused call-out)
       strictly outrank Tier 2 (`70%` reliability -> `eff_max_wkly=1`) and absorb seats top-down.
    2. Driver/seat shortage (D-013a: 2 active vans = 14 Morning seats/wk across 2 Tier 1/Grace + 1 Tier 2):
       Tier 1 + Grace max at `5/wk` first, then Tier 2 spills above `eff_max_wkly` up to `base_max_wkly`
       to maintain 0 OPEN seats.
    3. Manual pin override (`upsert_driver_rank_override` pinning `Tier2Low` to `#1` with contested
       preferred Van `101`): D-013c sets `final_shift_rank == 1` WITHOUT lifting Tier 2 `eff_max_wkly`
       cap, AND pinned `#1 Tier2Low` wins contested Van `101` on shared workdays in a real trigger-path solve.
    """
    _engine, factory = isolated_sqlite_env
    primary_start, _ = _recent_cycle_starts()
    fleet_two = [_make_van("101"), _make_van("102")]
    cd = CycleDateConfig(week1_start=primary_start, cycle_length_days=14)
    cfg = SolverConfig(
        use_rank_priority_mode=True,
        num_search_workers=1,
        time_limit_seconds=10.0,
        preserve_existing_schedule=False,
        enforce_exact_weekly_targets=False,
    )

    morning_drivers = [
        _make_driver(
            "Tier1Top",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=1,
            preferred_vehicles=["101"],
        ),
        _make_driver(
            "GraceNew",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=1,
            preferred_vehicles=["102"],
        ),
        _make_driver(
            "Tier1Mid",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=1,
            preferred_vehicles=["102"],
        ),
        _make_driver(
            "Tier2Low",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=1,
            preferred_vehicles=["101"],
        ),
    ]
    afternoon_drivers = [
        _make_driver(
            "Pm1",
            shift_type="Afternoon",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=1,
            available_weekdays=[0, 1, 2, 3, 4],
        ),
        _make_driver(
            "Pm2",
            shift_type="Afternoon",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=1,
            available_weekdays=[0, 1, 2, 3, 4],
        ),
        _make_driver(
            "Pm3",
            shift_type="Afternoon",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=1,
            available_weekdays=[2, 3, 4, 5, 6],
        ),
        _make_driver(
            "Pm4",
            shift_type="Afternoon",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=1,
            available_weekdays=[0, 1, 4, 5, 6],
        ),
    ]
    all_drivers = [*morning_drivers, *afternoon_drivers]
    now_utc = datetime.now(UTC)
    day_meta = {t: (wk, lbl, iso) for t, wk, lbl, iso in cd.day_labels}
    valid_vids = {v.vehicle_id for v in fleet_two}

    # Seed scheduled shift counts:
    # - Tier1Top, Tier1Mid, Tier2Low: 10 scheduled shifts each (outside grace >= 5)
    # - GraceNew: ONLY 3 scheduled shifts (< min_scheduled_shifts_for_tier2=5 -> in_grace_period=True!)
    # - Tier2Low has 3 unexcused call-outs -> 70% reliability -> Tier 2 (eff_max_wkly == hard_min_wkly == 1)
    # - GraceNew has 1 unexcused call-out -> 66.7% raw reliability, STILL Tier 1 via Grace!
    assignments_spec: list[tuple[int, str, str, str]] = []
    for d_i in range(10):
        assignments_spec.append((d_i, "101", "Morning", "Tier1Top"))
        assignments_spec.append((d_i, "102", "Morning", "Tier1Mid"))
        assignments_spec.append((d_i, "101", "Afternoon", "Tier2Low"))
    for d_i in range(3):
        assignments_spec.append((d_i, "102", "Afternoon", "GraceNew"))

    async with factory() as db:
        db.add(
            SystemConstraintParamsORM.from_domain(
                SystemConstraintParams(
                    total_driver_headcount=len(all_drivers),
                    morning_drivers_headcount=4,
                    afternoon_drivers_headcount=4,
                ),
                row_id=1,
            )
        )
        db.add(CycleDateConfigORM.from_domain(cd, row_id=1))
        db.add(SolverConfigORM.from_domain(cfg, row_id=1))
        for idx, van in enumerate(fleet_two):
            db.add(VehicleSpecORM.from_domain(van, display_order=idx))
        await db.flush()
        for idx, drv in enumerate(all_drivers):
            db.add(
                DriverProfileORM.from_domain(
                    drv, roster_order=idx, valid_vehicle_ids=valid_vids
                )
            )

        grid_ser: dict[str, str] = {}
        drv_ser: dict[str, list[str]] = {}
        for day_idx, vid, s_key, d_name in assignments_spec:
            wk_num, day_lbl, iso_dt = day_meta[day_idx]
            db.add(
                AssignmentRecordORM(
                    day_idx=day_idx,
                    week_num=wk_num,
                    day_label=day_lbl,
                    calendar_date=iso_dt,
                    vehicle=vid,
                    shift=s_key,
                    driver=d_name,
                )
            )
            grid_ser[f"{day_idx}|{vid}|{s_key}"] = d_name
            drv_ser[f"{d_name}|{day_idx}"] = [s_key, vid]

        db.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                objective_value=0.0,
                solve_time_seconds=0.05,
                grid_lookup_serialized=grid_ser,
                driver_lookup_serialized=drv_ser,
                saved_at=now_utc,
            )
        )
        # Call-outs: 3 unexcused for Tier2Low (70% -> Tier 2), 1 unexcused for GraceNew (still Tier 1 Grace!)
        for d_i in (0, 1, 2):
            db.add(
                CallOutRecordORM(
                    week_of=primary_start.isoformat(),
                    day_idx=d_i,
                    day_label=day_meta[d_i][1],
                    driver="Tier2Low",
                    calendar_date=day_meta[d_i][2],
                    vehicle="101",
                    shift="Afternoon",
                    notes="Unexcused absence",
                    is_excused=False,
                    incident_category="unexcused_callout",
                    created_at=now_utc,
                )
            )
        db.add(
            CallOutRecordORM(
                week_of=primary_start.isoformat(),
                day_idx=0,
                day_label=day_meta[0][1],
                driver="GraceNew",
                calendar_date=day_meta[0][2],
                vehicle="102",
                shift="Afternoon",
                notes="New hire absence during grace",
                is_excused=False,
                incident_category="unexcused_callout",
                created_at=now_utc,
            )
        )

        db.add(
            RankingPolicyConfigORM(
                id=1,
                enabled=True,
                tier1_reliability_threshold=95.0,
                tier2_floor_reliability_pct=70.0,
                tardy_weight=0.5,
                lookback_days=60,
                min_scheduled_shifts_for_tier2=5,
                legacy_review_acknowledged=True,
                use_scorecard_ranking_inputs=False,
                driving_target_minutes=390,
                min_performance_shifts=3,
                morning_shift_start_time=time(6, 0),
                afternoon_shift_start_time=time(14, 30),
                shift_midpoint_cutoff_time=time(12, 0),
                short_shift_display_minutes=360,
                scorecard_drive_weight=Decimal("50.0000"),
                scorecard_on_time_weight=Decimal("30.0000"),
                scorecard_speed_weight=Decimal("20.0000"),
                scorecard_target_weight=Decimal("0.0000"),
                scorecard_incomplete_weight=Decimal("0.0000"),
                updated_by=_MGR_EMAIL,
                updated_at=now_utc,
            )
        )
        db.add_all(
            [
                RankingMetricDefinitionORM(
                    metric_key="legacy_quality",
                    display_name="Legacy Quality",
                    is_builtin=False,
                    is_active=True,
                    weight=70.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_PERCENT_0_100,
                    display_order=1,
                ),
                RankingMetricDefinitionORM(
                    metric_key=BUILTIN_METRIC_ON_TIME,
                    display_name="On-Time Arrival %",
                    is_builtin=True,
                    is_active=True,
                    weight=30.0,
                    direction=DIRECTION_HIGHER_IS_BETTER,
                    normalization_mode=NORM_MODE_PERCENT_0_100,
                    display_order=2,
                ),
            ]
        )
        await db.flush()
        # Legacy performance: Tier1Top (96) > GraceNew (82) > Tier1Mid (65); Tier2Low has 99 (still Tier 2!)
        for d_name, val in (
            ("Tier1Top", 96.0),
            ("GraceNew", 82.0),
            ("Tier1Mid", 65.0),
            ("Tier2Low", 99.0),
        ):
            db.add(
                DriverRankingValueORM(
                    driver_name=d_name,
                    metric_key="legacy_quality",
                    numeric_value=val,
                    updated_by=_MGR_EMAIL,
                    updated_at=now_utc,
                )
            )

        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=primary_start,
            window_end_date=primary_start + timedelta(days=13),
            source_basenames_json=["summary.csv", "shifts.csv"],
            file_sha256_hashes_json={
                "summary.csv": "sha-s-short",
                "shifts.csv": "sha-sh-short",
            },
            content_set_digest="digest-40a-shortage",
            preview_digest="preview-40a-shortage",
            inserted_shift_count=16,
            updated_shift_count=0,
            unchanged_shift_count=0,
            skipped_shift_count=0,
            actor=_MGR_EMAIL,
            created_at=now_utc,
            committed_at=now_utc,
            version=1,
        )
        db.add(batch)
        await db.flush()
        # Scorecard performance: Tier1Top (390m, 0.1%) > GraceNew (370m, 0.5%) > Tier1Mid (330m, 2.5%);
        # Tier2Low has top scorecard numbers (395m, 0.0%) yet MUST remain Tier 2 behind Tier 1 & Grace!
        for d_name, (drv_min, spd_sec) in (
            ("Tier1Top", (390, 20)),
            ("GraceNew", (370, 100)),
            ("Tier1Mid", (330, 500)),
            ("Tier2Low", (395, 0)),
        ):
            db.add(
                SamsaraDriverMappingORM(
                    source_key=f"name:{d_name.lower()}",
                    source_label=d_name,
                    scheduler_driver_name=d_name,
                    actor=_MGR_EMAIL,
                )
            )
            for s_idx in range(3):
                s_date = primary_start + timedelta(days=s_idx + 1)
                db.add(
                    SamsaraShiftRecordORM(
                        canonical_driver_key=f"scheduler:{d_name.lower()}",
                        shift_date=s_date,
                        driving_seconds=drv_min * 60,
                        break_seconds=30 * 60,
                        speeding_seconds=spd_sec,
                        on_duty_seconds=(drv_min + 60) * 60,
                        speed_tracked_seconds=20_000,
                        duty_record_incomplete=False,
                        quality_codes_json=[],
                        samsara_shift_id=f"SH-SHORT-{d_name.upper()}-{s_idx}",
                        natural_shift_key=f"nat:short:{d_name.lower()}:{s_date.isoformat()}:1",
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                        version=1,
                    )
                )
        await db.commit()

    if mode == "enabled":
        shadow = await compute_scorecard_mode_comparison(
            all_drivers, auth_context=_MGR_CTX, session_factory=factory
        )
        act_res = await activate_scorecard_ranking_inputs(
            all_drivers,
            reviewed_fingerprint=shadow.comparison_fingerprint,
            auth_context=_MGR_CTX,
            event_id="evt-40a-shortage-enable",
            session_factory=factory,
        )
        assert act_res.policy.use_scorecard_ranking_inputs is True

    policy, _, _, _, _, snaps = await load_rankings_bundle_db(
        all_drivers,
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=factory,
    )
    assert policy.use_scorecard_ranking_inputs is (mode == "enabled")

    # Verify Tier 1 / Grace > Tier 2 hierarchy BEFORE any manual pin
    assert snaps["Tier1Top"].tier == 1 and snaps["Tier1Top"].in_grace_period is False
    assert snaps["GraceNew"].tier == 1 and snaps["GraceNew"].in_grace_period is True
    assert snaps["Tier1Mid"].tier == 1 and snaps["Tier1Mid"].in_grace_period is False
    assert snaps["Tier2Low"].tier == 2 and snaps["Tier2Low"].eff_max_wkly == 1
    assert [
        snaps[name].final_shift_rank
        for name in ("Tier1Top", "GraceNew", "Tier1Mid", "Tier2Low")
    ] == [1, 2, 3, 4]

    # --- Part A: Vehicle shortage (Van 102 grounded -> 7 Morning seats/wk for 4 drivers) ---
    fleet_one_van = [_make_van("101"), _make_van("102", status="Grounded")]
    res_veh_shortage = FleetScheduleSolver(
        fleet=fleet_one_van,
        drivers=all_drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=snaps,
    ).solve()
    _assert_schedule_invariants(res_veh_shortage)
    assert _count_open_slots(res_veh_shortage, shift="Morning") == 0
    totals_short = {
        name: sum(_weekly_worked_counts(res_veh_shortage, name))
        for name in ("Tier1Top", "GraceNew", "Tier1Mid", "Tier2Low")
    }
    # Every driver protected at hard_min_wkly=1/wk (2 over 2 weeks), Tier 1 & Grace absorb seats top-down
    assert all(tot >= 2 for tot in totals_short.values())
    assert sum(totals_short.values()) == 14
    assert totals_short["Tier2Low"] == 2  # capped at eff_max_wkly=1/wk
    assert (
        totals_short["Tier1Top"]
        >= totals_short["GraceNew"]
        >= totals_short["Tier1Mid"]
        >= totals_short["Tier2Low"]
    )
    assert totals_short["Tier1Top"] > totals_short["Tier2Low"]
    assert totals_short["GraceNew"] > totals_short["Tier2Low"]

    # --- Part B: Driver/seat shortage (D-013a: 2 vans = 14 Morning seats/wk with 3 Morning drivers) ---
    three_morning_drivers = [
        _make_driver(
            "Tier1Top", shift_type="Morning", min_wkly=3, max_wkly=5, hard_min_wkly=2
        ),
        _make_driver(
            "GraceNew", shift_type="Morning", min_wkly=3, max_wkly=5, hard_min_wkly=2
        ),
        _make_driver(
            "Tier2Low", shift_type="Morning", min_wkly=3, max_wkly=5, hard_min_wkly=2
        ),
        *afternoon_drivers,
    ]
    _, _, _, _, _, snaps_d_short = await load_rankings_bundle_db(
        three_morning_drivers,
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=factory,
    )
    assert snaps_d_short["Tier2Low"].tier == 2
    assert snaps_d_short["Tier2Low"].eff_max_wkly == 2
    res_driver_shortage = FleetScheduleSolver(
        fleet=fleet_two,
        drivers=three_morning_drivers,
        system_params=SystemConstraintParams(),
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=snaps_d_short,
    ).solve()
    _assert_schedule_invariants(res_driver_shortage)
    # Decision 1 / R-7: Each of the 3 Morning drivers requires min_weekend_days_off=1 (max 1 weekend shift/wk),
    # so across 4 Morning weekend seats/wk (2 vans x Sat/Sun) at most 3 weekend seats/wk can be filled (1 open/wk = 2 over 14d).
    assert _count_open_slots(res_driver_shortage, shift="Morning") == 2
    assert _weekly_worked_counts(res_driver_shortage, "Tier1Top") == (5, 5)
    assert _weekly_worked_counts(res_driver_shortage, "GraceNew") == (5, 5)
    t2_w1, t2_w2 = _weekly_worked_counts(res_driver_shortage, "Tier2Low")
    assert (
        t2_w1 == 3 and t2_w2 == 3
    )  # spilled above eff_max_wkly=2 up to max weekend-compliant capacity (3/wk)
    for m_name in ("Tier1Top", "GraceNew", "Tier2Low"):
        for wk_wknds in ((0, 6), (7, 13)):
            assert (
                sum(
                    1
                    for t in wk_wknds
                    if is_worked_driver_lookup_entry(
                        res_driver_shortage.driver_lookup.get((m_name, t), ("OFF", "—"))
                    )
                )
                <= 1
            )

    # --- Part C: Manual Pin Override (`Tier2Low` pinned to #1) via real trigger paths ---
    # Give Tier2Low hard_min_wkly=3 (eff_max_wkly=3 < base_max_wkly=5) so with Tier1Top
    # working 5/wk (5 + 3 = 8 > 7 days/wk), the Pigeonhole Principle guarantees shared
    # workdays where pinned #1 Tier2Low and #2 Tier1Top directly contest Van 101.
    pinned_drivers = [
        _make_driver(
            "Tier1Top",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4],
        ),
        _make_driver(
            "GraceNew",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["102"],
            available_weekdays=[2, 3, 4, 5, 6],
        ),
        _make_driver(
            "Tier1Mid",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            preferred_vehicles=["102"],
            available_weekdays=[0, 1, 4, 5, 6],
        ),
        _make_driver(
            "Tier2Low",
            shift_type="Morning",
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=3,
            preferred_vehicles=["101"],
            available_weekdays=[0, 1, 2, 3, 4],
        ),
        *afternoon_drivers,
    ]
    await upsert_driver_rank_override(
        "Tier2Low",
        manual_rank=1,
        override_reason="Route trainer pin",
        auth_context=_MGR_CTX,
        session_factory=factory,
    )
    _, _, _, _, _, snaps_pinned = await load_rankings_bundle_db(
        pinned_drivers,
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=factory,
    )
    # D-013c: manual pin sets final_shift_rank=1 WITHOUT lifting Tier 2 eff_max_wkly cap!
    assert snaps_pinned["Tier2Low"].final_shift_rank == 1
    assert snaps_pinned["Tier2Low"].is_manually_overridden is True
    assert snaps_pinned["Tier2Low"].tier == 2
    assert snaps_pinned["Tier2Low"].eff_max_wkly == 3
    assert snaps_pinned["Tier2Low"].base_max_wkly == 5
    assert snaps_pinned["Tier1Top"].final_shift_rank == 2
    assert snaps_pinned["GraceNew"].final_shift_rank == 3
    assert snaps_pinned["Tier1Mid"].final_shift_rank == 4

    # Persist updated driver profiles (`re_solve=False`) so primary historical assignments
    # stay untouched while Draft Sandbox Path 6 and Live Path 1 both evaluate `snaps_pinned`.
    _hydrate_manager_session_state(monkeypatch)
    _persist_and_sync_state(
        re_solve=False,
        anchor_ref=False,
        fleet_updates=fleet_two,
        driver_updates=pinned_drivers,
        config_update=cfg,
        auth_context=_MGR_CTX,
    )
    published_before_pinned_draft = await _read_primary_published_state(factory)

    # First prove Draft Sandbox Path 6 receives `snaps_pinned`, preserves primary DB, and obeys pin
    draft_seed = ScheduleResult(
        status="DRAFT",
        objective_value=0.0,
        solve_time_seconds=0.0,
        fleet=fleet_two,
        system_params=SystemConstraintParams(
            total_driver_headcount=len(pinned_drivers),
            morning_drivers_headcount=4,
            afternoon_drivers_headcount=4,
        ),
        cycle_dates=cd,
        driver_profiles=pinned_drivers,
        assignments=[],
        grid_lookup={},
        driver_lookup={},
        config=cfg,
    )
    await _save_draft_bundle_to_db(
        _serialize_schedule_result(draft_seed, block_label="Draft Pinned Check"),
        auth_context=_MGR_CTX,
    )
    _refresh_session_cache_from_db(auth_context=_MGR_CTX)

    spy_records = _install_solver_spy(monkeypatch)
    msgs_pinned_draft = _install_streamlit_widget_harness(
        monkeypatch,
        button_clicks={"btn_solve_draft_cp_sat": True},
        checkbox_values={
            "draft_use_rank_priority_chk": True,
            "draft_preserve_chk": False,
            "draft_strict_wk_chk": False,
        },
        selectbox_values={"draft_freeze_cutoff_select": 0},
    )
    assert (
        _run_ui_until_rerun(lambda: _render_draft_sandbox_tab(is_manager=True)) is True
    )
    assert msgs_pinned_draft["errors"] == []
    assert len(spy_records) == 1
    assert spy_records[0].ranking_snapshots == snaps_pinned
    res_pinned_draft = spy_records[0].result
    _assert_schedule_invariants(res_pinned_draft)
    assert _count_open_slots(res_pinned_draft) == 0
    assert await _read_primary_published_state(factory) == published_before_pinned_draft

    # Then exercise real Path 1 (`_persist_and_sync_state(re_solve=True)`) and confirm identical grid & pin precedence
    spy_records.clear()
    _persist_and_sync_state(
        re_solve=True,
        anchor_ref=False,
        fleet_updates=fleet_two,
        driver_updates=pinned_drivers,
        config_update=cfg,
        auth_context=_MGR_CTX,
    )
    assert len(spy_records) == 1
    assert spy_records[0].ranking_snapshots == snaps_pinned
    res_pinned = spy_records[0].result
    _assert_schedule_invariants(res_pinned)
    assert _count_open_slots(res_pinned) == 0
    assert res_pinned.grid_lookup == res_pinned_draft.grid_lookup

    # Tier2Low stays capped at eff_max_wkly=3/wk despite #1 pin, while winning contested Van 101!
    p_w1, p_w2 = _weekly_worked_counts(res_pinned, "Tier2Low")
    assert (p_w1, p_w2) == (3, 3)
    shared_days = [
        t
        for t in range(14)
        if is_worked_driver_lookup_entry(
            res_pinned.driver_lookup.get(("Tier2Low", t), ("OFF", "—"))
        )
        and is_worked_driver_lookup_entry(
            res_pinned.driver_lookup.get(("Tier1Top", t), ("OFF", "—"))
        )
    ]
    assert len(shared_days) >= 1
    for t in shared_days:
        assert res_pinned.driver_lookup[("Tier2Low", t)][1] == "101", (
            f"[{mode}] Pinned #1 Tier2Low failed to win contested Van 101 on day {t}"
        )


# ==============================================================================
# 5. ROW 40b: SOLVER INVARIANTS, FAILURE NO-WRITE SAFETY & 7-VAN/18-DRIVER BENCHMARK
# ==============================================================================


def _assert_consecutive_streak_cap(
    result: ScheduleResult,
    *,
    preceding_block: ScheduleResult | None = None,
    max_streak: int = 6,
) -> None:
    """Verifies every active driver respects the <=6 consecutive-day cap including cross-block history."""
    num_days = int(result.cycle_dates.cycle_length_days)
    for drv in result.driver_profiles:
        if drv.status != "Active":
            continue
        prior_streak = 0
        if preceding_block is not None:
            prev_len = int(preceding_block.cycle_dates.cycle_length_days)
            for t in range(prev_len - 1, -1, -1):
                if is_worked_driver_lookup_entry(
                    preceding_block.driver_lookup.get((drv.name, t), ("OFF", "—"))
                ):
                    prior_streak += 1
                else:
                    break
        streak = prior_streak
        for t in range(num_days):
            if is_worked_driver_lookup_entry(
                result.driver_lookup.get((drv.name, t), ("OFF", "—"))
            ):
                streak += 1
                assert streak <= max_streak, (
                    f"{drv.name} exceeded {max_streak}-day consecutive cap on day {t} (streak={streak})"
                )
            else:
                streak = 0


@pytest.mark.asyncio
@pytest.mark.parametrize("strict_targets", [False, True], ids=["ordinary", "strict"])
async def test_40b_strict_target_settings_both_modes_with_scorecard_inputs(
    strict_targets: bool,
    isolated_sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Proves both `enforce_exact_weekly_targets=False` and `True` honor enabled scorecard rankings."""
    from src.solver import solve_schedule

    _engine, factory = isolated_sqlite_env
    primary_start, _ = _recent_cycle_starts()
    fleet, drivers, cd, _ = await _seed_inversion_fixture(
        factory, primary_start=primary_start
    )

    shadow = await compute_scorecard_mode_comparison(
        drivers, auth_context=_MGR_CTX, session_factory=factory
    )
    act = await activate_scorecard_ranking_inputs(
        drivers,
        reviewed_fingerprint=shadow.comparison_fingerprint,
        auth_context=_MGR_CTX,
        event_id=f"evt-40b-strict-{strict_targets}",
        session_factory=factory,
    )
    assert act.policy.use_scorecard_ranking_inputs is True

    pol, _, _, _, _, snaps = await load_rankings_bundle_db(
        drivers, auth_context=_MGR_CTX, seed_defaults=False, session_factory=factory
    )
    assert pol.use_scorecard_ranking_inputs is True
    assert snaps["Alex"].final_shift_rank == 1
    assert snaps["Blair"].final_shift_rank == 4

    cfg = SolverConfig(
        use_rank_priority_mode=True,
        enforce_exact_weekly_targets=strict_targets,
        num_search_workers=1,
        time_limit_seconds=10.0,
    )
    res = solve_schedule(
        fleet=fleet,
        drivers=drivers,
        system_params=SystemConstraintParams(
            total_driver_headcount=len(drivers),
            morning_drivers_headcount=4,
            afternoon_drivers_headcount=4,
        ),
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=snaps,
    )
    assert res.status == "OPTIMAL"
    _assert_schedule_invariants(res)
    _assert_consecutive_streak_cap(res)
    assert _count_open_slots(res) == 0
    _assert_pair_priority(res, winner="Alex", loser="Blair", contested_van="101")


@pytest.mark.asyncio
@pytest.mark.parametrize("strict_targets", [False, True], ids=["ordinary", "strict"])
async def test_40b_weekend_rest_d013a_hierarchy_with_scorecard_inputs(
    strict_targets: bool,
    isolated_sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Proves D-013a Coverage > Weekend Rest > Tier 2 cap with enabled scorecard inputs from real SQLite."""
    from src.solver import solve_schedule

    _engine, factory = isolated_sqlite_env
    primary_start, _ = _recent_cycle_starts()
    # Use a Monday start (like the external D-013a oracle) so day 5 and day 12 are calendar Saturdays
    monday_start = primary_start + timedelta(days=1)
    assert monday_start.weekday() == 0
    cd = CycleDateConfig(week1_start=monday_start, cycle_length_days=14)
    fleet = [_make_van("101")]
    now_utc = datetime.now(UTC)

    def _build_cohort(*, c_can_work_sat: bool) -> list[DriverProfile]:
        out: list[DriverProfile] = []
        for shift in ("Morning", "Afternoon"):
            for key, days, min_w, floor_w in (
                ("A", [1, 2, 3, 6], 3, 3),
                ("B", [3, 4], 2, 2),
                ("C", [0, 5, 6] if c_can_work_sat else [0, 5], 2, 2),
            ):
                name = f"{key}{shift[0]}"
                out.append(
                    DriverProfile(
                        name=name,
                        shift_type=shift,
                        status="Active",
                        available_weekdays=days,
                        avail_days_per_wk=len(days),
                        min_weekend_days_off=0 if key == "C" else 2,
                        min_wkly=min_w,
                        hard_min_wkly=floor_w,
                        max_wkly=len(days),
                        target_w1=min_w,
                        target_w2=min_w,
                        target_2wk=2 * min_w,
                        two_person_qualified=True,
                        is_fill_in=False,
                    )
                )
        return out

    drivers_sat = _build_cohort(c_can_work_sat=True)
    day_meta = {t: (wk, lbl, iso) for t, wk, lbl, iso in cd.day_labels}

    async with factory() as db:
        db.add(
            SystemConstraintParamsORM.from_domain(
                SystemConstraintParams(
                    total_driver_headcount=6,
                    morning_drivers_headcount=3,
                    afternoon_drivers_headcount=3,
                ),
                row_id=1,
            )
        )
        db.add(CycleDateConfigORM.from_domain(cd, row_id=1))
        db.add(
            SolverConfigORM.from_domain(
                SolverConfig(
                    use_rank_priority_mode=True,
                    enforce_exact_weekly_targets=strict_targets,
                    num_search_workers=1,
                    time_limit_seconds=10.0,
                ),
                row_id=1,
            )
        )
        db.add(VehicleSpecORM.from_domain(fleet[0], display_order=0))
        await db.flush()
        for idx, drv in enumerate(drivers_sat):
            db.add(
                DriverProfileORM.from_domain(
                    drv, roster_order=idx, valid_vehicle_ids={"101"}
                )
            )

        # Seed 10 historical scheduled shifts per driver via HistoricalCycleRecordORM/HistoricalGridCellORM
        # (within the 60-day lookback window) so each driver has 10 scheduled shifts without FK collision on 1 van.
        from src.database import HistoricalCycleRecordORM, HistoricalGridCellORM

        hist_rec = HistoricalCycleRecordORM(
            record_id=f"hist-40b-wknd-{strict_targets}",
            cycle_label=f"Cycle: {monday_start.isoformat()} – {(monday_start + timedelta(days=13)).isoformat()}",
            saved_at=now_utc.isoformat(),
            driver_shift_counts={d.name: 10 for d in drivers_sat},
            driver_targets={d.name: 10 for d in drivers_sat},
            grid_lookup_serialized={},
            notes="Seeded historical attendance for D-013a weekend rest test",
            grid_cell_rows=[
                HistoricalGridCellORM(
                    record_id=f"hist-40b-wknd-{strict_targets}",
                    day_idx=d_i,
                    vehicle_id=f"H{idx + 1}",
                    shift=drv.shift_type,
                    assigned_value=drv.name,
                )
                for idx, drv in enumerate(drivers_sat)
                for d_i in range(10)
            ],
        )
        db.add(hist_rec)
        db.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                objective_value=0.0,
                solve_time_seconds=0.05,
                grid_lookup_serialized={},
                driver_lookup_serialized={},
                saved_at=now_utc,
            )
        )
        # Give CM and CA 4 unexcused call-outs -> 60% reliability -> Tier 2 (eff_max_wkly=2)
        for drv_name in ("CM", "CA"):
            for d_i in range(4):
                db.add(
                    CallOutRecordORM(
                        week_of=monday_start.isoformat(),
                        day_idx=d_i,
                        day_label=day_meta[d_i][1],
                        driver=drv_name,
                        calendar_date=day_meta[d_i][2],
                        vehicle="101",
                        shift="Morning" if drv_name == "CM" else "Afternoon",
                        notes="Unexcused call-out",
                        is_excused=False,
                        incident_category="unexcused_callout",
                        created_at=now_utc,
                    )
                )
        db.add(
            RankingPolicyConfigORM(
                id=1,
                enabled=True,
                tier1_reliability_threshold=95.0,
                tier2_floor_reliability_pct=70.0,
                tardy_weight=0.5,
                lookback_days=60,
                min_scheduled_shifts_for_tier2=5,
                legacy_review_acknowledged=True,
                use_scorecard_ranking_inputs=False,
                driving_target_minutes=390,
                min_performance_shifts=3,
                morning_shift_start_time=time(6, 0),
                afternoon_shift_start_time=time(14, 30),
                shift_midpoint_cutoff_time=time(12, 0),
                short_shift_display_minutes=360,
                scorecard_drive_weight=Decimal("50.0000"),
                scorecard_on_time_weight=Decimal("30.0000"),
                scorecard_speed_weight=Decimal("20.0000"),
                scorecard_target_weight=Decimal("0.0000"),
                scorecard_incomplete_weight=Decimal("0.0000"),
                updated_by=_MGR_EMAIL,
                updated_at=now_utc,
            )
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=monday_start,
            window_end_date=monday_start + timedelta(days=13),
            source_basenames_json=["summary.csv", "shifts.csv"],
            file_sha256_hashes_json={
                "summary.csv": "sha-40b-wknd-sum",
                "shifts.csv": "sha-40b-wknd-shf",
            },
            content_set_digest=f"digest-40b-wknd-{strict_targets}",
            preview_digest=f"preview-40b-wknd-{strict_targets}",
            inserted_shift_count=len(drivers_sat) * 3,
            updated_shift_count=0,
            unchanged_shift_count=0,
            skipped_shift_count=0,
            actor=_MGR_EMAIL,
            created_at=now_utc,
            committed_at=now_utc,
            version=1,
        )
        db.add(batch)
        await db.flush()
        # Give Tier 2 CM/CA the highest scorecard drive/speed metrics — D-013a must still govern!
        for drv in drivers_sat:
            drv_min = 395 if drv.name.startswith("C") else 360
            spd_sec = 0 if drv.name.startswith("C") else 250
            db.add(
                SamsaraDriverMappingORM(
                    source_key=f"name:{drv.name.lower()}",
                    source_label=drv.name,
                    scheduler_driver_name=drv.name,
                    actor=_MGR_EMAIL,
                )
            )
            for s_idx in range(3):
                s_date = monday_start + timedelta(days=s_idx + 1)
                db.add(
                    SamsaraShiftRecordORM(
                        canonical_driver_key=f"scheduler:{drv.name.lower()}",
                        shift_date=s_date,
                        driving_seconds=drv_min * 60,
                        break_seconds=30 * 60,
                        speeding_seconds=spd_sec,
                        on_duty_seconds=(drv_min + 60) * 60,
                        speed_tracked_seconds=20_000,
                        duty_record_incomplete=False,
                        quality_codes_json=[],
                        samsara_shift_id=f"SH-WKND-{drv.name}-{s_idx}",
                        natural_shift_key=f"nat:wknd:{drv.name.lower()}:{s_date.isoformat()}:1",
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                        version=1,
                    )
                )
        await db.commit()

    shadow = await compute_scorecard_mode_comparison(
        drivers_sat, auth_context=_MGR_CTX, session_factory=factory
    )
    act = await activate_scorecard_ranking_inputs(
        drivers_sat,
        reviewed_fingerprint=shadow.comparison_fingerprint,
        auth_context=_MGR_CTX,
        event_id=f"evt-40b-wknd-{strict_targets}",
        session_factory=factory,
    )
    assert act.policy.use_scorecard_ranking_inputs is True

    # Case A: C can work Saturday -> Weekend Rest beats Tier 2 cap so C covers Saturday (spilling to 3/wk)
    _, _, _, _, _, snaps_sat = await load_rankings_bundle_db(
        drivers_sat, auth_context=_MGR_CTX, seed_defaults=False, session_factory=factory
    )
    assert snaps_sat["CM"].tier == 2 and snaps_sat["CM"].eff_max_wkly == 2
    assert snaps_sat["CA"].tier == 2 and snaps_sat["CA"].eff_max_wkly == 2
    assert snaps_sat["AM"].tier == 1 and snaps_sat["AA"].tier == 1

    cfg = SolverConfig(
        use_rank_priority_mode=True,
        enforce_exact_weekly_targets=strict_targets,
        num_search_workers=1,
        time_limit_seconds=10.0,
    )
    res_rest = solve_schedule(
        fleet=fleet,
        drivers=drivers_sat,
        system_params=SystemConstraintParams(
            total_driver_headcount=6,
            morning_drivers_headcount=3,
            afternoon_drivers_headcount=3,
        ),
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=snaps_sat,
    )
    assert res_rest.status == "OPTIMAL"
    assert len(res_rest.assignments) == 28
    assert _count_open_slots(res_rest) == 0
    for sat_day in (5, 12):
        assert res_rest.grid_lookup[(sat_day, "101", "Morning")] == "CM"
        assert res_rest.grid_lookup[(sat_day, "101", "Afternoon")] == "CA"

    # Case B: C unavailable Saturday -> Decision 1 / R-7 enforces A's min_weekend_days_off=2 before coverage, leaving 4 Saturday seats OPEN
    drivers_no_sat = _build_cohort(c_can_work_sat=False)
    _, _, _, _, _, snaps_no_sat = await load_rankings_bundle_db(
        drivers_no_sat,
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=factory,
    )
    res_cov = solve_schedule(
        fleet=fleet,
        drivers=drivers_no_sat,
        system_params=SystemConstraintParams(
            total_driver_headcount=6,
            morning_drivers_headcount=3,
            afternoon_drivers_headcount=3,
        ),
        cycle_dates=cd,
        config=cfg,
        ranking_snapshots=snaps_no_sat,
    )
    assert res_cov.status == "OPTIMAL (4 Open Seats)"
    assert len(res_cov.assignments) == 24
    assert _count_open_slots(res_cov) == 4
    for sat_day in (5, 12):
        assert res_cov.grid_lookup[(sat_day, "101", "Morning")] == OPEN_SHIFT_LABEL
        assert res_cov.grid_lookup[(sat_day, "101", "Afternoon")] == OPEN_SHIFT_LABEL
        assert not is_worked_driver_lookup_entry(res_cov.driver_lookup[("AM", sat_day)])
        assert not is_worked_driver_lookup_entry(res_cov.driver_lookup[("AA", sat_day)])


@pytest.mark.asyncio
async def test_40b_two_person_crew_six_day_streak_and_fill_in_with_scorecard_inputs(
    isolated_sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Proves 2-person crew qualification, cross-block 6-day streak cap, and fill-in rules under enabled scorecard mode."""
    from src.models import SEAT_2_SUFFIX
    from src.solver import solve_schedule

    _engine, factory = isolated_sqlite_env
    primary_start, _ = _recent_cycle_starts()
    now_utc = datetime.now(UTC)

    fleet_crew = [
        VehicleSpec(vehicle_id="201", status="Active", shifts_per_day=2, crew_size=2),
        VehicleSpec(vehicle_id="202", status="Active", shifts_per_day=2, crew_size=1),
    ]
    # 5 Morning primary drivers (4 qualified, 1 unqualified #1 scorecard ace) + 1 #1 scorecard Fill-In
    # 201 (crew=2) + 202 (crew=1) = 3 Morning seats/day = 21 Morning seats/wk
    # 5 primary drivers * max_wkly=5 = 25/wk capacity >= 21/wk -> FillInAce must get 0 shifts!
    drivers_abundant = [
        DriverProfile(
            name="UnqualAce",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["201"],
            available_weekdays=[1, 2, 3, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=False,
            is_fill_in=False,
        ),
        DriverProfile(
            name="QualOne",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=10,
            target_w1=5,
            target_w2=5,
            preferred_vehicles=["201"],
            available_weekdays=[0, 1, 2, 3, 4],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="QualTwo",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=10,
            target_w1=5,
            target_w2=5,
            preferred_vehicles=["201"],
            available_weekdays=[0, 1, 2, 3, 4],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="QualThree",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["201"],
            available_weekdays=[2, 3, 4, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="QualFour",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            preferred_vehicles=["201"],
            available_weekdays=[0, 1, 4, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="FillInAce",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=0,
            max_wkly=5,
            hard_min_wkly=0,
            target_2wk=0,
            target_w1=0,
            target_w2=0,
            preferred_vehicles=["201", "202"],
            available_weekdays=[0, 1, 2, 3, 4, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=True,
        ),
        # 5 Afternoon primary drivers (5-day staggered availability -> fast OPTIMAL Pass 1, 0 Afternoon OPEN)
        DriverProfile(
            name="PmQual1",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=10,
            target_w1=5,
            target_w2=5,
            available_weekdays=[0, 1, 2, 3, 4],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="PmQual2",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=10,
            target_w1=5,
            target_w2=5,
            available_weekdays=[0, 1, 2, 3, 4],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="PmQual3",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[2, 3, 4, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="PmQual4",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[0, 1, 4, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
        DriverProfile(
            name="PmQual5",
            shift_type="Afternoon",
            status="Active",
            avail_days_per_wk=5,
            min_wkly=3,
            max_wkly=5,
            hard_min_wkly=2,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            available_weekdays=[1, 2, 3, 5, 6],
            min_weekend_days_off=0,
            two_person_qualified=True,
            is_fill_in=False,
        ),
    ]

    cd_prev = CycleDateConfig(week1_start=primary_start, cycle_length_days=14)
    cd_next = CycleDateConfig(
        week1_start=primary_start + timedelta(days=14), cycle_length_days=14
    )

    async with factory() as db:
        db.add(
            SystemConstraintParamsORM.from_domain(SystemConstraintParams(), row_id=1)
        )
        db.add(CycleDateConfigORM.from_domain(cd_prev, row_id=1))
        db.add(
            SolverConfigORM.from_domain(
                SolverConfig(use_rank_priority_mode=True), row_id=1
            )
        )
        for idx, van in enumerate(fleet_crew):
            db.add(VehicleSpecORM.from_domain(van, display_order=idx))
        await db.flush()
        for idx, drv in enumerate(drivers_abundant):
            db.add(
                DriverProfileORM.from_domain(
                    drv, roster_order=idx, valid_vehicle_ids={"201", "202"}
                )
            )
        db.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                objective_value=0.0,
                solve_time_seconds=0.05,
                grid_lookup_serialized={},
                driver_lookup_serialized={},
                saved_at=now_utc,
            )
        )
        db.add(
            RankingPolicyConfigORM(
                id=1,
                enabled=True,
                tier1_reliability_threshold=95.0,
                tier2_floor_reliability_pct=70.0,
                tardy_weight=0.5,
                lookback_days=60,
                min_scheduled_shifts_for_tier2=5,
                legacy_review_acknowledged=True,
                use_scorecard_ranking_inputs=False,
                driving_target_minutes=390,
                min_performance_shifts=3,
                morning_shift_start_time=time(6, 0),
                afternoon_shift_start_time=time(14, 30),
                shift_midpoint_cutoff_time=time(12, 0),
                short_shift_display_minutes=360,
                scorecard_drive_weight=Decimal("50.0000"),
                scorecard_on_time_weight=Decimal("30.0000"),
                scorecard_speed_weight=Decimal("20.0000"),
                scorecard_target_weight=Decimal("0.0000"),
                scorecard_incomplete_weight=Decimal("0.0000"),
                updated_by=_MGR_EMAIL,
                updated_at=now_utc,
            )
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=primary_start,
            window_end_date=primary_start + timedelta(days=13),
            source_basenames_json=["summary.csv", "shifts.csv"],
            file_sha256_hashes_json={
                "summary.csv": "sha-40b-crew-sum",
                "shifts.csv": "sha-40b-crew-shf",
            },
            content_set_digest="digest-40b-crew",
            preview_digest="preview-40b-crew",
            inserted_shift_count=len(drivers_abundant) * 3,
            updated_shift_count=0,
            unchanged_shift_count=0,
            skipped_shift_count=0,
            actor=_MGR_EMAIL,
            created_at=now_utc,
            committed_at=now_utc,
            version=1,
        )
        db.add(batch)
        await db.flush()
        # UnqualAce (#1) and FillInAce (#2) get top scorecard scores; hard rules must STILL exclude them!
        for drv_name, drv_min, spd_sec in (
            ("UnqualAce", 395, 0),
            ("FillInAce", 390, 10),
            ("QualOne", 385, 40),
            ("QualTwo", 370, 100),
            ("QualThree", 350, 200),
            ("QualFour", 330, 400),
            ("PmQual1", 385, 40),
            ("PmQual2", 375, 80),
            ("PmQual3", 365, 140),
            ("PmQual4", 355, 220),
            ("PmQual5", 345, 300),
        ):
            db.add(
                SamsaraDriverMappingORM(
                    source_key=f"name:{drv_name.lower()}",
                    source_label=drv_name,
                    scheduler_driver_name=drv_name,
                    actor=_MGR_EMAIL,
                )
            )
            for s_idx in range(3):
                s_date = primary_start + timedelta(days=s_idx + 1)
                db.add(
                    SamsaraShiftRecordORM(
                        canonical_driver_key=f"scheduler:{drv_name.lower()}",
                        shift_date=s_date,
                        driving_seconds=drv_min * 60,
                        break_seconds=30 * 60,
                        speeding_seconds=spd_sec,
                        on_duty_seconds=(drv_min + 60) * 60,
                        speed_tracked_seconds=20_000,
                        duty_record_incomplete=False,
                        quality_codes_json=[],
                        samsara_shift_id=f"SH-CREW-{drv_name.upper()}-{s_idx}",
                        natural_shift_key=f"nat:crew:{drv_name.lower()}:{s_date.isoformat()}:1",
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                        version=1,
                    )
                )
        await db.commit()

    shadow = await compute_scorecard_mode_comparison(
        drivers_abundant, auth_context=_MGR_CTX, session_factory=factory
    )
    act = await activate_scorecard_ranking_inputs(
        drivers_abundant,
        reviewed_fingerprint=shadow.comparison_fingerprint,
        auth_context=_MGR_CTX,
        event_id="evt-40b-crew-activate",
        session_factory=factory,
    )
    assert act.policy.use_scorecard_ranking_inputs is True

    _, _, _, _, _, snaps_abundant = await load_rankings_bundle_db(
        drivers_abundant,
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=factory,
    )
    assert snaps_abundant["UnqualAce"].final_shift_rank == 1

    # Preceding block: QualOne worked the last 5 consecutive days (days 9..13)
    prev_driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, t): ("OFF", "—") for d in drivers_abundant for t in range(14)
    }
    prev_grid: dict[tuple[int, str, str], str] = {}
    for t in range(9, 14):
        prev_driver_lookup[("QualOne", t)] = ("Morning", "201")
        prev_grid[(t, "201", "Morning")] = "QualOne"
    preceding_blk = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.05,
        fleet=fleet_crew,
        system_params=SystemConstraintParams(),
        cycle_dates=cd_prev,
        driver_profiles=drivers_abundant,
        assignments=[],
        grid_lookup=prev_grid,
        driver_lookup=prev_driver_lookup,
        config=SolverConfig(use_rank_priority_mode=True),
    )

    cfg = SolverConfig(
        use_rank_priority_mode=True,
        num_search_workers=1,
        time_limit_seconds=10.0,
    )
    res_abundant = solve_schedule(
        fleet=fleet_crew,
        drivers=drivers_abundant,
        system_params=SystemConstraintParams(),
        cycle_dates=cd_next,
        config=cfg,
        preceding_published_block=preceding_blk,
        ranking_snapshots=snaps_abundant,
    )
    assert res_abundant.status.startswith(("OPTIMAL", "FEASIBLE"))
    _assert_consecutive_streak_cap(
        res_abundant, preceding_block=preceding_blk, max_streak=6
    )

    # 1. 2-person crew: UnqualAce (#1 scorecard!) NEVER on 2-crew Van 201; both seats filled by distinct qualified drivers
    qualified_names = {"QualOne", "QualTwo", "QualThree", "QualFour", "FillInAce"}
    for t in range(14):
        s1 = res_abundant.grid_lookup[(t, "201", "Morning")]
        s2 = res_abundant.grid_lookup[(t, "201", f"Morning{SEAT_2_SUFFIX}")]
        assert s1 in qualified_names and s2 in qualified_names
        assert s1 != s2
        assert s1 != "UnqualAce" and s2 != "UnqualAce"

    # 2. Cross-block 6-day consecutive cap: QualOne had 5 prior days -> cannot work both day 0 AND day 1
    q1_d0 = is_worked_driver_lookup_entry(
        res_abundant.driver_lookup.get(("QualOne", 0), ("OFF", "—"))
    )
    q1_d1 = is_worked_driver_lookup_entry(
        res_abundant.driver_lookup.get(("QualOne", 1), ("OFF", "—"))
    )
    assert not (q1_d0 and q1_d1)

    # 3. Fill-in driver rule (primary covers demand): FillInAce gets 0 shifts despite #1 scorecard score!
    assert _weekly_worked_counts(res_abundant, "FillInAce") == (0, 0)

    # 4. Fill-in driver rule under shortage: cap Morning primary drivers at max_wkly=4 (5*4=20/wk < 21/wk demand)
    drivers_shortage = [
        (
            DriverProfile(
                name=d.name,
                shift_type=d.shift_type,
                status=d.status,
                avail_days_per_wk=d.avail_days_per_wk,
                min_wkly=d.min_wkly,
                max_wkly=4,
                hard_min_wkly=d.hard_min_wkly,
                target_2wk=8,
                target_w1=4,
                target_w2=4,
                preferred_vehicles=list(d.preferred_vehicles),
                available_weekdays=list(d.available_weekdays),
                min_weekend_days_off=d.min_weekend_days_off,
                two_person_qualified=d.two_person_qualified,
                is_fill_in=d.is_fill_in,
            )
            if (d.shift_type == "Morning" and not d.is_fill_in)
            else d
        )
        for d in drivers_abundant
    ]
    _, _, _, _, _, snaps_shortage = await load_rankings_bundle_db(
        drivers_shortage,
        auth_context=_MGR_CTX,
        seed_defaults=False,
        session_factory=factory,
    )
    res_fillin_shortage = solve_schedule(
        fleet=fleet_crew,
        drivers=drivers_shortage,
        system_params=SystemConstraintParams(),
        cycle_dates=cd_next,
        config=cfg,
        preceding_published_block=preceding_blk,
        ranking_snapshots=snaps_shortage,
    )
    assert res_fillin_shortage.status.startswith(("OPTIMAL", "FEASIBLE"))
    _assert_consecutive_streak_cap(
        res_fillin_shortage, preceding_block=preceding_blk, max_streak=6
    )
    # FillInAce steps in to cover the remaining open Morning slots (zero Morning OPEN!)
    for t in range(14):
        for shf_key in ("Morning", f"Morning{SEAT_2_SUFFIX}"):
            occ = res_fillin_shortage.grid_lookup[(t, "201", shf_key)]
            assert occ != OPEN_SHIFT_LABEL and occ != "UnqualAce"
        assert (
            res_fillin_shortage.grid_lookup[(t, "202", "Morning")] != OPEN_SHIFT_LABEL
        )
    fi_w1, fi_w2 = _weekly_worked_counts(res_fillin_shortage, "FillInAce")
    assert (fi_w1 + fi_w2) >= 2


@pytest.mark.asyncio
async def test_40b_mid_cycle_freeze_preserves_frozen_days_and_applies_scorecard_ranking_to_unfrozen(
    isolated_sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Proves mid-cycle freeze (`freeze_before_day_idx=7`) locks manual edits on Days 0–6 while unfrozen W2 obeys scorecard ranking."""
    from src.solver import solve_schedule

    _engine, factory = isolated_sqlite_env
    primary_start, _ = _recent_cycle_starts()
    fleet, drivers, cd, _ = await _seed_inversion_fixture(
        factory, primary_start=primary_start
    )

    shadow = await compute_scorecard_mode_comparison(
        drivers, auth_context=_MGR_CTX, session_factory=factory
    )
    act = await activate_scorecard_ranking_inputs(
        drivers,
        reviewed_fingerprint=shadow.comparison_fingerprint,
        auth_context=_MGR_CTX,
        event_id="evt-40b-freeze",
        session_factory=factory,
    )
    assert act.policy.use_scorecard_ranking_inputs is True
    _, _, _, _, _, snaps_on = await load_rankings_bundle_db(
        drivers, auth_context=_MGR_CTX, seed_defaults=False, session_factory=factory
    )
    assert snaps_on["Alex"].final_shift_rank == 1
    assert snaps_on["Blair"].final_shift_rank == 4

    # Construct a prior published schedule with a deliberate manual override on frozen Week 1:
    # Blair manually placed on Van 101 Day 2 Morning and Alex on Van 102 Day 2 Morning (opposite of scorecard rank!)
    prev_grid: dict[tuple[int, str, str], str] = {}
    prev_drv: dict[tuple[str, int], tuple[str, str]] = {
        (d.name, t): ("OFF", "—") for d in drivers for t in range(14)
    }
    w1_morning_plan = [
        ("Alex", "Dana"),  # Sun (0)
        ("Blair", "Dana"),  # Mon (1)
        (
            "Blair",
            "Alex",
        ),  # Tue (2) — manual override: Blair on Van 101, Alex on Van 102!
        ("Blair", "Cara"),  # Wed (3)
        ("Alex", "Cara"),  # Thu (4)
        ("Cara", "Dana"),  # Fri (5)
        ("Cara", "Dana"),  # Sat (6)
    ]
    w1_afternoon_plan = [
        ("Evan", "Hana"),
        ("Fran", "Hana"),
        ("Fran", "Evan"),
        ("Fran", "Gabe"),
        ("Evan", "Gabe"),
        ("Gabe", "Hana"),
        ("Gabe", "Hana"),
    ]
    for t in range(7):
        m1, m2 = w1_morning_plan[t]
        a1, a2 = w1_afternoon_plan[t]
        prev_grid[(t, "101", "Morning")] = m1
        prev_grid[(t, "102", "Morning")] = m2
        prev_grid[(t, "101", "Afternoon")] = a1
        prev_grid[(t, "102", "Afternoon")] = a2
        prev_drv[(m1, t)] = ("Morning", "101")
        prev_drv[(m2, t)] = ("Morning", "102")
        prev_drv[(a1, t)] = ("Afternoon", "101")
        prev_drv[(a2, t)] = ("Afternoon", "102")

    previous_res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.05,
        fleet=fleet,
        system_params=SystemConstraintParams(
            total_driver_headcount=len(drivers),
            morning_drivers_headcount=4,
            afternoon_drivers_headcount=4,
        ),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=prev_grid,
        driver_lookup=prev_drv,
        config=SolverConfig(use_rank_priority_mode=True),
    )

    cfg_frozen = SolverConfig(
        use_rank_priority_mode=True,
        freeze_before_day_idx=7,
        num_search_workers=1,
        time_limit_seconds=10.0,
    )
    res_frozen = solve_schedule(
        fleet=fleet,
        drivers=drivers,
        system_params=previous_res.system_params,
        cycle_dates=cd,
        config=cfg_frozen,
        previous_result=previous_res,
        ranking_snapshots=snaps_on,
    )
    assert res_frozen.status.startswith("OPTIMAL")
    _assert_schedule_invariants(res_frozen)
    _assert_consecutive_streak_cap(res_frozen)
    assert _count_open_slots(res_frozen) == 0

    # Frozen Week 1 (days 0..6) including manual override on Day 2 is 100% preserved untouched!
    for t in range(7):
        for vid in ("101", "102"):
            for shf in ("Morning", "Afternoon"):
                assert res_frozen.grid_lookup[(t, vid, shf)] == prev_grid[(t, vid, shf)]
    assert res_frozen.grid_lookup[(2, "101", "Morning")] == "Blair"
    assert res_frozen.grid_lookup[(2, "102", "Morning")] == "Alex"

    # Unfrozen Week 2 (days 7..13) obeys enabled scorecard ranking: Alex (#1) gets 5 shifts & wins Van 101!
    _, alex_w2 = _weekly_worked_counts(res_frozen, "Alex")
    _, blair_w2 = _weekly_worked_counts(res_frozen, "Blair")
    assert alex_w2 == 5
    assert alex_w2 > blair_w2
    w2_contested = [
        t
        for t in range(7, 14)
        if is_worked_driver_lookup_entry(
            res_frozen.driver_lookup.get(("Alex", t), ("OFF", "—"))
        )
        and is_worked_driver_lookup_entry(
            res_frozen.driver_lookup.get(("Blair", t), ("OFF", "—"))
        )
    ]
    assert len(w2_contested) >= 1
    for t in w2_contested:
        assert res_frozen.driver_lookup[("Alex", t)][1] == "101"


@pytest.mark.asyncio
async def test_40b_failure_no_write_safety_infeasible_and_timeout_with_scorecard_inputs(
    isolated_sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proves genuine CP-SAT `INFEASIBLE` AND `TIMEOUT` (`UNKNOWN`) leave published, draft, and stacked DB state 100% untouched."""
    from ortools.sat.python import cp_model

    from src.state_persistence import _persist_and_sync_state_async

    engine, factory = isolated_sqlite_env
    primary_start, next_start = _recent_cycle_starts()
    fleet, drivers, cd, cfg = await _seed_inversion_fixture(
        factory, primary_start=primary_start
    )

    # Activate enabled scorecard mode
    shadow = await compute_scorecard_mode_comparison(
        drivers, auth_context=_MGR_CTX, session_factory=factory
    )
    act = await activate_scorecard_ranking_inputs(
        drivers,
        reviewed_fingerprint=shadow.comparison_fingerprint,
        auth_context=_MGR_CTX,
        event_id="evt-40b-nowrite",
        session_factory=factory,
    )
    assert act.policy.use_scorecard_ranking_inputs is True

    # Seed an existing Draft (`id=2`) and an existing Stacked Block (`id=3`) alongside Primary (`id=1`)
    draft_seed = ScheduleResult(
        status="DRAFT — OPTIMAL",
        objective_value=1.0,
        solve_time_seconds=0.05,
        fleet=fleet,
        system_params=SystemConstraintParams(
            total_driver_headcount=len(drivers),
            morning_drivers_headcount=4,
            afternoon_drivers_headcount=4,
        ),
        cycle_dates=cd,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup={(0, "101", "Morning"): "Alex"},
        driver_lookup={("Alex", 0): ("Morning", "101")},
        config=cfg,
    )
    await _save_draft_bundle_to_db(
        _serialize_schedule_result(draft_seed, block_label="Sentinel Draft"),
        auth_context=_MGR_CTX,
    )
    async with factory() as db:
        import json

        db.add(
            ActiveScheduleMetadataORM(
                id=STACKED_BLOCKS_META_ID,
                status="STACKED_BLOCKS",
                grid_lookup_serialized={
                    db_mod.PAYLOAD_JSON_KEY: json.dumps(
                        {
                            "blocks": [
                                {
                                    "block_id": next_start.isoformat(),
                                    "cycle_dates": {
                                        "week1_start": next_start.isoformat()
                                    },
                                }
                            ]
                        }
                    )
                },
                driver_lookup_serialized={},
                saved_at=datetime.now(UTC),
            )
        )
        await db.commit()

    async def _snapshot_all_db_state_fresh() -> tuple[
        list[tuple[int, str, str, str]],
        dict[str, str],
        dict[str, list[str]],
        ScheduleResult | None,
        list[dict[str, Any]],
    ]:
        fresh_engine = create_async_engine(
            str(engine.url), poolclass=NullPool, future=True
        )
        fresh_factory = async_sessionmaker(
            fresh_engine, class_=AsyncSession, expire_on_commit=False
        )
        try:
            p_assigns, p_grid, p_drv = await _read_primary_published_state(
                fresh_factory
            )
            d_res = await _read_draft_schedule_from_db(fresh_factory)
            s_blks = await _read_stacked_blocks_from_db(fresh_factory)
            return p_assigns, p_grid, p_drv, d_res, s_blks
        finally:
            await fresh_engine.dispose()

    baseline = await _snapshot_all_db_state_fresh()
    assert len(baseline[0]) == 56
    assert baseline[3] is not None
    assert len(baseline[4]) == 1

    # --- Non-solution statuses (`INFEASIBLE`, `TIMEOUT`, `MODEL_INVALID`) via real `_persist_and_sync_state_async` ---
    # Patches ONLY external OR-Tools `cp_model.CpSolver.Solve` (zero local `src/` mocks) so enabled
    # scorecard snapshot loading, FleetScheduleSolver construction, and DB transaction safety run unmocked.
    for cp_status, expected_status in (
        (cp_model.INFEASIBLE, "INFEASIBLE"),
        (cp_model.UNKNOWN, "TIMEOUT"),
        (cp_model.MODEL_INVALID, "MODEL_INVALID"),
    ):
        monkeypatch.setattr(
            cp_model.CpSolver,
            "Solve",
            lambda _self, _model, _st=cp_status: _st,
        )
        failed_out = await _persist_and_sync_state_async(
            re_solve=True,
            anchor_ref=False,
            target_fleet=fleet,
            target_drivers=drivers,
            target_sys_params=SystemConstraintParams(
                total_driver_headcount=len(drivers),
                morning_drivers_headcount=4,
                afternoon_drivers_headcount=4,
            ),
            target_cycle_dates=cd,
            target_config=cfg,
            updated_crew_sizes={"101": 1, "102": 1},
            updated_driver_qual={d.name: True for d in drivers},
            auth_context=_MGR_CTX,
            session_factory=factory,
        )
        assert failed_out is not None
        assert failed_out.status == expected_status
        assert failed_out.assignments == []

        after_fail = await _snapshot_all_db_state_fresh()
        assert after_fail[0] == baseline[0]
        assert after_fail[1] == baseline[1]
        assert after_fail[2] == baseline[2]
        assert (
            after_fail[3] is not None
            and after_fail[3].grid_lookup == baseline[3].grid_lookup
        )
        assert after_fail[4] == baseline[4]


@pytest.mark.asyncio
async def test_40b_standard_7_vehicle_18_driver_benchmark_off_and_scorecard_enabled(
    isolated_sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Benchmarks standard 7-vehicle / 18-driver / 14-day CP-SAT solve in off-mode and scorecard enabled-mode (<= 15.0s)."""
    from src.default_data import generate_synthetic_drivers, generate_synthetic_fleet
    from src.solver import solve_schedule

    _engine, factory = isolated_sqlite_env
    primary_start, _ = _recent_cycle_starts()
    fleet = generate_synthetic_fleet(7, 5)
    drivers = generate_synthetic_drivers(18, fleet)
    cd = CycleDateConfig(week1_start=primary_start, cycle_length_days=14)
    sys_params = SystemConstraintParams(
        total_driver_headcount=len(drivers),
        morning_drivers_headcount=sum(1 for d in drivers if d.shift_type == "Morning"),
        afternoon_drivers_headcount=sum(
            1 for d in drivers if d.shift_type == "Afternoon"
        ),
    )
    now_utc = datetime.now(UTC)
    valid_vids = {v.vehicle_id for v in fleet}

    async with factory() as db:
        db.add(SystemConstraintParamsORM.from_domain(sys_params, row_id=1))
        db.add(CycleDateConfigORM.from_domain(cd, row_id=1))
        db.add(
            SolverConfigORM.from_domain(
                SolverConfig(use_rank_priority_mode=True, time_limit_seconds=12.0),
                row_id=1,
            )
        )
        for idx, van in enumerate(fleet):
            db.add(VehicleSpecORM.from_domain(van, display_order=idx))
        await db.flush()
        for idx, drv in enumerate(drivers):
            db.add(
                DriverProfileORM.from_domain(
                    drv, roster_order=idx, valid_vehicle_ids=valid_vids
                )
            )
        from src.database import HistoricalCycleRecordORM, HistoricalGridCellORM

        db.add(
            HistoricalCycleRecordORM(
                record_id="hist-40b-bench-18",
                cycle_label=f"Cycle: {primary_start.isoformat()} – {(primary_start + timedelta(days=13)).isoformat()}",
                saved_at=now_utc.isoformat(),
                driver_shift_counts={d.name: 6 for d in drivers},
                driver_targets={d.name: 8 for d in drivers},
                grid_lookup_serialized={},
                notes="Seeded historical attendance for 18-driver benchmark",
                grid_cell_rows=[
                    HistoricalGridCellORM(
                        record_id="hist-40b-bench-18",
                        day_idx=d_i,
                        vehicle_id=f"B{idx + 1}",
                        shift=drv.shift_type,
                        assigned_value=drv.name,
                    )
                    for idx, drv in enumerate(drivers)
                    for d_i in range(6)
                ],
            )
        )
        db.add(
            ActiveScheduleMetadataORM(
                id=PRIMARY_ACTIVE_META_ID,
                status="OPTIMAL",
                objective_value=0.0,
                solve_time_seconds=0.05,
                grid_lookup_serialized={},
                driver_lookup_serialized={},
                saved_at=now_utc,
            )
        )
        db.add(
            RankingPolicyConfigORM(
                id=1,
                enabled=True,
                tier1_reliability_threshold=95.0,
                tier2_floor_reliability_pct=70.0,
                tardy_weight=0.5,
                lookback_days=60,
                min_scheduled_shifts_for_tier2=5,
                legacy_review_acknowledged=True,
                use_scorecard_ranking_inputs=False,
                driving_target_minutes=390,
                min_performance_shifts=3,
                morning_shift_start_time=time(6, 0),
                afternoon_shift_start_time=time(14, 30),
                shift_midpoint_cutoff_time=time(12, 0),
                short_shift_display_minutes=360,
                scorecard_drive_weight=Decimal("50.0000"),
                scorecard_on_time_weight=Decimal("30.0000"),
                scorecard_speed_weight=Decimal("20.0000"),
                scorecard_target_weight=Decimal("0.0000"),
                scorecard_incomplete_weight=Decimal("0.0000"),
                updated_by=_MGR_EMAIL,
                updated_at=now_utc,
            )
        )
        batch = SamsaraImportBatchORM(
            status="committed",
            window_start_date=primary_start,
            window_end_date=primary_start + timedelta(days=13),
            source_basenames_json=["summary.csv", "shifts.csv"],
            file_sha256_hashes_json={
                "summary.csv": "sha-40b-bench-sum",
                "shifts.csv": "sha-40b-bench-shf",
            },
            content_set_digest="digest-40b-bench-18",
            preview_digest="preview-40b-bench-18",
            inserted_shift_count=len(drivers) * 4,
            updated_shift_count=0,
            unchanged_shift_count=0,
            skipped_shift_count=0,
            actor=_MGR_EMAIL,
            created_at=now_utc,
            committed_at=now_utc,
            version=1,
        )
        db.add(batch)
        await db.flush()
        for idx, drv in enumerate(drivers):
            drv_min = 330 + (idx % 7) * 10
            spd_sec = 40 + (idx % 6) * 60
            db.add(
                SamsaraDriverMappingORM(
                    source_key=f"name:{drv.name.lower()}",
                    source_label=drv.name,
                    scheduler_driver_name=drv.name,
                    actor=_MGR_EMAIL,
                )
            )
            for s_idx in range(4):
                s_date = primary_start + timedelta(days=s_idx + 1)
                db.add(
                    SamsaraShiftRecordORM(
                        canonical_driver_key=f"scheduler:{drv.name.lower()}",
                        shift_date=s_date,
                        driving_seconds=drv_min * 60,
                        break_seconds=30 * 60,
                        speeding_seconds=spd_sec,
                        on_duty_seconds=(drv_min + 60) * 60,
                        speed_tracked_seconds=20_000,
                        duty_record_incomplete=False,
                        quality_codes_json=[],
                        samsara_shift_id=f"SH-BENCH-{idx}-{s_idx}",
                        natural_shift_key=f"nat:bench:{idx}:{s_date.isoformat()}:1",
                        source_import_batch_id=batch.id,
                        last_updated_batch_id=batch.id,
                        version=1,
                    )
                )
        await db.commit()

    bench_cfg = SolverConfig(
        use_rank_priority_mode=True,
        time_limit_seconds=12.0,
    )

    # 1. Off-mode benchmark
    pol_off, _, _, _, _, snaps_off = await load_rankings_bundle_db(
        drivers, auth_context=_MGR_CTX, seed_defaults=False, session_factory=factory
    )
    assert pol_off.use_scorecard_ranking_inputs is False
    res_off = solve_schedule(
        fleet=fleet,
        drivers=drivers,
        system_params=sys_params,
        cycle_dates=cd,
        config=bench_cfg,
        ranking_snapshots=snaps_off,
    )
    assert res_off.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert res_off.solve_time_seconds <= 15.0
    assert len(res_off.assignments) == 140
    _assert_schedule_invariants(res_off)
    _assert_consecutive_streak_cap(res_off)

    # 2. Reviewed activation -> Scorecard enabled-mode benchmark
    shadow = await compute_scorecard_mode_comparison(
        drivers, auth_context=_MGR_CTX, session_factory=factory
    )
    act = await activate_scorecard_ranking_inputs(
        drivers,
        reviewed_fingerprint=shadow.comparison_fingerprint,
        auth_context=_MGR_CTX,
        event_id="evt-40b-bench-activate",
        session_factory=factory,
    )
    assert act.policy.use_scorecard_ranking_inputs is True

    pol_on, _, _, _, _, snaps_on = await load_rankings_bundle_db(
        drivers, auth_context=_MGR_CTX, seed_defaults=False, session_factory=factory
    )
    assert pol_on.use_scorecard_ranking_inputs is True
    assert all(not snap.is_insufficient_data for snap in snaps_on.values())

    res_on = solve_schedule(
        fleet=fleet,
        drivers=drivers,
        system_params=sys_params,
        cycle_dates=cd,
        config=bench_cfg,
        ranking_snapshots=snaps_on,
    )
    assert res_on.status.startswith(("OPTIMAL", "FEASIBLE"))
    assert res_on.solve_time_seconds <= 15.0
    assert len(res_on.assignments) == 140
    _assert_schedule_invariants(res_on)
    _assert_consecutive_streak_cap(res_on)
