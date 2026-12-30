"""Tests for Manager-only Samsara CSV import & history view (`src/ui/samsara_import_view.py`, `src/ui/samsara_import_history.py`, Rows 32a–33c).

Executes against real async SQLite, real `tests/fixtures/scorecards/` CSVs, and real
`src/samsara_preview.py` / `src/samsara_import_service.py` / `src/samsara_reversal.py`
/ `src/performance_service.py` / `src/samsara_csv.py` (zero mocked local `src/`
services), mocking only the Streamlit widget boundary (plus real `AppTest` runs).
"""

from __future__ import annotations

import ast
import asyncio
import csv
import hashlib
import io
from collections.abc import AsyncGenerator, Awaitable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Self

import pandas as pd
import pytest
import pytest_asyncio
import streamlit as st
from sqlalchemy import event, func, select, text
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
    DriverCoachingRecordORM,
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    PerformanceExceptionORM,
    RankingSnapshotORM,
    SamsaraDriverMappingORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    VehicleSpecORM,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    CoachingStatus,
    CsvFileKind,
    DateWindow,
    DriverIdentityKind,
    ExceptionExclusionFlags,
    IdentityResolutionAction,
    PerformanceExceptionCategory,
    PreviewSeverity,
    SummaryValidationResult,
)
from src.performance_service import (
    create_coaching_record,
    create_performance_exception,
)
from src.samsara_csv import (
    RawCsvUpload,
    compute_batch_source_digest,
    compute_file_sha256,
    compute_natural_shift_key,
)
from src.samsara_import_service import (
    SamsaraImportAcknowledgement,
    SamsaraImportBlockedError,
    SamsaraImportStalePreviewError,
    commit_samsara_import,
)
from src.samsara_reversal import BatchReversalConflictError
from src.ui import samsara_import_view as imp_mod

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "scorecards"
PROMPT_PATH = REPO_ROOT / "docs" / "SAMSARA_AI_EXPORT_PROMPT.md"

_TODAY = date(2026, 12, 22)
_MGR = AuthContext.manager("fleet.manager@example.com", passcode_version=1)
_UNAUTH = AuthContext.unauthenticated()
_DRV_NO_PIN = AuthContext.driver(passcode_version=1)
_DRV_PIN = AuthContext.driver(
    passcode_version=1,
    driver_name="Fixture Driver 01",
    driver_pin_verified=True,
    driver_pin_version=1,
)

_WRITE_SQL_PREFIXES = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "CREATE",
    "ALTER",
    "DROP",
)


class _AttrDict(dict[str, Any]):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        object.__setattr__(self, "_locked_widget_keys", set())

    def lock_widget_key(self, key: str) -> None:
        locked: set[str] = object.__getattribute__(self, "_locked_widget_keys")
        locked.add(key)

    def clear_locked_widget_keys(self) -> None:
        locked: set[str] = object.__getattribute__(self, "_locked_widget_keys")
        locked.clear()

    def __setitem__(self, key: str, value: Any) -> None:
        locked: set[str] = object.__getattribute__(self, "_locked_widget_keys")
        if key in locked:
            raise RuntimeError(
                f"StreamlitWidgetAlreadyInstantiatedError: cannot mutate widget key {key!r} after instantiation"
            )
        super().__setitem__(key, value)

    def __delitem__(self, key: str) -> None:
        locked: set[str] = object.__getattribute__(self, "_locked_widget_keys")
        if key in locked:
            raise RuntimeError(
                f"StreamlitWidgetAlreadyInstantiatedError: cannot delete widget key {key!r} after instantiation"
            )
        super().__delitem__(key)

    def pop(self, key: str, *args: Any) -> Any:
        locked: set[str] = object.__getattribute__(self, "_locked_widget_keys")
        if key in locked:
            raise RuntimeError(
                f"StreamlitWidgetAlreadyInstantiatedError: cannot pop widget key {key!r} after instantiation"
            )
        return super().pop(key, *args)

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


class _FakeUploadedFile:
    """Minimal Streamlit UploadedFile test double."""

    def __init__(self, name: str, data: bytes) -> None:
        self.name = name
        self._data = data

    def getvalue(self) -> bytes:
        return self._data

    def read(self) -> bytes:
        return self._data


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
    db_file = tmp_path / "samsara_import_view_32a.db"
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
    monkeypatch.setattr(imp_mod, "run_async", lambda coro: asyncio.run(coro))
    return state


async def _seed_roster(sf: async_sessionmaker[AsyncSession]) -> None:
    async with sf() as db:
        db.add_all(
            [
                DriverProfileORM(
                    name=f"Fixture Driver {i:02d}",
                    status="Active",
                    shift_type="Morning" if i % 2 == 1 else "Afternoon",
                    roster_order=i,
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
        )
        await db.commit()


def _install_fake_widgets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    uploaded_files: list[_FakeUploadedFile] | None = None,
    inputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if isinstance(st.session_state, _AttrDict):
        st.session_state.clear_locked_widget_keys()
    values = inputs or {}
    recorded: dict[str, Any] = {
        "errors": [],
        "warnings": [],
        "infos": [],
        "successes": [],
        "metrics": [],
        "captions": [],
        "subheaders": [],
        "markdowns": [],
        "codes": [],
        "expanders": [],
        "dataframes": [],
        "file_uploaders": [],
        "selectboxes": {},
        "text_inputs": {},
        "buttons": [],
        "buttons_by_key": {},
        "checkboxes": {},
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

    def _fake_expander(label: str, **_kw: Any) -> _DummyCtx:
        recorded["expanders"].append(str(label))
        return _DummyCtx()

    monkeypatch.setattr(st, "expander", _fake_expander)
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
        st,
        "metric",
        lambda label, value, delta=None, **_kw: recorded["metrics"].append(
            {"label": str(label), "value": value, "delta": delta}
        ),
    )
    monkeypatch.setattr(
        st,
        "code",
        lambda body, language=None, **_kw: recorded["codes"].append(
            {"body": str(body), "language": language}
        ),
    )
    monkeypatch.setattr(
        st, "dataframe", lambda df, **_kw: recorded["dataframes"].append(df.copy())
    )

    def _record_key(key: str | None, val: Any, *, lock: bool = False) -> None:
        if key:
            st.session_state[key] = val
            recorded["session_keys_written"].append(key)
            if lock and isinstance(st.session_state, _AttrDict):
                st.session_state.lock_widget_key(key)

    def _fake_button(label: str, **kw: Any) -> bool:
        key = kw.get("key")
        disabled = bool(kw.get("disabled", False))
        clicked = False if disabled else bool(values.get(str(key or label), False))
        entry = {
            "label": str(label),
            "key": key,
            "disabled": disabled,
            "clicked": clicked,
        }
        recorded["buttons"].append(entry)
        if key:
            recorded["buttons_by_key"][str(key)] = entry
            recorded["session_keys_written"].append(str(key))
        return clicked

    monkeypatch.setattr(st, "button", _fake_button)

    def _fake_checkbox(label: str, value: bool = False, **kw: Any) -> bool:
        key = str(kw.get("key") or label)
        disabled = bool(kw.get("disabled", False))
        res = (
            bool(value)
            if disabled
            else (bool(values[key]) if key in values else bool(value))
        )
        recorded["checkboxes"][key] = {
            "label": str(label),
            "value": res,
            "disabled": disabled,
        }
        _record_key(kw.get("key"), res, lock=True)
        return res

    def _fake_date_input(label: str, value: date | None = None, **kw: Any) -> date:
        key = str(kw.get("key") or label)
        res = values.get(key, value or _TODAY)
        _record_key(kw.get("key"), res)
        return res

    def _fake_file_uploader(label: str, **kw: Any) -> list[_FakeUploadedFile]:
        key = kw.get("key")
        recorded["file_uploaders"].append(
            {
                "label": str(label),
                "key": key,
                "accept_multiple_files": kw.get("accept_multiple_files"),
                "type": kw.get("type"),
            }
        )
        files = list(uploaded_files) if uploaded_files is not None else []
        if key:
            recorded["session_keys_written"].append(str(key))
        return files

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
            res = opts[index] if opts else None
        recorded["selectboxes"][key] = {
            "label": str(label),
            "options": opts,
            "selected": res,
            "disabled": bool(kw.get("disabled", False)),
        }
        _record_key(kw.get("key"), res)
        return res

    def _fake_text_input(label: str, value: str = "", **kw: Any) -> str:
        key = str(kw.get("key") or label)
        if key in values:
            res = str(values[key])
        elif key in st.session_state:
            res = str(st.session_state[key])
        else:
            res = str(value)
        recorded["text_inputs"][key] = {
            "label": str(label),
            "value": res,
            "disabled": bool(kw.get("disabled", False)),
        }
        _record_key(kw.get("key"), res)
        return res

    monkeypatch.setattr(st, "checkbox", _fake_checkbox)
    monkeypatch.setattr(st, "date_input", _fake_date_input)
    monkeypatch.setattr(st, "file_uploader", _fake_file_uploader)
    monkeypatch.setattr(st, "selectbox", _fake_selectbox)
    monkeypatch.setattr(st, "text_input", _fake_text_input)
    return recorded


def _collect_all_rendered_text(recorded: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in (
        "errors",
        "warnings",
        "infos",
        "successes",
        "captions",
        "subheaders",
        "markdowns",
        "expanders",
    ):
        parts.extend(str(item) for item in recorded[key])
    for metric_entry in recorded["metrics"]:
        parts.append(f"{metric_entry['label']}: {metric_entry['value']}")
    for code_entry in recorded["codes"]:
        parts.append(str(code_entry["body"]))
    for df in recorded["dataframes"]:
        if isinstance(df, pd.DataFrame):
            parts.append(df.to_string())
    return "\n".join(parts)


def _load_fixture_kit_shuffled() -> list[_FakeUploadedFile]:
    """Returns the 3-file scorecard kit in shuffled order with scrambled/traversal names."""
    hub_bytes = (FIXTURE_DIR / "hub.csv").read_bytes()
    drivers_bytes = (FIXTURE_DIR / "drivers.csv").read_bytes()
    shifts_bytes = (FIXTURE_DIR / "shifts.csv").read_bytes()
    return [
        _FakeUploadedFile("../../c.csv", hub_bytes),
        _FakeUploadedFile("a.csv", drivers_bytes),
        _FakeUploadedFile(r"nested\path\b.csv", shifts_bytes),
    ]


# ---------------------------------------------------------------------------
# 1. Layer Boundaries & Session Key Hygiene
# ---------------------------------------------------------------------------


def test_samsara_import_view_has_no_raw_sqlalchemy_imports() -> None:
    source_path = REPO_ROOT / "src" / "ui" / "samsara_import_view.py"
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
    assert "src.samsara_import_store" not in imported_modules
    assert "src.performance_store" not in imported_modules


def test_samsara_session_keys_use_only_samsara_prefix_and_purge_on_logout(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    recorded = _install_fake_widgets(
        monkeypatch, uploaded_files=_load_fixture_kit_shuffled()
    )

    result = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    assert result is not None
    written_keys = recorded["session_keys_written"]
    assert written_keys
    assert all(k.startswith("samsara_") for k in written_keys)
    # Every key written into st.session_state (aside from db_read_error) is samsara_*
    non_infra_keys = [k for k in st.session_state if k != "db_read_error"]
    assert non_infra_keys
    assert all(str(k).startswith("samsara_") for k in non_infra_keys)

    # Logout must scrub EVERY samsara_* key
    if isinstance(st.session_state, _AttrDict):
        st.session_state.clear_locked_widget_keys()
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    logout_manager(session_state=st.session_state)
    assert not any(str(k).startswith("samsara_") for k in st.session_state)


# ---------------------------------------------------------------------------
# 2. Fail-Closed Manager Guard Before ANY SQL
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
def test_samsara_import_view_fails_closed_before_any_sql_for_non_managers(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    label: str,
    auth_ctx: AuthContext | None,
) -> None:
    engine, sf = sqlite_env
    # Ambient manager email in session_state must NEVER bypass explicit auth_context!
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    sample_uploads = [
        RawCsvUpload(
            filename="shifts.csv",
            content=(FIXTURE_DIR / "shifts.csv").read_bytes(),
        )
    ]
    with pytest.raises(AuthorizationError):
        imp_mod.load_samsara_import_proposal(
            sample_uploads,
            auth_context=auth_ctx,
            session_factory=sf,
        )
    assert sql_count == 0, f"Unexpected SQL executed in loader for {label}"

    recorded = _install_fake_widgets(
        monkeypatch, uploaded_files=_load_fixture_kit_shuffled()
    )
    res = imp_mod.render_samsara_import_view(
        auth_context=auth_ctx,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is None
    assert sql_count == 0, f"Unexpected SQL executed in render for {label}"
    assert len(recorded["errors"]) == 1
    assert "Manager authorization" in recorded["errors"][0]
    assert recorded["file_uploaders"] == []
    assert recorded["dataframes"] == []
    assert recorded["codes"] == []


# ---------------------------------------------------------------------------
# 3. Single Prompt Source (Verbatim From docs/SAMSARA_AI_EXPORT_PROMPT.md)
# ---------------------------------------------------------------------------


def test_single_prompt_source_matches_markdown_verbatim(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    expected_text = PROMPT_PATH.read_text(encoding="utf-8")
    loaded_text = imp_mod.load_samsara_export_prompt_text()

    assert loaded_text == expected_text
    assert hashlib.sha256(loaded_text.encode("utf-8")).hexdigest() == (
        hashlib.sha256(expected_text.encode("utf-8")).hexdigest()
    )

    # Confirm the view source does NOT hardcode a duplicate copy of the prompt body
    view_source = (REPO_ROOT / "src" / "ui" / "samsara_import_view.py").read_text(
        encoding="utf-8"
    )
    assert "For hub tag [TAG] and inclusive Pacific start dates" not in view_source

    recorded = _install_fake_widgets(monkeypatch, uploaded_files=[])
    imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    assert len(recorded["codes"]) == 1
    assert recorded["codes"][0]["body"] == expected_text
    assert any("Prompt" in label for label in recorded["expanders"])


# ---------------------------------------------------------------------------
# 4. Single 1..N Dropzone, Header-Based Detection, Zero Writes & Canary Safety
# ---------------------------------------------------------------------------


def test_shuffled_and_renamed_3_file_kit_detected_by_headers_with_zero_db_writes_and_no_canaries(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_roster(sf))

    sql_statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _record_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        sql_statements.append(statement.strip())

    kit = _load_fixture_kit_shuffled()
    recorded = _install_fake_widgets(monkeypatch, uploaded_files=kit)

    result = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    assert result is not None
    assert result.proposal is not None

    # Exactly one 1..N dropzone with accept_multiple_files=True and key="samsara_uploader"
    assert len(recorded["file_uploaders"]) == 1
    uploader = recorded["file_uploaders"][0]
    assert uploader["key"] == "samsara_uploader"
    assert uploader["accept_multiple_files"] is True

    # All 3 CsvFileKinds detected strictly by headers despite scrambled names & order
    assert set(result.file_kinds_present) == {
        CsvFileKind.DRIVER_SUMMARY,
        CsvFileKind.SHIFT_RECORDS,
        CsvFileKind.HUB_SUMMARY,
    }
    by_name = {f.filename: f for f in result.detected_files}
    assert set(by_name.keys()) == {"c.csv", "a.csv", "b.csv"}
    assert by_name["c.csv"].file_kind is CsvFileKind.HUB_SUMMARY
    assert by_name["c.csv"].file_kind_label == "CSV 3 · Hub Summary"
    assert by_name["c.csv"].sha256 == compute_file_sha256(kit[0].getvalue())
    assert by_name["a.csv"].file_kind is CsvFileKind.DRIVER_SUMMARY
    assert by_name["a.csv"].file_kind_label == "CSV 1 · Driver Summary"
    assert by_name["a.csv"].sha256 == compute_file_sha256(kit[1].getvalue())
    assert by_name["b.csv"].file_kind is CsvFileKind.SHIFT_RECORDS
    assert by_name["b.csv"].file_kind_label == "CSV 2 · Shift Detail"
    assert by_name["b.csv"].sha256 == compute_file_sha256(kit[2].getvalue())
    assert by_name["b.csv"].row_count > 0

    expected_batch_digest = compute_batch_source_digest(
        [compute_file_sha256(f.getvalue()) for f in kit]
    )
    assert result.source_digest == expected_batch_digest

    # Summary dataframe rendered with sanitized filenames, normalized types, row counts & SHA-256
    assert len(recorded["dataframes"]) >= 1
    df = recorded["dataframes"][0]
    assert set(df["File"].tolist()) == {"c.csv", "a.csv", "b.csv"}
    assert set(df["Detected Type"].tolist()) == {
        "CSV 1 · Driver Summary",
        "CSV 2 · Shift Detail",
        "CSV 3 · Hub Summary",
    }

    # Zero DB write SQL statements on upload/preview
    write_sql = [
        stmt for stmt in sql_statements if stmt.upper().startswith(_WRITE_SQL_PREFIXES)
    ]
    assert write_sql == [], f"Unexpected DB write SQL during preview: {write_sql}"

    # Zero address canaries anywhere in UI output or session_state
    all_output = _collect_all_rendered_text(recorded)
    assert "DROP_ORIGIN_CANARY" not in all_output
    assert "DROP_DESTINATION_CANARY" not in all_output
    session_repr = repr(dict(st.session_state))
    assert "DROP_ORIGIN_CANARY" not in session_repr
    assert "DROP_DESTINATION_CANARY" not in session_repr


def test_unrecognized_csv_displays_unrecognized_type_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    bad_csv = _FakeUploadedFile("weird.csv", b"ColA,ColB\n1,2\n")
    recorded = _install_fake_widgets(monkeypatch, uploaded_files=[bad_csv])

    result = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    assert result is not None
    assert len(result.detected_files) == 1
    assert result.detected_files[0].file_kind is None
    assert result.detected_files[0].file_kind_label == "Unrecognized"
    assert result.detected_files[0].sha256 == compute_file_sha256(bad_csv.getvalue())
    assert len(recorded["dataframes"]) >= 1
    assert recorded["dataframes"][0]["Detected Type"].tolist() == ["Unrecognized"]


# ---------------------------------------------------------------------------
# 5. Optional Explicit PT Reporting Window Validation
# ---------------------------------------------------------------------------


def test_explicit_pt_reporting_window_validates_bounds_and_passes_to_proposal(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    kit = _load_fixture_kit_shuffled()

    # Valid explicit window
    _install_fake_widgets(
        monkeypatch,
        uploaded_files=kit,
        inputs={
            "samsara_use_explicit_window": True,
            "samsara_window_start": date(2026, 12, 9),
            "samsara_window_end": date(2026, 12, 22),
        },
    )
    res_ok = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_ok is not None
    assert res_ok.selected_window == DateWindow(date(2026, 12, 9), date(2026, 12, 22))
    assert res_ok.proposal is not None
    assert res_ok.proposal.selected_window == DateWindow(
        date(2026, 12, 9), date(2026, 12, 22)
    )

    # Seed stale derived state, then supply invalid window (start > end)
    st.session_state["samsara_identity_decisions"] = {"name:x": "skip"}
    st.session_state["samsara_yellow_ack"] = True

    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    rec_bad = _install_fake_widgets(
        monkeypatch,
        uploaded_files=kit,
        inputs={
            "samsara_use_explicit_window": True,
            "samsara_window_start": date(2026, 12, 22),
            "samsara_window_end": date(2026, 12, 9),
        },
    )
    res_bad = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_bad is None
    assert sql_count == 0
    assert any("start date" in err.lower() for err in rec_bad["errors"])
    assert "samsara_identity_decisions" not in st.session_state
    assert "samsara_yellow_ack" not in st.session_state


# ---------------------------------------------------------------------------
# 6. Stale Derived-State Clearing on Input / Window Change
# ---------------------------------------------------------------------------


def _seed_stale_derived_state() -> None:
    st.session_state["samsara_identity_decisions"] = {
        "name:fixture driver 18": "archive"
    }
    st.session_state["samsara_shift_decisions"] = {"row:1": "update"}
    st.session_state["samsara_yellow_ack"] = True
    st.session_state["samsara_preview_fingerprint"] = "fp-stale-123"
    st.session_state["samsara_preview_result"] = {"stale": True}
    st.session_state["samsara_last_error"] = "stale transient error"
    st.session_state["samsara_id_action_d18"] = "archive"


def _assert_all_derived_state_cleared() -> None:
    for key in (
        "samsara_identity_decisions",
        "samsara_shift_decisions",
        "samsara_yellow_ack",
        "samsara_preview_fingerprint",
        "samsara_preview_result",
        "samsara_last_error",
        "samsara_id_action_d18",
    ):
        assert key not in st.session_state, f"Stale derived key was not cleared: {key}"


def test_changed_upload_bytes_clears_all_stale_derived_state(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    kit1 = _load_fixture_kit_shuffled()

    # Upload #1 establishes signature
    _install_fake_widgets(monkeypatch, uploaded_files=kit1)
    r1 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r1 is not None
    sig1 = r1.upload_signature
    assert st.session_state["samsara_upload_signature"] == sig1

    # Populate derived state and re-run with IDENTICAL input -> preserved
    _seed_stale_derived_state()
    _install_fake_widgets(monkeypatch, uploaded_files=kit1)
    r1_same = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r1_same is not None
    assert r1_same.stale_state_cleared is False
    assert st.session_state["samsara_yellow_ack"] is True
    assert st.session_state["samsara_preview_fingerprint"] == "fp-stale-123"

    # Upload #2: mutate one file's bytes (even with same filename!) -> ALL stale state purged
    kit2 = [
        kit1[0],
        kit1[1],
        _FakeUploadedFile(kit1[2].name, kit1[2].getvalue() + b"\n"),
    ]
    _install_fake_widgets(monkeypatch, uploaded_files=kit2)
    r2 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r2 is not None
    assert r2.upload_signature != sig1
    assert r2.stale_state_cleared is True
    _assert_all_derived_state_cleared()


def test_removing_file_or_changing_window_clears_all_stale_derived_state(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    kit = _load_fixture_kit_shuffled()

    # Upload #1 (3 files, auto window)
    _install_fake_widgets(monkeypatch, uploaded_files=kit)
    r1 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r1 is not None

    # Remove one file -> clears all stale derived state
    _seed_stale_derived_state()
    _install_fake_widgets(monkeypatch, uploaded_files=kit[:2])
    r2 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r2 is not None
    assert r2.stale_state_cleared is True
    _assert_all_derived_state_cleared()

    # Change reporting window -> clears all stale derived state
    _seed_stale_derived_state()
    _install_fake_widgets(
        monkeypatch,
        uploaded_files=kit[:2],
        inputs={
            "samsara_use_explicit_window": True,
            "samsara_window_start": date(2026, 12, 10),
            "samsara_window_end": date(2026, 12, 20),
        },
    )
    r3 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r3 is not None
    assert r3.stale_state_cleared is True
    _assert_all_derived_state_cleared()


# ---------------------------------------------------------------------------
# 7. Zero Raw Upload Persistence (Disk, DB, Session State)
# ---------------------------------------------------------------------------


def test_zero_raw_upload_persistence_disk_db_and_session(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    monkeypatch.chdir(tmp_path)

    before_files = set(tmp_path.rglob("*"))
    write_statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _track_writes(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.strip().upper().startswith(_WRITE_SQL_PREFIXES):
            write_statements.append(statement.strip())

    kit = _load_fixture_kit_shuffled()
    _install_fake_widgets(monkeypatch, uploaded_files=kit)
    res = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None

    # No new files written to disk
    after_files = set(tmp_path.rglob("*"))
    assert after_files == before_files

    # Zero DB write statements
    assert write_statements == []

    # No raw bytes or RawCsvUpload objects stashed in st.session_state
    for key, val in st.session_state.items():
        assert not isinstance(val, (bytes, bytearray, RawCsvUpload)), (
            f"Raw upload bytes persisted in st.session_state[{key!r}]"
        )
        assert "Fixture Driver 01,2026-12-08" not in repr(val)


# ---------------------------------------------------------------------------
# 8. Degraded DB Safety (Zero Secret/DSN Leaks)
# ---------------------------------------------------------------------------


def test_degraded_db_flag_renders_sanitized_banner_without_sql(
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

    recorded = _install_fake_widgets(
        monkeypatch, uploaded_files=_load_fixture_kit_shuffled()
    )
    res = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is None
    assert sql_count == 0
    assert len(recorded["warnings"]) == 1
    assert "degraded" in recorded["warnings"][0].lower()
    assert recorded["file_uploaders"] == []


def test_real_db_error_with_dsn_renders_sanitized_warning_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_dsn = (
        "postgresql+asyncpg://admin:SUPER_SECRET_PW_32A@ep-neon.example.com/prod"
    )

    @asynccontextmanager
    async def _broken_factory() -> AsyncGenerator[AsyncSession, None]:
        raise RuntimeError(f"Connection failed for {secret_dsn}")
        yield  # pragma: no cover

    recorded = _install_fake_widgets(
        monkeypatch, uploaded_files=_load_fixture_kit_shuffled()
    )
    res = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=_broken_factory,
        as_of_date=_TODAY,
    )
    assert res is None
    assert len(recorded["warnings"]) == 1
    all_output = _collect_all_rendered_text(recorded)
    assert "SUPER_SECRET_PW_32A" not in all_output
    assert "postgresql+asyncpg://" not in all_output
    assert "ep-neon.example.com" not in all_output
    session_repr = repr(dict(st.session_state))
    assert "SUPER_SECRET_PW_32A" not in session_repr


# ---------------------------------------------------------------------------
# 9. Row 32b — Explicit Identity Resolution (Map / Archived / Skip)
# ---------------------------------------------------------------------------


def test_shuffled_3_file_kit_d18_archive_resolution_zero_writes_and_no_forced_duty_action(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_roster(sf))

    # Add an Inactive roster driver to prove inactive drivers are NEVER offered as Map targets
    async def _add_inactive() -> None:
        async with sf() as db:
            db.add(
                DriverProfileORM(
                    name="Inactive Legacy Driver",
                    status="Inactive",
                    shift_type="Morning",
                    roster_order=99,
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                )
            )
            await db.commit()

    asyncio.run(_add_inactive())

    write_sql: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _track_writes(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.strip().upper().startswith(_WRITE_SQL_PREFIXES):
            write_sql.append(statement.strip())

    kit = _load_fixture_kit_shuffled()
    window_inputs: dict[str, Any] = {
        "samsara_use_explicit_window": True,
        "samsara_window_start": date(2026, 12, 9),
        "samsara_window_end": date(2026, 12, 22),
    }

    # Step A: Initial upload — D01..D17 auto-resolved, 20 zero-shift auto-skipped,
    # 5 blank-duty shifts require 0 forced manager action, D18 starts unresolved.
    rec_a = _install_fake_widgets(
        monkeypatch, uploaded_files=kit, inputs=dict(window_inputs)
    )
    res_a = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_a is not None
    assert res_a.proposal is not None
    assert res_a.auto_resolved_identity_count == 17
    assert res_a.auto_skipped_identity_count == 20
    assert res_a.incomplete_duty_shift_count == 5
    assert res_a.unresolved_identity_count == 1
    assert "id:D18" not in res_a.proposal.resolved_identities_by_source_key
    assert any("incomplete duty" in cap.lower() for cap in rec_a["captions"])

    # Step B: Manager explicitly chooses Archived for D18 via stable source_identity_key widget
    d18_token = imp_mod.identity_widget_key_token("id:D18")
    d18_action_key = f"samsara_identity_action_{d18_token}"
    d18_archive_target_key = f"samsara_identity_archive_target_{d18_token}"
    d18_archive_label_key = f"samsara_identity_archive_label_{d18_token}"
    assert d18_action_key in rec_a["selectboxes"]

    archive_inputs = {
        **window_inputs,
        d18_action_key: IdentityResolutionAction.ARCHIVE.value,
        d18_archive_target_key: None,
        d18_archive_label_key: "Fixture Driver 18",
    }
    rec_b = _install_fake_widgets(
        monkeypatch, uploaded_files=kit, inputs=archive_inputs
    )
    res_b = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_b is not None
    assert res_b.proposal is not None
    assert res_b.unresolved_identity_count == 0
    assert "id:D18" in res_b.identity_decisions
    assert res_b.identity_decisions["id:D18"].action is IdentityResolutionAction.ARCHIVE
    assert "id:D18" in res_b.proposal.provisional_archived_identities_by_source_key
    d18_ident = res_b.proposal.resolved_identities_by_source_key["id:D18"]
    assert d18_ident.kind is DriverIdentityKind.ARCHIVED

    # Verify zero DB writes and zero new active DriverProfileORM rows
    assert write_sql == []

    async def _count_roster() -> tuple[int, int]:
        async with sf() as db:
            rows = (await db.execute(select(DriverProfileORM))).scalars().all()
            active = sum(1 for r in rows if r.status == "Active")
            return active, len(rows)

    active_cnt, total_cnt = asyncio.run(_count_roster())
    assert active_cnt == 17
    assert total_cnt == 18

    # All widget keys remain strictly samsara_*
    assert all(k.startswith("samsara_") for k in rec_b["session_keys_written"])


def test_ambiguous_driver_reassignment_map_a_to_map_b_to_skip_clears_consent(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env

    async def _seed_ambiguous_roster() -> None:
        async with sf() as db:
            db.add_all(
                [
                    DriverProfileORM(
                        name="Jordan Alpha",
                        status="Active",
                        shift_type="Morning",
                        roster_order=1,
                        avail_days_per_wk=5,
                        min_wkly=3,
                        max_wkly=5,
                        target_2wk=8,
                        target_w1=4,
                        target_w2=4,
                        hard_min_wkly=2,
                    ),
                    DriverProfileORM(
                        name="Jordan Beta",
                        status="Active",
                        shift_type="Afternoon",
                        roster_order=2,
                        avail_days_per_wk=5,
                        min_wkly=3,
                        max_wkly=5,
                        target_2wk=8,
                        target_w1=4,
                        target_w2=4,
                        hard_min_wkly=2,
                    ),
                    DriverProfileORM(
                        name="Jordan Inactive",
                        status="Inactive",
                        shift_type="Morning",
                        roster_order=3,
                        avail_days_per_wk=5,
                        min_wkly=3,
                        max_wkly=5,
                        target_2wk=8,
                        target_w1=4,
                        target_w2=4,
                        hard_min_wkly=2,
                    ),
                    PerformanceArchivedDriverORM(
                        display_label="Jordan Archive",
                        normalized_label="jordan archive",
                        samsara_driver_id="AMBIG-1",
                        created_by="fleet.manager@example.com",
                    ),
                    SamsaraDriverMappingORM(
                        source_key="name:jordan",
                        source_label="Jordan",
                        samsara_driver_id="AMBIG-1",
                        scheduler_driver_name="Jordan Alpha",
                        actor="fleet.manager@example.com",
                    ),
                ]
            )
            await db.commit()

    asyncio.run(_seed_ambiguous_roster())

    write_sql: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _track_writes(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.strip().upper().startswith(_WRITE_SQL_PREFIXES):
            write_sql.append(statement.strip())

    ambig_csv = _FakeUploadedFile(
        "shifts_ambig.csv",
        (
            b'Driver name,"Shift date (PT, date shift began)",On-duty start time,'
            b"Garage departure time (first drive segment start),"
            b"Garage return time (last drive segment end),Off-duty time,"
            b"Total driving duration (HH:MM),Total on-duty duration (HH:MM),"
            b"Total break duration (HH:MM),Total speeding duration (HH:MM),"
            b"Speeding percentage,6h30m driving target achieved,Data notes,"
            b"Samsara driver ID\n"
            b"Jordan,2026-12-15,06:00,06:05,13:00,13:10,06:30,07:10,00:40,00:01,"
            b"0.25%,Yes,,AMBIG-1\n"
        ),
    )

    # Step A: Ambiguous driver starts blocked/unresolved
    _install_fake_widgets(monkeypatch, uploaded_files=[ambig_csv])
    res_a = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_a is not None
    assert res_a.proposal is not None
    assert res_a.unresolved_identity_count == 1
    assert any(i.code == "AMBIGUOUS_DRIVER_IDENTITY" for i in res_a.proposal.red_issues)

    token = imp_mod.identity_widget_key_token("id:AMBIG-1")
    action_key = f"samsara_identity_action_{token}"
    target_key = f"samsara_identity_target_{token}"

    # Step B: Map to Active Driver A ("Jordan Alpha") — verify Inactive driver NOT in options!
    rec_b = _install_fake_widgets(
        monkeypatch,
        uploaded_files=[ambig_csv],
        inputs={
            action_key: IdentityResolutionAction.MAP.value,
            target_key: "Jordan Alpha",
        },
    )
    res_b = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_b is not None
    assert res_b.proposal is not None
    assert res_b.unresolved_identity_count == 0
    assert (
        res_b.proposal.resolved_identities_by_source_key["id:AMBIG-1"].canonical_key
        == "scheduler:jordan alpha"
    )
    target_options = rec_b["selectboxes"][target_key]["options"]
    assert "Jordan Alpha" in target_options
    assert "Jordan Beta" in target_options
    assert "Jordan Inactive" not in target_options

    # Seed stale consent keys before switching to Driver B
    if isinstance(st.session_state, _AttrDict):
        st.session_state.clear_locked_widget_keys()
    st.session_state["samsara_yellow_ack"] = True
    st.session_state["samsara_preview_fingerprint"] = "fp-before-switch"

    # Step C: Switch to Active Driver B ("Jordan Beta") -> updates decision & clears consent
    _install_fake_widgets(
        monkeypatch,
        uploaded_files=[ambig_csv],
        inputs={
            action_key: IdentityResolutionAction.MAP.value,
            target_key: "Jordan Beta",
        },
    )
    res_c = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_c is not None
    assert res_c.proposal is not None
    assert res_c.consent_state_cleared is True
    assert not st.session_state.get("samsara_yellow_ack", False)
    assert "samsara_preview_fingerprint" not in st.session_state
    assert (
        res_c.identity_decisions["id:AMBIG-1"].target_scheduler_driver_name
        == "Jordan Beta"
    )
    assert (
        res_c.proposal.resolved_identities_by_source_key["id:AMBIG-1"].canonical_key
        == "scheduler:jordan beta"
    )

    # Seed stale consent keys again before switching to Skip
    if isinstance(st.session_state, _AttrDict):
        st.session_state.clear_locked_widget_keys()
    st.session_state["samsara_yellow_ack"] = True
    st.session_state["samsara_preview_fingerprint"] = "fp-before-skip"

    # Step D: Switch to Skip -> updates decision, skips driver, clears consent, 0 DB writes
    _install_fake_widgets(
        monkeypatch,
        uploaded_files=[ambig_csv],
        inputs={action_key: IdentityResolutionAction.SKIP.value},
    )
    res_d = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_d is not None
    assert res_d.proposal is not None
    assert res_d.consent_state_cleared is True
    assert "samsara_yellow_ack" not in st.session_state
    assert "samsara_preview_fingerprint" not in st.session_state
    assert (
        res_d.identity_decisions["id:AMBIG-1"].action is IdentityResolutionAction.SKIP
    )
    assert "id:AMBIG-1" in res_d.proposal.identity_classification.skipped_source_keys
    assert write_sql == []


def test_input_or_window_change_clears_all_samsara_identity_keys(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    kit = _load_fixture_kit_shuffled()
    d18_token = imp_mod.identity_widget_key_token("id:D18")
    d18_action_key = f"samsara_identity_action_{d18_token}"
    d18_archive_target_key = f"samsara_identity_archive_target_{d18_token}"
    d18_archive_label_key = f"samsara_identity_archive_label_{d18_token}"

    _install_fake_widgets(
        monkeypatch,
        uploaded_files=kit,
        inputs={
            d18_action_key: IdentityResolutionAction.ARCHIVE.value,
            d18_archive_target_key: None,
            d18_archive_label_key: "Fixture Driver 18",
        },
    )
    r1 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r1 is not None
    assert d18_action_key in st.session_state
    assert "samsara_identity_decisions" in st.session_state

    # Now change reporting window -> ALL samsara_identity_* keys cleared before re-rendering
    # (supply empty uploads to confirm nothing re-populates stale D18 keys)
    _install_fake_widgets(
        monkeypatch,
        uploaded_files=[],
        inputs={
            "samsara_use_explicit_window": True,
            "samsara_window_start": date(2026, 12, 10),
            "samsara_window_end": date(2026, 12, 20),
        },
    )
    r2 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r2 is not None
    assert r2.stale_state_cleared is True
    assert not any(str(k).startswith("samsara_identity_") for k in st.session_state)


# ---------------------------------------------------------------------------
# 10. Row 33a — Three-Tier Preview, Impact Display & Shift Match Controls
# ---------------------------------------------------------------------------


def _rewrite_csv_rows(
    raw_bytes: bytes,
    mutate_fn: Any,
) -> bytes:
    """Rewrites a CSV file in memory by applying `mutate_fn(headers, rows)`."""
    text = raw_bytes.decode("utf-8-sig")
    reader = csv.reader(io.StringIO(text))
    all_rows = list(reader)
    headers = list(all_rows[0])
    body = [list(r) for r in all_rows[1:]]
    mutate_fn(headers, body)
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(body)
    return out.getvalue().encode("utf-8")


def _make_csv_bytes(headers: list[str], rows: list[list[str]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


@pytest.mark.parametrize(
    ("label", "auth_ctx"),
    [
        ("none_with_ambient_mgr", None),
        ("unauthenticated", _UNAUTH),
        ("driver_no_pin", _DRV_NO_PIN),
        ("driver_with_pin", _DRV_PIN),
    ],
)
def test_load_samsara_import_preview_fails_closed_before_any_sql(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    label: str,
    auth_ctx: AuthContext | None,
) -> None:
    engine, sf = sqlite_env
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"

    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    uploads = [
        RawCsvUpload(
            filename="shifts.csv",
            content=(FIXTURE_DIR / "shifts.csv").read_bytes(),
        )
    ]
    with pytest.raises(AuthorizationError):
        imp_mod.load_samsara_import_preview(
            uploads,
            auth_context=auth_ctx,
            as_of_date=_TODAY,
            session_factory=sf,
        )
    assert sql_count == 0, f"Unexpected SQL in load_samsara_import_preview for {label}"


def test_mixed_red_yellow_green_blue_preview_renders_all_three_tiers_and_zero_writes(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_roster(sf))

    # Seed one pre-existing committed shift for Fixture Driver 01's first in-window row
    # with a 5-minute driving duration difference to trigger a real UPDATE diff!
    shifts_raw = (FIXTURE_DIR / "shifts.csv").read_bytes()
    s_reader = list(csv.DictReader(io.StringIO(shifts_raw.decode("utf-8-sig"))))
    d01_row = next(
        r
        for r in s_reader
        if r["Driver name"] == "Fixture Driver 01"
        and "2026-12-09" <= r["Shift date (PT, date shift began)"] <= "2026-12-22"
    )
    d01_shift_id = d01_row["Shift ID"]
    d01_shift_date = date.fromisoformat(d01_row["Shift date (PT, date shift began)"])

    async def _seed_historical_shift() -> None:
        d01_ident = CanonicalDriverIdentity.for_scheduler(
            "Fixture Driver 01", external_samsara_id="D01"
        )
        nat_key = compute_natural_shift_key(
            driver_identity=d01_ident,
            shift_date=d01_shift_date,
            on_duty_start_utc=datetime(
                d01_shift_date.year,
                d01_shift_date.month,
                d01_shift_date.day,
                14,
                0,
                tzinfo=UTC,
            ),
            first_drive_departure_utc=datetime(
                d01_shift_date.year,
                d01_shift_date.month,
                d01_shift_date.day,
                14,
                5,
                tzinfo=UTC,
            ),
            last_drive_return_utc=datetime(
                d01_shift_date.year,
                d01_shift_date.month,
                d01_shift_date.day,
                21,
                5,
                tzinfo=UTC,
            ),
            off_duty_utc=datetime(
                d01_shift_date.year,
                d01_shift_date.month,
                d01_shift_date.day,
                21,
                19,
                tzinfo=UTC,
            ),
            samsara_shift_id=d01_shift_id,
        )
        async with sf() as db:
            batch = SamsaraImportBatchORM(
                status="committed",
                window_start_date=d01_shift_date,
                window_end_date=d01_shift_date,
                source_basenames_json=["prior.csv"],
                file_sha256_hashes_json={"prior.csv": "a" * 64},
                content_set_digest="b" * 64,
                reconciliation_json={},
                inserted_shift_count=1,
                preview_digest="c" * 64,
                yellow_acknowledgements_json={},
                actor="fleet.manager@example.com",
                committed_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
            )
            db.add(batch)
            await db.flush()
            db.add(
                SamsaraShiftRecordORM(
                    canonical_driver_key=d01_ident.canonical_key,
                    shift_date=d01_shift_date,
                    on_duty_start_at=datetime(
                        d01_shift_date.year,
                        d01_shift_date.month,
                        d01_shift_date.day,
                        14,
                        0,
                        tzinfo=UTC,
                    ),
                    first_drive_departure_at=datetime(
                        d01_shift_date.year,
                        d01_shift_date.month,
                        d01_shift_date.day,
                        14,
                        5,
                        tzinfo=UTC,
                    ),
                    last_drive_return_at=datetime(
                        d01_shift_date.year,
                        d01_shift_date.month,
                        d01_shift_date.day,
                        21,
                        5,
                        tzinfo=UTC,
                    ),
                    off_duty_at=datetime(
                        d01_shift_date.year,
                        d01_shift_date.month,
                        d01_shift_date.day,
                        21,
                        19,
                        tzinfo=UTC,
                    ),
                    driving_seconds=22200,  # 06:10 vs CSV value (real historical edit!)
                    on_duty_seconds=26340,
                    break_seconds=3840,
                    speeding_seconds=60,
                    speed_tracked_seconds=22500,
                    duty_record_incomplete=False,
                    quality_codes_json=[],
                    samsara_shift_id=d01_shift_id,
                    natural_shift_key=nat_key,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                    version=1,
                )
            )
            await db.commit()

    asyncio.run(_seed_historical_shift())

    # Mutate drivers.csv so D02 has a material total drive time mismatch (+15 min -> Yellow)
    def _mutate_drivers(headers: list[str], body: list[list[str]]) -> None:
        name_idx = headers.index("Driver name")
        tot_idx = headers.index("Total drive time (HH:MM)")
        for row in body:
            if row[name_idx] == "Fixture Driver 02":
                hh, mm = (int(x) for x in row[tot_idx].split(":"))
                total_m = hh * 60 + mm + 15
                row[tot_idx] = f"{total_m // 60:02d}:{total_m % 60:02d}"
                break

    mutated_drivers = _rewrite_csv_rows(
        (FIXTURE_DIR / "drivers.csv").read_bytes(), _mutate_drivers
    )

    # Mutate hub.csv so Total driving duration is off by +20 min -> Yellow CSV 3 mismatch
    def _mutate_hub(headers: list[str], body: list[list[str]]) -> None:
        m_idx = headers.index("Metric")
        v_idx = headers.index("Value")
        for row in body:
            if (
                "total drive" in row[m_idx].lower()
                or "total driving" in row[m_idx].lower()
            ):
                hh, mm = (int(x) for x in row[v_idx].split(":"))
                total_m = hh * 60 + mm + 20
                row[v_idx] = f"{total_m // 60:02d}:{total_m % 60:02d}"
                break

    mutated_hub = _rewrite_csv_rows((FIXTURE_DIR / "hub.csv").read_bytes(), _mutate_hub)

    mixed_uploads = [
        _FakeUploadedFile("hub_mut.csv", mutated_hub),
        _FakeUploadedFile("drivers_mut.csv", mutated_drivers),
        _FakeUploadedFile("shifts_kit.csv", shifts_raw),
    ]

    write_sql: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _track_writes(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.strip().upper().startswith(_WRITE_SQL_PREFIXES):
            write_sql.append(statement.strip())

    window_inputs: dict[str, Any] = {
        "samsara_use_explicit_window": True,
        "samsara_window_start": date(2026, 12, 9),
        "samsara_window_end": date(2026, 12, 22),
    }

    recorded = _install_fake_widgets(
        monkeypatch, uploaded_files=mixed_uploads, inputs=dict(window_inputs)
    )
    res = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )

    assert res is not None
    assert res.preview_bundle is not None
    assert res.preview_result is not None
    assert res.preview_display is not None

    disp = res.preview_display
    prev = res.preview_result

    # Exact 3-tier counts match server ImportPreviewResult
    assert disp.red_count == prev.red_count > 0
    assert disp.yellow_count == prev.yellow_count >= 3
    assert disp.green_blue_count == prev.green_blue_count >= 25
    assert disp.highest_severity is PreviewSeverity.RED
    assert disp.is_blocked is True

    # RED blocks commit: Commit button disabled and no yellow consent checkbox rendered
    assert "samsara_yellow_ack" not in recorded["checkboxes"]
    assert res.commit_enabled is False
    commit_btn = recorded["buttons_by_key"].get("samsara_commit_btn")
    assert commit_btn is not None and commit_btn["disabled"] is True

    all_output = _collect_all_rendered_text(recorded)

    # 1. Highest-severity status header & all three tier labels (icon + text)
    assert "🔴 Red · Fix Required" in all_output
    assert "🟡 Yellow · Review & Acknowledge" in all_output
    assert "🟢 Green / Blue · Handled Automatically" in all_output
    # Red blocks progress even with mixed Yellow issues
    assert any(
        "blocked" in err.lower() or "fix required" in err.lower()
        for err in recorded["errors"]
    )

    # 2. Categorized Red issue includes filename, row, field, alias, reason & remedy
    red_rows = disp.red_issues
    assert red_rows
    d18_red = next(
        r for r in red_rows if "Fixture Driver 18" in r.driver_or_shift_alias
    )
    assert d18_red.remedy != "—"
    assert d18_red.remedy in all_output
    assert d18_red.filename in all_output

    # 3. Yellow CSV 1 & CSV 3 mismatches include expected / computed / delta / unit / source
    yellow_rows = disp.yellow_issues
    c1_mismatch = [r for r in yellow_rows if r.source_label == "CSV 1 · Driver Summary"]
    c3_mismatch = [r for r in yellow_rows if r.source_label == "CSV 3 · Hub Summary"]
    assert c1_mismatch, "Expected at least one Yellow CSV 1 mismatch issue"
    assert c3_mismatch, "Expected at least one Yellow CSV 3 mismatch issue"
    for y_row in (c1_mismatch[0], c3_mismatch[0]):
        assert y_row.expected_value != "—"
        assert y_row.computed_value != "—"
        assert y_row.delta_value != "—"
        assert y_row.unit != "—"
        assert y_row.expected_value in all_output
        assert y_row.computed_value in all_output
        assert y_row.delta_value in all_output

    # 4. Historical CSV 2 edit renders Before -> After diff
    assert len(disp.shift_before_after_rows) >= 1
    upd_row = disp.shift_before_after_rows[0]
    assert upd_row.driver_label == "Fixture Driver 01"
    assert "->" in upd_row.change_summary
    assert upd_row.before_value != upd_row.after_value
    assert "Before" in all_output and "After" in all_output

    # 5. Green/Blue automatic items (Duty log incomplete & zero-shift auto-skip) displayed
    assert any(r.code == "DUTY_LOG_INCOMPLETE" for r in disp.green_blue_issues)
    assert any("ZERO_SHIFT" in r.code for r in disp.green_blue_issues)
    assert "Duty log incomplete" in all_output

    # 6. Driver validation & hub reconciliation tables populated
    d02_val = next(
        v for v in disp.driver_validation_rows if v.driver_label == "Fixture Driver 02"
    )
    assert d02_val.validation_result is SummaryValidationResult.MISMATCHED
    assert d02_val.validation_label == "Mismatched"
    d03_val = next(
        v for v in disp.driver_validation_rows if v.driver_label == "Fixture Driver 03"
    )
    assert d03_val.validation_result is SummaryValidationResult.VALIDATED
    assert d03_val.validation_label == "Matched"
    assert any(
        h.validation_result is SummaryValidationResult.MISMATCHED
        for h in disp.hub_summary_rows
    )

    # 7. Zero DB write SQL & zero canary leakage
    assert write_sql == []
    assert "DROP_ORIGIN_CANARY" not in all_output
    assert "DROP_DESTINATION_CANARY" not in all_output
    session_repr = repr(dict(st.session_state))
    assert "DROP_ORIGIN_CANARY" not in session_repr
    assert "DROP_DESTINATION_CANARY" not in session_repr
    # Sanitized preview metadata stored under samsara_* keys only
    assert (
        st.session_state[imp_mod.SAMSARA_LAST_PREVIEW_FINGERPRINT_KEY]
        == prev.preview_fingerprint
    )
    assert isinstance(st.session_state[imp_mod.SAMSARA_LAST_PREVIEW_META_KEY], dict)


def test_resolving_red_transitions_highest_severity_to_yellow_and_green_blue_with_new_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_roster(sf))

    write_sql: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _track_writes(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.strip().upper().startswith(_WRITE_SQL_PREFIXES):
            write_sql.append(statement.strip())

    # Part A: Clean 3-file kit with explicit window starts RED (D18 unresolved),
    # then resolving D18 -> Archived transitions RED -> GREEN_BLUE with new fingerprint!
    kit = _load_fixture_kit_shuffled()
    window_inputs: dict[str, Any] = {
        "samsara_use_explicit_window": True,
        "samsara_window_start": date(2026, 12, 9),
        "samsara_window_end": date(2026, 12, 22),
    }

    _install_fake_widgets(monkeypatch, uploaded_files=kit, inputs=dict(window_inputs))
    res_red = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_red is not None and res_red.preview_display is not None
    assert res_red.preview_display.highest_severity is PreviewSeverity.RED
    assert res_red.preview_display.is_blocked is True
    fp_red = res_red.preview_display.preview_fingerprint

    # Seed stale consent state to prove transition clears it
    st.session_state["samsara_yellow_ack"] = True
    st.session_state["samsara_preview_fingerprint"] = fp_red

    d18_token = imp_mod.identity_widget_key_token("id:D18")
    d18_archive_inputs = {
        **window_inputs,
        f"samsara_identity_action_{d18_token}": IdentityResolutionAction.ARCHIVE.value,
        f"samsara_identity_archive_target_{d18_token}": None,
        f"samsara_identity_archive_label_{d18_token}": "Fixture Driver 18",
    }
    rec_clean = _install_fake_widgets(
        monkeypatch, uploaded_files=kit, inputs=d18_archive_inputs
    )
    res_green = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_green is not None and res_green.preview_display is not None
    assert res_green.preview_display.highest_severity is PreviewSeverity.GREEN_BLUE
    assert res_green.preview_display.red_count == 0
    assert res_green.preview_display.yellow_count == 0
    assert res_green.preview_display.green_blue_count > 0
    assert res_green.preview_display.is_blocked is False
    assert res_green.preview_display.preview_fingerprint != fp_red
    assert res_green.consent_state_cleared is True
    assert "samsara_yellow_ack" not in st.session_state
    assert any("Handled Automatically" in s for s in rec_clean["successes"])

    # Part B: Same 3-file kit WITHOUT explicit window -> summary-window-missing is YELLOW,
    # so resolving D18 -> Archived transitions RED -> YELLOW!
    _install_fake_widgets(monkeypatch, uploaded_files=kit)
    res_red2 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_red2 is not None and res_red2.preview_display is not None
    assert res_red2.preview_display.highest_severity is PreviewSeverity.RED
    assert res_red2.preview_display.yellow_count >= 1
    fp_red2 = res_red2.preview_display.preview_fingerprint

    rec_yellow = _install_fake_widgets(
        monkeypatch,
        uploaded_files=kit,
        inputs={
            f"samsara_identity_action_{d18_token}": IdentityResolutionAction.ARCHIVE.value,
            f"samsara_identity_archive_target_{d18_token}": None,
            f"samsara_identity_archive_label_{d18_token}": "Fixture Driver 18",
        },
    )
    res_yellow = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_yellow is not None and res_yellow.preview_display is not None
    assert res_yellow.preview_display.highest_severity is PreviewSeverity.YELLOW
    assert res_yellow.preview_display.red_count == 0
    assert res_yellow.preview_display.yellow_count >= 1
    assert res_yellow.preview_display.is_blocked is False
    assert res_yellow.preview_display.requires_yellow_ack is True
    assert res_yellow.preview_display.preview_fingerprint != fp_red2
    assert any("Review & Acknowledge" in w for w in rec_yellow["warnings"])
    assert write_sql == []


def test_speed_coverage_distinguishes_validated_csv1_bridge_vs_unavailable_denominator(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))

    # Strip Speed-tracked column from shifts.csv for Fixture Driver 01 & 02 only
    def _strip_speed_tracked(headers: list[str], body: list[list[str]]) -> None:
        name_idx = headers.index("Driver name")
        trk_idx = headers.index("Speed-tracked driving duration (HH:MM)")
        for row in body:
            if row[name_idx] in ("Fixture Driver 01", "Fixture Driver 02"):
                row[trk_idx] = ""

    shifts_missing_trk = _rewrite_csv_rows(
        (FIXTURE_DIR / "shifts.csv").read_bytes(), _strip_speed_tracked
    )

    # Mutate drivers.csv so D02 fails CSV 1 validation (bridge ineligible -> unavailable),
    # while D01 remains VALIDATED (usable CSV 1 bridge!)
    def _break_d02_summary(headers: list[str], body: list[list[str]]) -> None:
        name_idx = headers.index("Driver name")
        tot_idx = headers.index("Total drive time (HH:MM)")
        for row in body:
            if row[name_idx] == "Fixture Driver 02":
                row[tot_idx] = "99:00"
                break

    drivers_mixed = _rewrite_csv_rows(
        (FIXTURE_DIR / "drivers.csv").read_bytes(), _break_d02_summary
    )

    d18_token = imp_mod.identity_widget_key_token("id:D18")
    inputs: dict[str, Any] = {
        "samsara_use_explicit_window": True,
        "samsara_window_start": date(2026, 12, 9),
        "samsara_window_end": date(2026, 12, 22),
        f"samsara_identity_action_{d18_token}": IdentityResolutionAction.ARCHIVE.value,
        f"samsara_identity_archive_target_{d18_token}": None,
        f"samsara_identity_archive_label_{d18_token}": "Fixture Driver 18",
    }

    uploads = [
        _FakeUploadedFile("drivers.csv", drivers_mixed),
        _FakeUploadedFile("shifts.csv", shifts_missing_trk),
    ]
    recorded = _install_fake_widgets(monkeypatch, uploaded_files=uploads, inputs=inputs)
    res = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None and res.preview_display is not None
    disp = res.preview_display

    d01_row = next(
        v for v in disp.driver_validation_rows if v.driver_label == "Fixture Driver 01"
    )
    d02_row = next(
        v for v in disp.driver_validation_rows if v.driver_label == "Fixture Driver 02"
    )
    d03_row = next(
        v for v in disp.driver_validation_rows if v.driver_label == "Fixture Driver 03"
    )

    assert d01_row.speed_bridge_eligible is True
    assert "Validated Summary (CSV 1)" in d01_row.speed_coverage_label
    assert d02_row.speed_bridge_eligible is False
    assert "Unavailable" in d02_row.speed_coverage_label
    assert "Exact (Shift-Level)" in d03_row.speed_coverage_label

    all_output = _collect_all_rendered_text(recorded)
    assert "Validated Summary (CSV 1)" in all_output
    assert "Unavailable" in all_output


def test_shift_match_decision_controls_resolve_changed_anchor_and_clear_consent(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_roster(sf))

    d01_ident = CanonicalDriverIdentity.for_scheduler("Fixture Driver 01")
    existing_nat_key = compute_natural_shift_key(
        driver_identity=d01_ident,
        shift_date=date(2026, 12, 15),
        on_duty_start_utc=datetime(2026, 12, 15, 14, 0, tzinfo=UTC),  # 06:00 PT
        first_drive_departure_utc=datetime(2026, 12, 15, 14, 5, tzinfo=UTC),
        last_drive_return_utc=datetime(2026, 12, 15, 21, 5, tzinfo=UTC),
        off_duty_utc=datetime(2026, 12, 15, 21, 10, tzinfo=UTC),
    )

    async def _seed_idless_shift() -> None:
        async with sf() as db:
            batch = SamsaraImportBatchORM(
                status="committed",
                window_start_date=date(2026, 12, 15),
                window_end_date=date(2026, 12, 15),
                source_basenames_json=["prior_anchor.csv"],
                file_sha256_hashes_json={"prior_anchor.csv": "d" * 64},
                content_set_digest="e" * 64,
                reconciliation_json={},
                inserted_shift_count=1,
                preview_digest="f" * 64,
                yellow_acknowledgements_json={},
                actor="fleet.manager@example.com",
                committed_at=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
            )
            db.add(batch)
            await db.flush()
            db.add(
                SamsaraShiftRecordORM(
                    canonical_driver_key=d01_ident.canonical_key,
                    shift_date=date(2026, 12, 15),
                    on_duty_start_at=datetime(2026, 12, 15, 14, 0, tzinfo=UTC),
                    first_drive_departure_at=datetime(2026, 12, 15, 14, 5, tzinfo=UTC),
                    last_drive_return_at=datetime(2026, 12, 15, 21, 5, tzinfo=UTC),
                    off_duty_at=datetime(2026, 12, 15, 21, 10, tzinfo=UTC),
                    driving_seconds=23400,
                    on_duty_seconds=25800,
                    break_seconds=2400,
                    speeding_seconds=60,
                    speed_tracked_seconds=23400,
                    duty_record_incomplete=False,
                    quality_codes_json=[],
                    samsara_shift_id=None,
                    natural_shift_key=existing_nat_key,
                    source_import_batch_id=batch.id,
                    last_updated_batch_id=batch.id,
                    version=1,
                )
            )
            await db.commit()

    asyncio.run(_seed_idless_shift())

    write_sql: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _track_writes(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.strip().upper().startswith(_WRITE_SQL_PREFIXES):
            write_sql.append(statement.strip())

    # Upload overlapping ID-less shift with changed start anchor (06:15 PT instead of 06:00 PT)
    csv2_headers = [
        "Driver name",
        "Shift date (PT, date shift began)",
        "On-duty start time",
        "Garage departure time (first drive segment start)",
        "Garage return time (last drive segment end)",
        "Off-duty time",
        "Total driving duration (HH:MM)",
        "Total on-duty duration (HH:MM)",
        "Total break duration (HH:MM)",
        "Total speeding duration (HH:MM)",
        "Speeding percentage",
        "6h30m driving target achieved",
        "Data notes",
        "Speed-tracked driving duration (HH:MM)",
    ]
    changed_anchor_csv = _FakeUploadedFile(
        "anchor_change.csv",
        _make_csv_bytes(
            csv2_headers,
            [
                [
                    "Fixture Driver 01",
                    "2026-12-15",
                    "06:15",
                    "06:20",
                    "13:20",
                    "13:25",
                    "06:35",
                    "07:10",
                    "00:35",
                    "00:01",
                    "0.25%",
                    "Yes",
                    "",
                    "06:35",
                ]
            ],
        ),
    )

    # Step 1: Starts RED (`CHANGED_SHIFT_ANCHOR_REQUIRES_DECISION`)
    rec_1 = _install_fake_widgets(monkeypatch, uploaded_files=[changed_anchor_csv])
    res_1 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_1 is not None and res_1.preview_display is not None
    assert res_1.preview_display.highest_severity is PreviewSeverity.RED
    assert any(
        i.code == "CHANGED_SHIFT_ANCHOR_REQUIRES_DECISION"
        for i in res_1.preview_display.red_issues
    )
    fp_1 = res_1.preview_display.preview_fingerprint

    row_key = "anchor_change.csv:2"
    token = imp_mod.shift_match_widget_key_token(row_key)
    action_key = f"samsara_shift_match_action_{token}"
    target_key = f"samsara_shift_match_target_{token}"
    assert action_key in rec_1["selectboxes"]

    # Seed stale consent state
    st.session_state["samsara_yellow_ack"] = True
    st.session_state["samsara_preview_fingerprint"] = fp_1

    # Step 2: Manager chooses "match_existing" -> RED becomes YELLOW with Before -> After diff!
    _install_fake_widgets(
        monkeypatch,
        uploaded_files=[changed_anchor_csv],
        inputs={
            action_key: "match_existing",
            target_key: existing_nat_key,
        },
    )
    res_2 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_2 is not None and res_2.preview_display is not None
    assert res_2.preview_display.highest_severity is PreviewSeverity.YELLOW
    assert res_2.preview_display.red_count == 0
    assert len(res_2.preview_display.shift_before_after_rows) >= 1
    assert res_2.preview_display.preview_fingerprint != fp_1
    assert res_2.consent_state_cleared is True
    assert not st.session_state.get("samsara_yellow_ack", False)
    assert row_key in res_2.shift_match_decisions
    assert res_2.shift_match_decisions[row_key].action == "match_existing"

    # Step 3: Manager switches to "insert_new" -> resolves cleanly (no RED/YELLOW), clears consent
    if isinstance(st.session_state, _AttrDict):
        st.session_state.clear_locked_widget_keys()
    st.session_state["samsara_yellow_ack"] = True
    st.session_state["samsara_preview_fingerprint"] = (
        res_2.preview_display.preview_fingerprint
    )
    _install_fake_widgets(
        monkeypatch,
        uploaded_files=[changed_anchor_csv],
        inputs={action_key: "insert_new"},
    )
    res_3 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_3 is not None and res_3.preview_display is not None
    assert res_3.preview_display.red_count == 0
    assert res_3.preview_display.yellow_count == 0
    assert res_3.consent_state_cleared is True
    assert res_3.shift_match_decisions[row_key].action == "insert_new"
    assert write_sql == []


def test_ranking_impact_table_displays_legacy_unchanged_and_scorecard_movement(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env

    # Seed two active Morning drivers: Alpha (alphabetically #1 before import)
    # and Zulu (alphabetically #2 before import).
    # After importing 6 shifts each, Zulu drives 06:30/shift while Alpha drives 04:30/shift,
    # so in scorecard mode Zulu jumps from rank #2 -> #1 and Alpha drops #1 -> #2,
    # while legacy mode stays unchanged (before == after)!
    async def _seed_two_morning_drivers() -> None:
        async with sf() as db:
            db.add_all(
                [
                    DriverProfileORM(
                        name="Alpha Driver",
                        status="Active",
                        shift_type="Morning",
                        roster_order=1,
                        avail_days_per_wk=5,
                        min_wkly=3,
                        max_wkly=5,
                        target_2wk=8,
                        target_w1=4,
                        target_w2=4,
                        hard_min_wkly=2,
                    ),
                    DriverProfileORM(
                        name="Zulu Driver",
                        status="Active",
                        shift_type="Morning",
                        roster_order=2,
                        avail_days_per_wk=5,
                        min_wkly=3,
                        max_wkly=5,
                        target_2wk=8,
                        target_w1=4,
                        target_w2=4,
                        hard_min_wkly=2,
                    ),
                ]
            )
            await db.commit()

    asyncio.run(_seed_two_morning_drivers())

    write_sql: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _track_writes(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.strip().upper().startswith(_WRITE_SQL_PREFIXES):
            write_sql.append(statement.strip())

    csv2_headers = [
        "Driver name",
        "Shift date (PT, date shift began)",
        "On-duty start time",
        "Garage departure time (first drive segment start)",
        "Garage return time (last drive segment end)",
        "Off-duty time",
        "Total driving duration (HH:MM)",
        "Total on-duty duration (HH:MM)",
        "Total break duration (HH:MM)",
        "Total speeding duration (HH:MM)",
        "Speeding percentage",
        "6h30m driving target achieved",
        "Data notes",
        "Speed-tracked driving duration (HH:MM)",
    ]
    rows: list[list[str]] = []
    for day_offset in range(6):
        shift_d = date(2026, 12, 10 + day_offset).isoformat()
        # Alpha: 04:30 drive, higher speeding (2.0%)
        rows.append(
            [
                "Alpha Driver",
                shift_d,
                "06:00",
                "06:05",
                "11:05",
                "11:15",
                "04:30",
                "05:15",
                "00:45",
                "00:05",
                "1.85%",
                "No",
                "",
                "04:30",
            ]
        )
        # Zulu: 06:30 drive, 0% speeding
        rows.append(
            [
                "Zulu Driver",
                shift_d,
                "06:00",
                "06:05",
                "13:05",
                "13:15",
                "06:30",
                "07:15",
                "00:45",
                "00:00",
                "0.00%",
                "Yes",
                "",
                "06:30",
            ]
        )

    shift_upload = _FakeUploadedFile(
        "ranking_move.csv", _make_csv_bytes(csv2_headers, rows)
    )
    recorded = _install_fake_widgets(monkeypatch, uploaded_files=[shift_upload])
    res = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None and res.preview_display is not None
    disp = res.preview_display

    legacy_rows = [r for r in disp.ranking_impact_rows if r.mode == "legacy"]
    scorecard_rows = [r for r in disp.ranking_impact_rows if r.mode == "scorecard"]
    assert len(legacy_rows) == 2
    assert len(scorecard_rows) == 2

    # Legacy mode: before == after for every driver
    for lr in legacy_rows:
        assert lr.before_rank == lr.after_rank
        assert lr.before_score == lr.after_score
        assert lr.before_tier == lr.after_tier
        assert lr.changed is False

    # Scorecard mode: Zulu moves #2 -> #1 and Alpha moves #1 -> #2 with score movement!
    sc_by_driver = {r.driver_name: r for r in scorecard_rows}
    zulu_sc = sc_by_driver["Zulu Driver"]
    alpha_sc = sc_by_driver["Alpha Driver"]
    assert zulu_sc.before_rank == 2
    assert zulu_sc.after_rank == 1
    assert zulu_sc.rank_delta == 1
    assert zulu_sc.after_score is not None and zulu_sc.before_score is not None
    assert zulu_sc.after_score > zulu_sc.before_score
    assert alpha_sc.before_rank == 1
    assert alpha_sc.after_rank == 2
    assert alpha_sc.rank_delta == -1
    assert zulu_sc.changed is True

    # Structured ranking impact dataframe rendered with all required columns
    ranking_dfs = [
        df
        for df in recorded["dataframes"]
        if isinstance(df, pd.DataFrame)
        and "Mode" in df.columns
        and "Rank" in df.columns
    ]
    assert len(ranking_dfs) == 1
    rk_df = ranking_dfs[0]
    assert set(rk_df["Mode"].tolist()) == {"Legacy", "Scorecard"}
    assert {"Driver", "Shift", "Mode", "Rank", "Rank Delta", "Score", "Tier"}.issubset(
        set(rk_df.columns)
    )
    assert write_sql == []


def test_out_of_band_db_change_updates_preview_fingerprint_and_clears_stale_consent(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    kit = _load_fixture_kit_shuffled()
    window_inputs: dict[str, Any] = {
        "samsara_use_explicit_window": True,
        "samsara_window_start": date(2026, 12, 9),
        "samsara_window_end": date(2026, 12, 22),
    }

    _install_fake_widgets(monkeypatch, uploaded_files=kit, inputs=dict(window_inputs))
    r1 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r1 is not None and r1.preview_display is not None
    fp1 = r1.preview_display.preview_fingerprint

    # Simulate manager previously acknowledging fp1
    st.session_state["samsara_yellow_ack"] = True
    st.session_state["samsara_preview_fingerprint"] = fp1

    # Another manager adds an active driver to the roster out-of-band
    async def _add_driver_out_of_band() -> None:
        async with sf() as db:
            db.add(
                DriverProfileORM(
                    name="Out Of Band Driver",
                    status="Active",
                    shift_type="Morning",
                    roster_order=50,
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                )
            )
            await db.commit()

    asyncio.run(_add_driver_out_of_band())

    # Same upload, same decisions -> server recomputes a NEW fingerprint & clears stale consent!
    _install_fake_widgets(monkeypatch, uploaded_files=kit, inputs=dict(window_inputs))
    r2 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r2 is not None and r2.preview_display is not None
    assert r2.preview_display.preview_fingerprint != fp1
    assert r2.consent_state_cleared is True
    assert "samsara_yellow_ack" not in st.session_state
    assert "samsara_preview_fingerprint" not in st.session_state
    assert (
        st.session_state[imp_mod.SAMSARA_LAST_PREVIEW_FINGERPRINT_KEY]
        == r2.preview_display.preview_fingerprint
    )


# ---------------------------------------------------------------------------
# 11. Row 33b — Explicit Consent, Deliberate Commit, Stale & Failure Handling
# ---------------------------------------------------------------------------


async def _db_import_counts(
    sf: async_sessionmaker[AsyncSession],
) -> dict[str, int]:
    async with sf() as db:
        return {
            "batches": int(
                (
                    await db.scalar(
                        select(func.count()).select_from(SamsaraImportBatchORM)
                    )
                )
                or 0
            ),
            "shifts": int(
                (
                    await db.scalar(
                        select(func.count()).select_from(SamsaraShiftRecordORM)
                    )
                )
                or 0
            ),
            "archived": int(
                (
                    await db.scalar(
                        select(func.count()).select_from(PerformanceArchivedDriverORM)
                    )
                )
                or 0
            ),
            "mappings": int(
                (
                    await db.scalar(
                        select(func.count()).select_from(SamsaraDriverMappingORM)
                    )
                )
                or 0
            ),
            "snapshots": int(
                (await db.scalar(select(func.count()).select_from(RankingSnapshotORM)))
                or 0
            ),
            "active_drivers": int(
                (
                    await db.scalar(
                        select(func.count())
                        .select_from(DriverProfileORM)
                        .where(DriverProfileORM.status == "Active")
                    )
                )
                or 0
            ),
        }


@pytest.mark.parametrize(
    ("label", "auth_ctx"),
    [
        ("none_with_ambient_mgr", None),
        ("unauthenticated", _UNAUTH),
        ("driver_no_pin", _DRV_NO_PIN),
        ("driver_with_pin", _DRV_PIN),
    ],
)
def test_submit_samsara_import_fails_closed_before_any_sql_for_non_managers(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    label: str,
    auth_ctx: AuthContext | None,
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    uploads = [
        RawCsvUpload(
            filename="shifts.csv",
            content=(FIXTURE_DIR / "shifts.csv").read_bytes(),
        )
    ]
    preview_bundle = imp_mod.load_samsara_import_preview(
        uploads, auth_context=_MGR, as_of_date=_TODAY, session_factory=sf
    )

    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    with pytest.raises(AuthorizationError):
        imp_mod.submit_samsara_import(
            uploads,
            preview_result=preview_bundle.preview,
            explicitly_acknowledged=False,
            auth_context=auth_ctx,
            as_of_date=_TODAY,
            session_factory=sf,
        )
    assert sql_count == 0, f"Unexpected SQL in submit_samsara_import for {label}"

    # Degraded DB also refuses submission with 0 SQL
    with pytest.raises(RuntimeError, match="degraded"):
        imp_mod.submit_samsara_import(
            uploads,
            preview_result=preview_bundle.preview,
            explicitly_acknowledged=False,
            auth_context=_MGR,
            as_of_date=_TODAY,
            session_factory=sf,
            db_degraded=True,
        )
    assert sql_count == 0


def test_33b_full_transition_red_archive_yellow_stale_refresh_and_commit_once(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))

    # Mutate drivers.csv so D02 has a material CSV 1 Yellow mismatch (+15 min),
    # while D18 starts unresolved RED.
    def _mutate_d02(headers: list[str], body: list[list[str]]) -> None:
        name_idx = headers.index("Driver name")
        tot_idx = headers.index("Total drive time (HH:MM)")
        for row in body:
            if row[name_idx] == "Fixture Driver 02":
                hh, mm = (int(x) for x in row[tot_idx].split(":"))
                total_m = hh * 60 + mm + 15
                row[tot_idx] = f"{total_m // 60:02d}:{total_m % 60:02d}"
                break

    mutated_drivers = _rewrite_csv_rows(
        (FIXTURE_DIR / "drivers.csv").read_bytes(), _mutate_d02
    )
    uploads_ui = [
        _FakeUploadedFile("hub.csv", (FIXTURE_DIR / "hub.csv").read_bytes()),
        _FakeUploadedFile("drivers.csv", mutated_drivers),
        _FakeUploadedFile("shifts.csv", (FIXTURE_DIR / "shifts.csv").read_bytes()),
    ]
    raw_uploads = imp_mod.extract_raw_csv_uploads(uploads_ui)
    window_inputs: dict[str, Any] = {
        "samsara_use_explicit_window": True,
        "samsara_window_start": date(2026, 12, 9),
        "samsara_window_end": date(2026, 12, 22),
    }

    # Step 1: RED (D18 unresolved) -> Commit disabled, no yellow checkbox, forged direct submit rejected
    rec_red = _install_fake_widgets(
        monkeypatch,
        uploaded_files=uploads_ui,
        inputs={**window_inputs, "samsara_commit_btn": True},
    )
    res_red = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_red is not None and res_red.preview_result is not None
    assert res_red.preview_result.highest_severity is PreviewSeverity.RED
    assert res_red.commit_enabled is False
    assert res_red.commit_result is None
    assert rec_red["buttons_by_key"]["samsara_commit_btn"]["disabled"] is True
    assert "samsara_yellow_ack" not in rec_red["checkboxes"]

    # Forged direct submit on RED preview is rejected server-side with 0 writes
    with pytest.raises(SamsaraImportBlockedError):
        imp_mod.submit_samsara_import(
            raw_uploads,
            preview_result=res_red.preview_result,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=res_red.preview_result.yellow_issue_ids,
            auth_context=_MGR,
            selected_window=DateWindow(date(2026, 12, 9), date(2026, 12, 22)),
            as_of_date=_TODAY,
            session_factory=sf,
        )
    assert asyncio.run(_db_import_counts(sf)) == {
        "batches": 0,
        "shifts": 0,
        "archived": 0,
        "mappings": 0,
        "snapshots": 0,
        "active_drivers": 17,
    }

    # Step 2: Resolve D18 -> Archived -> transitions to YELLOW; checkbox starts False & Commit disabled
    d18_token = imp_mod.identity_widget_key_token("id:D18")
    archive_inputs: dict[str, Any] = {
        **window_inputs,
        f"samsara_identity_action_{d18_token}": IdentityResolutionAction.ARCHIVE.value,
        f"samsara_identity_archive_target_{d18_token}": None,
        f"samsara_identity_archive_label_{d18_token}": "Fixture Driver 18",
    }
    rec_yel = _install_fake_widgets(
        monkeypatch, uploaded_files=uploads_ui, inputs=dict(archive_inputs)
    )
    res_yel = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_yel is not None and res_yel.preview_result is not None
    assert res_yel.preview_result.highest_severity is PreviewSeverity.YELLOW
    assert rec_yel["checkboxes"]["samsara_yellow_ack"]["value"] is False
    assert res_yel.yellow_acknowledged is False
    assert res_yel.commit_enabled is False
    assert rec_yel["buttons_by_key"]["samsara_commit_btn"]["disabled"] is True
    fp_yel_1 = res_yel.preview_result.preview_fingerprint

    # Step 3: Deliberate submission check — checking consent WITHOUT clicking Commit writes 0 rows!
    rec_chk = _install_fake_widgets(
        monkeypatch,
        uploaded_files=uploads_ui,
        inputs={**archive_inputs, "samsara_yellow_ack": True},
    )
    res_chk = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_chk is not None and res_chk.preview_result is not None
    assert res_chk.yellow_acknowledged is True
    assert res_chk.commit_enabled is True
    assert rec_chk["buttons_by_key"]["samsara_commit_btn"]["disabled"] is False
    assert res_chk.commit_result is None
    assert asyncio.run(_db_import_counts(sf))["batches"] == 0
    assert asyncio.run(_db_import_counts(sf))["snapshots"] == 0

    # Step 4: Out-of-band DB change invalidates fp_yel_1!
    async def _add_oob_driver() -> None:
        async with sf() as db:
            db.add(
                DriverProfileORM(
                    name="Concurrent Manager Driver",
                    status="Active",
                    shift_type="Morning",
                    roster_order=77,
                    avail_days_per_wk=5,
                    min_wkly=3,
                    max_wkly=5,
                    target_2wk=8,
                    target_w1=4,
                    target_w2=4,
                    hard_min_wkly=2,
                )
            )
            await db.commit()

    asyncio.run(_add_oob_driver())

    # Direct server-side stale confirmation against fp_yel_1 raises SamsaraImportStalePreviewError (0 writes)
    with pytest.raises(SamsaraImportStalePreviewError) as stale_exc:
        imp_mod.submit_samsara_import(
            raw_uploads,
            preview_result=res_chk.preview_result,
            explicitly_acknowledged=True,
            acknowledged_yellow_issue_ids=res_chk.preview_result.yellow_issue_ids,
            auth_context=_MGR,
            selected_window=DateWindow(date(2026, 12, 9), date(2026, 12, 22)),
            identity_decisions=tuple(res_chk.identity_decisions.values()),
            as_of_date=_TODAY,
            session_factory=sf,
        )
    assert stale_exc.value.fresh_preview.preview_fingerprint != fp_yel_1
    assert asyncio.run(_db_import_counts(sf))["batches"] == 0

    # UI rerun with stale consent + Commit click rejects stale confirmation, resets consent, surfaces fresh preview
    rec_stale = _install_fake_widgets(
        monkeypatch,
        uploaded_files=uploads_ui,
        inputs={
            **archive_inputs,
            "samsara_yellow_ack": True,
            "samsara_commit_btn": True,
        },
    )
    res_stale = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_stale is not None and res_stale.preview_result is not None
    fp_yel_2 = res_stale.preview_result.preview_fingerprint
    assert fp_yel_2 != fp_yel_1
    assert res_stale.stale_preview_detected is True
    assert res_stale.commit_result is None
    assert res_stale.yellow_acknowledged is False
    assert st.session_state[imp_mod.SAMSARA_PENDING_ACK_RESET_KEY] is True
    assert any(
        "changed" in w.lower() or "stale" in w.lower() for w in rec_stale["warnings"]
    )
    assert asyncio.run(_db_import_counts(sf))["batches"] == 0
    assert asyncio.run(_db_import_counts(sf))["snapshots"] == 0

    # Fresh rerun without re-checking proves checkbox renders unchecked (False) pre-widget!
    rec_fresh_unchecked = _install_fake_widgets(
        monkeypatch, uploaded_files=uploads_ui, inputs=dict(archive_inputs)
    )
    res_fresh_unchecked = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_fresh_unchecked is not None
    assert rec_fresh_unchecked["checkboxes"]["samsara_yellow_ack"]["value"] is False
    assert st.session_state["samsara_yellow_ack"] is False
    assert res_fresh_unchecked.commit_enabled is False

    # Step 5: Re-check consent on fresh fp_yel_2 + deliberate Commit click -> succeeds ONCE!
    rec_ok = _install_fake_widgets(
        monkeypatch,
        uploaded_files=uploads_ui,
        inputs={
            **archive_inputs,
            "samsara_yellow_ack": True,
            "samsara_commit_btn": True,
        },
    )
    res_ok = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_ok is not None and res_ok.commit_result is not None
    assert res_ok.commit_result.committed is True
    assert res_ok.commit_result.batch_id is not None
    assert res_ok.commit_result.ranking_snapshot is not None
    assert res_ok.commit_result.inserted_shift_count == 104
    assert res_ok.yellow_acknowledged is False
    assert st.session_state[imp_mod.SAMSARA_PENDING_ACK_RESET_KEY] is True
    receipt = st.session_state[imp_mod.SAMSARA_LAST_COMMIT_SUMMARY_KEY]
    assert receipt["batch_id"] == res_ok.commit_result.batch_id
    assert receipt["inserted_shift_count"] == 104
    assert "DROP_ORIGIN_CANARY" not in repr(receipt)
    assert "DROP_DESTINATION_CANARY" not in repr(receipt)
    assert any(
        f"Batch #{res_ok.commit_result.batch_id}" in s for s in rec_ok["successes"]
    )

    counts = asyncio.run(_db_import_counts(sf))
    assert counts["batches"] == 1
    assert counts["shifts"] == 104
    assert counts["archived"] == 1
    assert counts["snapshots"] == 1
    assert counts["active_drivers"] == 18  # 17 seeded + 1 OOB; D18 never promoted!


def test_33b_green_only_commit_succeeds_without_yellow_checkbox(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    kit = _load_fixture_kit_shuffled()
    d18_token = imp_mod.identity_widget_key_token("id:D18")
    inputs: dict[str, Any] = {
        "samsara_use_explicit_window": True,
        "samsara_window_start": date(2026, 12, 9),
        "samsara_window_end": date(2026, 12, 22),
        f"samsara_identity_action_{d18_token}": IdentityResolutionAction.ARCHIVE.value,
        f"samsara_identity_archive_target_{d18_token}": None,
        f"samsara_identity_archive_label_{d18_token}": "Fixture Driver 18",
        "samsara_commit_btn": True,
    }

    # First render resolves D18 -> GREEN_BLUE (review before clicking Commit)
    rec_1 = _install_fake_widgets(
        monkeypatch,
        uploaded_files=kit,
        inputs={k: v for k, v in inputs.items() if k != "samsara_commit_btn"},
    )
    res_1 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_1 is not None and res_1.preview_result is not None
    assert res_1.preview_result.highest_severity is PreviewSeverity.GREEN_BLUE
    assert res_1.preview_result.yellow_count == 0
    assert "samsara_yellow_ack" not in rec_1["checkboxes"]
    assert res_1.commit_enabled is True
    assert res_1.commit_result is None

    # Deliberate Commit click WITHOUT yellow checkbox -> succeeds cleanly!
    rec_2 = _install_fake_widgets(monkeypatch, uploaded_files=kit, inputs=inputs)
    res_2 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_2 is not None and res_2.commit_result is not None
    assert res_2.commit_result.committed is True
    assert res_2.commit_result.yellow_acknowledgement_record is None
    assert "samsara_yellow_ack" not in rec_2["checkboxes"]
    counts = asyncio.run(_db_import_counts(sf))
    assert counts["batches"] == 1
    assert counts["shifts"] == 104
    assert counts["snapshots"] == 1


def test_33b_double_click_and_repeat_submit_produce_exactly_one_batch_and_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    kit = _load_fixture_kit_shuffled()
    d18_token = imp_mod.identity_widget_key_token("id:D18")
    base_inputs: dict[str, Any] = {
        "samsara_use_explicit_window": True,
        "samsara_window_start": date(2026, 12, 9),
        "samsara_window_end": date(2026, 12, 22),
        f"samsara_identity_action_{d18_token}": IdentityResolutionAction.ARCHIVE.value,
        f"samsara_identity_archive_target_{d18_token}": None,
        f"samsara_identity_archive_label_{d18_token}": "Fixture Driver 18",
    }

    # Establish GREEN_BLUE preview
    _install_fake_widgets(monkeypatch, uploaded_files=kit, inputs=base_inputs)
    r_prev = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r_prev is not None and r_prev.preview_result is not None

    # Click #1 -> commits Batch #1 + Snapshot #1
    _install_fake_widgets(
        monkeypatch,
        uploaded_files=kit,
        inputs={**base_inputs, "samsara_commit_btn": True},
    )
    r_click1 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r_click1 is not None and r_click1.commit_result is not None
    assert r_click1.commit_result.committed is True

    # Click #2 (double-click / immediate repeat submit) -> NO second batch or snapshot!
    rec_click2 = _install_fake_widgets(
        monkeypatch,
        uploaded_files=kit,
        inputs={**base_inputs, "samsara_commit_btn": True},
    )
    r_click2 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r_click2 is not None and r_click2.preview_result is not None
    assert r_click2.commit_result is None or r_click2.commit_result.committed is False
    assert rec_click2["buttons_by_key"]["samsara_commit_btn"]["disabled"] is True

    # Direct repeat submit on post-commit preview returns is_noop_duplicate=True (0 new writes!)
    raw_uploads = imp_mod.extract_raw_csv_uploads(kit)
    dup_res = imp_mod.submit_samsara_import(
        raw_uploads,
        preview_result=r_click2.preview_result,
        explicitly_acknowledged=False,
        auth_context=_MGR,
        selected_window=DateWindow(date(2026, 12, 9), date(2026, 12, 22)),
        identity_decisions=tuple(r_click2.identity_decisions.values()),
        as_of_date=_TODAY,
        session_factory=sf,
    )
    assert dup_res.committed is False
    assert dup_res.is_noop_duplicate is True
    assert dup_res.ranking_snapshot is None

    counts = asyncio.run(_db_import_counts(sf))
    assert counts["batches"] == 1
    assert counts["shifts"] == 104
    assert counts["snapshots"] == 1


def test_33b_snapshot_write_failure_rolls_back_resets_consent_and_allows_clean_retry(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    engine, sf = sqlite_env
    asyncio.run(_seed_roster(sf))

    # Create a real SQLite trigger that aborts ranking_snapshots insert with a secret DSN in message
    async def _install_abort_trigger() -> None:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TRIGGER trg_abort_ranking_snapshot_33b "
                    "BEFORE INSERT ON ranking_snapshots "
                    "BEGIN "
                    "SELECT RAISE(ABORT, "
                    "'snapshot failure postgresql+asyncpg://admin:SNAP_SECRET_33B@neon.example.com/prod'"
                    "); "
                    "END;"
                )
            )

    async def _drop_abort_trigger() -> None:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER trg_abort_ranking_snapshot_33b"))

    asyncio.run(_install_abort_trigger())

    # Yellow upload (missing speed-tracked column on a single valid shift)
    csv2_headers = [
        "Driver name",
        "Shift date (PT, date shift began)",
        "On-duty start time",
        "Garage departure time (first drive segment start)",
        "Garage return time (last drive segment end)",
        "Off-duty time",
        "Total driving duration (HH:MM)",
        "Total on-duty duration (HH:MM)",
        "Total break duration (HH:MM)",
        "Total speeding duration (HH:MM)",
        "Speeding percentage",
        "6h30m driving target achieved",
        "Data notes",
    ]
    yellow_upload = _FakeUploadedFile(
        "yellow_snap_fail.csv",
        _make_csv_bytes(
            csv2_headers,
            [
                [
                    "Fixture Driver 01",
                    "2026-12-15",
                    "06:00",
                    "06:05",
                    "13:05",
                    "13:10",
                    "06:30",
                    "07:10",
                    "00:40",
                    "00:01",
                    "0.25%",
                    "Yes",
                    "",
                ]
            ],
        ),
    )

    # Preview pass
    _install_fake_widgets(monkeypatch, uploaded_files=[yellow_upload])
    r_prev = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r_prev is not None and r_prev.preview_result is not None
    assert r_prev.preview_result.highest_severity is PreviewSeverity.YELLOW

    # Submit pass -> trigger aborts ranking_snapshots insert!
    rec_fail = _install_fake_widgets(
        monkeypatch,
        uploaded_files=[yellow_upload],
        inputs={"samsara_yellow_ack": True, "samsara_commit_btn": True},
    )
    r_fail = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r_fail is not None
    assert r_fail.commit_result is None
    assert r_fail.commit_error is not None
    assert r_fail.yellow_acknowledged is False
    assert st.session_state[imp_mod.SAMSARA_PENDING_ACK_RESET_KEY] is True

    # Next rerun without re-checking resets checkbox to False cleanly pre-widget
    rec_after_fail = _install_fake_widgets(monkeypatch, uploaded_files=[yellow_upload])
    r_after_fail = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r_after_fail is not None
    assert rec_after_fail["checkboxes"]["samsara_yellow_ack"]["value"] is False
    assert st.session_state["samsara_yellow_ack"] is False
    assert r_after_fail.commit_enabled is False

    # Sanitized error: ZERO DSN/secret leakage in UI or session_state
    all_output = _collect_all_rendered_text(rec_fail)
    assert "SNAP_SECRET_33B" not in all_output
    assert "postgresql+asyncpg://" not in all_output
    assert "SNAP_SECRET_33B" not in repr(dict(st.session_state))
    assert any(
        "no changes were saved" in e.lower() or "unable to commit" in e.lower()
        for e in rec_fail["errors"]
    )

    # Fresh DB check proves complete atomic rollback (0 batches, 0 shifts, 0 snapshots!)
    counts_after_fail = asyncio.run(_db_import_counts(sf))
    assert counts_after_fail["batches"] == 0
    assert counts_after_fail["shifts"] == 0
    assert counts_after_fail["snapshots"] == 0

    # Drop trigger -> retry commits cleanly!
    asyncio.run(_drop_abort_trigger())
    _install_fake_widgets(
        monkeypatch,
        uploaded_files=[yellow_upload],
        inputs={"samsara_yellow_ack": True, "samsara_commit_btn": True},
    )
    r_retry = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r_retry is not None and r_retry.commit_result is not None
    assert r_retry.commit_result.committed is True
    assert r_retry.commit_error is None
    counts_after_retry = asyncio.run(_db_import_counts(sf))
    assert counts_after_retry["batches"] == 1
    assert counts_after_retry["shifts"] == 1
    assert counts_after_retry["snapshots"] == 1


def test_33b_mid_submit_stale_preview_race_resets_consent_and_surfaces_fresh_preview(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))

    csv2_headers = [
        "Driver name",
        "Shift date (PT, date shift began)",
        "On-duty start time",
        "Garage departure time (first drive segment start)",
        "Garage return time (last drive segment end)",
        "Off-duty time",
        "Total driving duration (HH:MM)",
        "Total on-duty duration (HH:MM)",
        "Total break duration (HH:MM)",
        "Total speeding duration (HH:MM)",
        "Speeding percentage",
        "6h30m driving target achieved",
        "Data notes",
    ]
    yellow_upload = _FakeUploadedFile(
        "mid_race.csv",
        _make_csv_bytes(
            csv2_headers,
            [
                [
                    "Fixture Driver 01",
                    "2026-12-16",
                    "06:00",
                    "06:05",
                    "13:05",
                    "13:10",
                    "06:30",
                    "07:10",
                    "00:40",
                    "00:01",
                    "0.25%",
                    "Yes",
                    "",
                ]
            ],
        ),
    )

    # First render establishes preview fp1
    _install_fake_widgets(monkeypatch, uploaded_files=[yellow_upload])
    r1 = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r1 is not None and r1.preview_result is not None
    fp1 = r1.preview_result.preview_fingerprint

    # Second render: manager clicks Commit with ack=True; inject a REAL DB roster insert
    # RIGHT AFTER preview loads and BEFORE commit_samsara_import executes!
    call_idx = 0

    def _race_runner(coro: Awaitable[Any]) -> Any:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 2:
            # 2nd async call is commit_samsara_import — mutate DB right before it runs!
            async def _mutate_then_commit() -> Any:
                async with sf() as db:
                    db.add(
                        DriverProfileORM(
                            name="Mid Submit Race Driver",
                            status="Active",
                            shift_type="Afternoon",
                            roster_order=88,
                            avail_days_per_wk=5,
                            min_wkly=3,
                            max_wkly=5,
                            target_2wk=8,
                            target_w1=4,
                            target_w2=4,
                            hard_min_wkly=2,
                        )
                    )
                    await db.commit()
                return await coro

            return asyncio.run(_mutate_then_commit())
        return asyncio.run(coro)

    rec_race = _install_fake_widgets(
        monkeypatch,
        uploaded_files=[yellow_upload],
        inputs={"samsara_yellow_ack": True, "samsara_commit_btn": True},
    )
    r_race = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
        async_runner=_race_runner,
    )
    assert r_race is not None
    assert r_race.commit_result is None
    assert r_race.stale_preview_detected is True
    assert r_race.fresh_preview_after_stale is not None
    assert r_race.fresh_preview_after_stale.preview_fingerprint != fp1
    assert r_race.yellow_acknowledged is False
    assert st.session_state[imp_mod.SAMSARA_PENDING_ACK_RESET_KEY] is True
    assert (
        st.session_state[imp_mod.SAMSARA_LAST_PREVIEW_FINGERPRINT_KEY]
        == r_race.fresh_preview_after_stale.preview_fingerprint
    )
    assert any(
        "stale" in w.lower() or "changed" in w.lower() for w in rec_race["warnings"]
    )
    assert asyncio.run(_db_import_counts(sf))["batches"] == 0
    assert asyncio.run(_db_import_counts(sf))["snapshots"] == 0

    # Next rerun resets checkbox cleanly pre-widget with zero crash
    rec_after_race = _install_fake_widgets(monkeypatch, uploaded_files=[yellow_upload])
    r_after_race = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert r_after_race is not None
    assert rec_after_race["checkboxes"]["samsara_yellow_ack"]["value"] is False
    assert st.session_state["samsara_yellow_ack"] is False


def test_33b_real_streamlit_apptest_yellow_ack_commit_and_error_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Runs `render_samsara_import_view` inside real `streamlit.testing.v1.AppTest`
    to prove zero `StreamlitWidgetAlreadyInstantiatedError` or `KeyError` across
    Yellow checkbox -> Commit failure -> rerun reset -> Yellow checkbox -> Commit success!
    """
    from streamlit.testing.v1 import AppTest

    db_file = tmp_path / "apptest_33b.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _setup_db() -> None:
        eng = create_async_engine(db_url)
        _enable_sqlite_fks(eng)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                text(
                    "CREATE TRIGGER trg_abort_snap_apptest "
                    "BEFORE INSERT ON ranking_snapshots "
                    "BEGIN "
                    "SELECT RAISE(ABORT, 'apptest snapshot abort'); "
                    "END;"
                )
            )
        sf = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        await _seed_roster(sf)
        await eng.dispose()

    async def _drop_trigger_and_count() -> tuple[int, int]:
        eng = create_async_engine(db_url)
        async with eng.begin() as conn:
            await conn.execute(text("DROP TRIGGER IF EXISTS trg_abort_snap_apptest"))
        sf = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        counts = await _db_import_counts(sf)
        await eng.dispose()
        return counts["batches"], counts["snapshots"]

    async def _count_final() -> tuple[int, int]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        counts = await _db_import_counts(sf)
        await eng.dispose()
        return counts["batches"], counts["snapshots"]

    asyncio.run(_setup_db())

    yellow_csv_bytes = _make_csv_bytes(
        [
            "Driver name",
            "Shift date (PT, date shift began)",
            "On-duty start time",
            "Garage departure time (first drive segment start)",
            "Garage return time (last drive segment end)",
            "Off-duty time",
            "Total driving duration (HH:MM)",
            "Total on-duty duration (HH:MM)",
            "Total break duration (HH:MM)",
            "Total speeding duration (HH:MM)",
            "Speeding percentage",
            "6h30m driving target achieved",
            "Data notes",
        ],
        [
            [
                "Fixture Driver 01",
                "2026-12-17",
                "06:00",
                "06:05",
                "13:05",
                "13:10",
                "06:30",
                "07:10",
                "00:40",
                "00:01",
                "0.25%",
                "Yes",
                "",
            ]
        ],
    )

    # Restore real st.session_state for AppTest execution (autouse fixture patched it)
    monkeypatch.undo()
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    def _app_script(db_url_arg: str, csv_bytes_arg: bytes) -> None:
        import asyncio as _asyncio
        from contextlib import asynccontextmanager as _acm
        from datetime import date as _date
        from typing import Any as _Any

        import streamlit as _st
        from sqlalchemy.ext.asyncio import (
            AsyncSession as _AsyncSession,
        )
        from sqlalchemy.ext.asyncio import (
            async_sessionmaker as _async_sessionmaker,
        )
        from sqlalchemy.ext.asyncio import (
            create_async_engine as _create_async_engine,
        )

        from src.auth import AuthContext as _AuthContext
        from src.ui import samsara_import_view as _view

        class _Upload:
            def __init__(self, name: str, data: bytes) -> None:
                self.name = name
                self._data = data

            def getvalue(self) -> bytes:
                return self._data

        _orig_file_uploader = _st.file_uploader
        _st.file_uploader = lambda *_a, **_kw: [  # type: ignore[assignment]
            _Upload("yellow_app.csv", csv_bytes_arg)
        ]

        def _run_coro(coro: _Any) -> _Any:
            return _asyncio.run(coro)

        @_acm
        async def _sf() -> _Any:
            eng = _create_async_engine(db_url_arg)
            maker = _async_sessionmaker(
                bind=eng,
                class_=_AsyncSession,
                expire_on_commit=False,
                autoflush=False,
            )
            try:
                async with maker() as db:
                    yield db
            finally:
                await eng.dispose()

        try:
            _view.render_samsara_import_view(
                auth_context=_AuthContext.manager(
                    "fleet.manager@example.com", passcode_version=1
                ),
                session_factory=_sf,
                as_of_date=_date(2026, 12, 22),
                async_runner=_run_coro,
            )
        finally:
            _st.file_uploader = _orig_file_uploader

    orig_file_uploader = st.file_uploader
    at = AppTest.from_function(
        _app_script, args=(db_url, yellow_csv_bytes), default_timeout=30
    )

    # Run 1: Yellow preview renders unchecked checkbox & disabled Commit button
    at.run()
    assert not at.exception
    ack_cb = next(c for c in at.checkbox if c.key == "samsara_yellow_ack")
    assert ack_cb.value is False
    commit_btn = next(b for b in at.button if b.key == "samsara_commit_btn")
    assert commit_btn.disabled is True

    # Run 2: Check yellow ack -> Commit enables (0 writes yet)
    ack_cb.check().run()
    assert not at.exception
    commit_btn = next(b for b in at.button if b.key == "samsara_commit_btn")
    assert commit_btn.disabled is False

    # Run 3: Click Commit while trigger aborts ranking_snapshots -> ZERO Streamlit crash!
    commit_btn.click().run()
    assert not at.exception
    assert any("unable to commit" in str(e.value).lower() for e in at.error)

    # Run 4: Next rerun resets checkbox to False cleanly with ZERO KeyError / widget crash!
    batches_fail, snaps_fail = asyncio.run(_drop_trigger_and_count())
    assert (batches_fail, snaps_fail) == (0, 0)
    at.run()
    assert not at.exception
    ack_cb = next(c for c in at.checkbox if c.key == "samsara_yellow_ack")
    assert ack_cb.value is False
    commit_btn = next(b for b in at.button if b.key == "samsara_commit_btn")
    assert commit_btn.disabled is True

    # Run 5: Re-check yellow ack & click Commit -> commits cleanly with ZERO widget crash!
    ack_cb.check().run()
    assert not at.exception
    commit_btn = next(b for b in at.button if b.key == "samsara_commit_btn")
    assert commit_btn.disabled is False
    commit_btn.click().run()
    assert not at.exception
    assert any(
        "committed samsara import batch #1" in str(s.value).lower() for s in at.success
    )

    # Run 6: Post-commit rerun completes cleanly with ZERO crash and 1 batch / 1 snapshot!
    at.run()
    assert not at.exception
    assert asyncio.run(_count_final()) == (1, 1)
    assert st.file_uploader is orig_file_uploader


# ---------------------------------------------------------------------------
# 12. Row 33c — Durable Import Batch History & Safe Batch Reversal / Undo
# ---------------------------------------------------------------------------


def test_samsara_import_history_has_no_raw_sqlalchemy_or_store_imports() -> None:
    history_path = REPO_ROOT / "src" / "ui" / "samsara_import_history.py"
    assert history_path.exists(), "src/ui/samsara_import_history.py must exist"
    for target_path in (
        REPO_ROOT / "src" / "ui" / "samsara_import_view.py",
        history_path,
    ):
        tree = ast.parse(target_path.read_text(encoding="utf-8"))
        imported_modules: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.append(node.module)
        assert not any(
            mod == "sqlalchemy" or mod.startswith("sqlalchemy.")
            for mod in imported_modules
        )
        assert "src.database" not in imported_modules
        assert "src.samsara_import_store" not in imported_modules
        assert "src.performance_store" not in imported_modules


@pytest.mark.parametrize(
    ("label", "auth_ctx"),
    [
        ("none_with_ambient_mgr", None),
        ("unauthenticated", _UNAUTH),
        ("driver_no_pin", _DRV_NO_PIN),
        ("driver_with_pin", _DRV_PIN),
    ],
)
def test_33c_history_and_reversal_fail_closed_before_any_sql_for_non_managers(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    label: str,
    auth_ctx: AuthContext | None,
) -> None:
    from src.ui import samsara_import_history as hist_mod

    engine, sf = sqlite_env
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    monkeypatch.setattr(hist_mod, "run_async", lambda coro: asyncio.run(coro))

    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    with pytest.raises(AuthorizationError):
        hist_mod.load_import_batch_history(auth_context=auth_ctx, session_factory=sf)
    with pytest.raises(AuthorizationError):
        hist_mod.submit_batch_reversal(1, auth_context=auth_ctx, session_factory=sf)

    recorded = _install_fake_widgets(monkeypatch)
    res = hist_mod.render_samsara_import_history(
        auth_context=auth_ctx, session_factory=sf, as_of_date=_TODAY
    )
    assert res is None
    assert sql_count == 0, f"Unexpected SQL executed for {label}"
    assert len(recorded["errors"]) == 1
    assert "Manager authorization" in recorded["errors"][0]


def test_33c_degraded_db_refuses_history_and_undo_and_sanitizes_dsn_errors(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    from src.ui import samsara_import_history as hist_mod

    engine, sf = sqlite_env
    monkeypatch.setattr(hist_mod, "run_async", lambda coro: asyncio.run(coro))
    st.session_state["db_read_error"] = True

    sql_count = 0

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    rec_deg = _install_fake_widgets(monkeypatch)
    res_deg = hist_mod.render_samsara_import_history(
        auth_context=_MGR, session_factory=sf, as_of_date=_TODAY
    )
    assert res_deg is None
    assert sql_count == 0
    assert any("degraded" in w.lower() for w in rec_deg["warnings"])

    with pytest.raises(RuntimeError, match="degraded"):
        hist_mod.submit_batch_reversal(
            1, auth_context=_MGR, session_factory=sf, db_degraded=True
        )
    assert sql_count == 0

    # Real DB error containing DSN secret is sanitized in UI & session_state
    st.session_state["db_read_error"] = False
    secret_dsn = "postgresql+asyncpg://admin:HIST_SECRET_33C@ep-neon.example.com/prod"

    @asynccontextmanager
    async def _broken_factory() -> AsyncGenerator[AsyncSession, None]:
        raise RuntimeError(f"History DB error for {secret_dsn}")
        yield  # pragma: no cover

    rec_err = _install_fake_widgets(monkeypatch)
    res_err = hist_mod.render_samsara_import_history(
        auth_context=_MGR, session_factory=_broken_factory, as_of_date=_TODAY
    )
    assert res_err is None
    all_output = _collect_all_rendered_text(rec_err)
    assert "HIST_SECRET_33C" not in all_output
    assert "postgresql+asyncpg://" not in all_output
    assert "HIST_SECRET_33C" not in repr(dict(st.session_state))


def test_33c_durable_reload_conflicting_undo_blocked_and_safe_reversal_b_then_a_retains_manual_data(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    from src.ui import samsara_import_history as hist_mod

    _, sf = sqlite_env
    asyncio.run(_seed_roster(sf))
    monkeypatch.setattr(hist_mod, "run_async", lambda coro: asyncio.run(coro))

    csv2_headers = [
        "Driver name",
        "Shift date (PT, date shift began)",
        "On-duty start time",
        "Garage departure time (first drive segment start)",
        "Garage return time (last drive segment end)",
        "Off-duty time",
        "Total driving duration (HH:MM)",
        "Total on-duty duration (HH:MM)",
        "Total break duration (HH:MM)",
        "Total speeding duration (HH:MM)",
        "Speeding percentage",
        "6h30m driving target achieved",
        "Data notes",
        "Samsara driver ID",
        "Shift ID",
        "Speed-tracked driving duration (HH:MM)",
    ]

    batch_a_upload = RawCsvUpload(
        filename="batch_a.csv",
        content=_make_csv_bytes(
            csv2_headers,
            [
                [
                    "Fixture Driver 01",
                    "2026-12-15",
                    "06:00",
                    "06:05",
                    "12:35",
                    "12:45",
                    "06:00",
                    "06:45",
                    "00:45",
                    "00:01",
                    "0.28%",
                    "No",
                    "",
                    "D01",
                    "SH-33C-1",
                    "06:00",
                ]
            ],
        ),
    )
    batch_b_upload = RawCsvUpload(
        filename="batch_b.csv",
        content=_make_csv_bytes(
            csv2_headers,
            [
                [
                    "Fixture Driver 01",
                    "2026-12-15",
                    "06:00",
                    "06:05",
                    "13:05",
                    "13:15",
                    "06:30",
                    "07:15",
                    "00:45",
                    "00:01",
                    "0.26%",
                    "Yes",
                    "",
                    "D01",
                    "SH-33C-1",
                    "06:30",
                ]
            ],
        ),
    )

    # Commit Batch A (GREEN_BLUE insert) & Batch B (YELLOW historical edit of same shift!)
    prev_a = imp_mod.load_samsara_import_preview(
        [batch_a_upload], auth_context=_MGR, as_of_date=_TODAY, session_factory=sf
    )
    commit_a = asyncio.run(
        commit_samsara_import(
            [batch_a_upload],
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=prev_a.preview.preview_fingerprint,
                explicitly_acknowledged=False,
                acknowledged_yellow_issue_ids=(),
            ),
            auth_context=_MGR,
            as_of_date=_TODAY,
            session_factory=sf,
        )
    )
    assert commit_a.committed is True and commit_a.batch_id is not None
    batch_a_id = commit_a.batch_id

    prev_b = imp_mod.load_samsara_import_preview(
        [batch_b_upload], auth_context=_MGR, as_of_date=_TODAY, session_factory=sf
    )
    assert prev_b.preview.yellow_count >= 1
    commit_b = asyncio.run(
        commit_samsara_import(
            [batch_b_upload],
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=prev_b.preview.preview_fingerprint,
                explicitly_acknowledged=True,
                acknowledged_yellow_issue_ids=prev_b.preview.yellow_issue_ids,
            ),
            auth_context=_MGR,
            as_of_date=_TODAY,
            session_factory=sf,
        )
    )
    assert commit_b.committed is True and commit_b.batch_id is not None
    batch_b_id = commit_b.batch_id

    # Attach manual exception + coaching record + saved mapping after commits
    async def _seed_manual_data() -> tuple[int, str, int]:
        async with sf() as db:
            shift_row = (
                (await db.execute(select(SamsaraShiftRecordORM))).scalars().one()
            )
            shift_id = int(shift_row.id)
            logical_key = str(shift_row.natural_shift_key)
            db.add(
                SamsaraDriverMappingORM(
                    source_key="id:D01",
                    source_label="Fixture Driver 01",
                    samsara_driver_id="D01",
                    scheduler_driver_name="Fixture Driver 01",
                    actor="fleet.manager@example.com",
                )
            )
            await db.commit()

        d01_ident = CanonicalDriverIdentity.for_scheduler("Fixture Driver 01")
        exc_dto = await create_performance_exception(
            driver_identity=d01_ident,
            shift_date=date(2026, 12, 15),
            category=PerformanceExceptionCategory.VEHICLE_FAILURE,
            auth_context=_MGR,
            is_excused=True,
            exclusion_flags=ExceptionExclusionFlags(
                exclude_from_drive_time=True,
                exclude_from_target_rate=True,
            ),
            linked_shift_record_id=shift_id,
            linked_logical_shift_key=logical_key,
            notes="Tire blowout retained across undo",
            session_factory=sf,
        )
        coaching_dto, _ = await create_coaching_record(
            driver_identity=d01_ident,
            coaching_date=date(2026, 12, 18),
            agreed_objectives="Maintain pre-trip inspection checklist",
            manager_notes="Retained manager coaching note",
            status=CoachingStatus.IN_PROGRESS,
            auth_context=_MGR,
            session_factory=sf,
        )
        assert exc_dto.exception_id is not None
        assert coaching_dto.coaching_id is not None
        return exc_dto.exception_id, logical_key, coaching_dto.coaching_id

    exc_id, shift_logical_key, coaching_id = asyncio.run(_seed_manual_data())

    # 1. Durable reload after wiping session_state completely
    st.session_state.clear()
    st.session_state["db_read_error"] = False
    rec_1 = _install_fake_widgets(monkeypatch)
    hist_1 = hist_mod.render_samsara_import_history(
        auth_context=_MGR, session_factory=sf, as_of_date=_TODAY
    )
    assert hist_1 is not None
    by_id_1 = {r.batch_id: r for r in hist_1.rows}
    assert set(by_id_1.keys()) == {batch_a_id, batch_b_id}
    assert by_id_1[batch_a_id].status == "committed"
    assert by_id_1[batch_a_id].status_label == "Committed"
    assert by_id_1[batch_b_id].status == "committed"

    # 2. Conflicting undo of Batch A is blocked with recommended safe order (B before A)
    assert by_id_1[batch_a_id].can_reverse is False
    assert by_id_1[batch_a_id].reversal_plan is not None
    assert by_id_1[batch_a_id].reversal_plan.recommended_safe_order == (
        batch_b_id,
        batch_a_id,
    )
    assert f"Batch #{batch_b_id}" in by_id_1[batch_a_id].recommended_safe_order_label
    assert f"Batch #{batch_a_id}" in by_id_1[batch_a_id].recommended_safe_order_label
    assert rec_1["buttons_by_key"][f"samsara_undo_btn_{batch_a_id}"]["disabled"] is True
    assert by_id_1[batch_b_id].can_reverse is True
    # Batch B undo button disabled until confirmation checkbox is checked
    assert rec_1["buttons_by_key"][f"samsara_undo_btn_{batch_b_id}"]["disabled"] is True

    # Direct submit_batch_reversal(A) fails with BatchReversalConflictError and 0 DB writes!
    with pytest.raises(BatchReversalConflictError) as conflict_exc:
        hist_mod.submit_batch_reversal(
            batch_a_id, auth_context=_MGR, as_of_date=_TODAY, session_factory=sf
        )
    assert conflict_exc.value.plan.recommended_safe_order == (batch_b_id, batch_a_id)
    assert asyncio.run(_db_import_counts(sf))["snapshots"] == 2

    # 3. Deliberately Undo Batch B -> B becomes Rolled Back, shift restored to 06:00, A becomes safe!
    rec_undo_b = _install_fake_widgets(
        monkeypatch,
        inputs={
            f"samsara_undo_confirm_{batch_b_id}": True,
            f"samsara_undo_btn_{batch_b_id}": True,
        },
    )
    hist_undo_b = hist_mod.render_samsara_import_history(
        auth_context=_MGR, session_factory=sf, as_of_date=_TODAY
    )
    assert hist_undo_b is not None
    assert hist_undo_b.reversal_result is not None
    assert hist_undo_b.reversal_result.reversed is True
    assert hist_undo_b.reversal_result.batch_id == batch_b_id
    assert any(f"Batch #{batch_b_id}" in s for s in rec_undo_b["successes"])

    # Durable reload after clearing session_state shows B Rolled Back & A Safe to Undo!
    st.session_state.clear()
    st.session_state["db_read_error"] = False
    _install_fake_widgets(monkeypatch)
    hist_after_b = hist_mod.render_samsara_import_history(
        auth_context=_MGR, session_factory=sf, as_of_date=_TODAY
    )
    assert hist_after_b is not None
    by_id_after_b = {r.batch_id: r for r in hist_after_b.rows}
    assert by_id_after_b[batch_b_id].status == "rolled_back"
    assert by_id_after_b[batch_b_id].status_label == "Rolled Back"
    assert by_id_after_b[batch_b_id].rolled_back_by == "fleet.manager@example.com"
    assert by_id_after_b[batch_a_id].status == "committed"
    assert by_id_after_b[batch_a_id].can_reverse is True

    async def _check_shift_after_b() -> int:
        async with sf() as db:
            sh = (await db.execute(select(SamsaraShiftRecordORM))).scalars().one()
            return int(sh.driving_seconds)

    assert asyncio.run(_check_shift_after_b()) == 21600  # Restored to 06:00!

    # 4. Deliberately Undo Batch A -> both Rolled Back, shift removed, manual data 100% retained!
    _install_fake_widgets(
        monkeypatch,
        inputs={
            f"samsara_undo_confirm_{batch_a_id}": True,
            f"samsara_undo_btn_{batch_a_id}": True,
        },
    )
    hist_undo_a = hist_mod.render_samsara_import_history(
        auth_context=_MGR, session_factory=sf, as_of_date=_TODAY
    )
    assert hist_undo_a is not None
    assert hist_undo_a.reversal_result is not None
    assert hist_undo_a.reversal_result.reversed is True
    assert hist_undo_a.reversal_result.batch_id == batch_a_id

    # Verify all session keys written use strictly samsara_* and purge cleanly on logout
    non_infra = [k for k in st.session_state if k != "db_read_error"]
    assert all(str(k).startswith("samsara_") for k in non_infra)
    if isinstance(st.session_state, _AttrDict):
        st.session_state.clear_locked_widget_keys()
    st.session_state[SESSION_MANAGER_EMAIL_KEY] = "fleet.manager@example.com"
    logout_manager(session_state=st.session_state)
    assert not any(str(k).startswith("samsara_") for k in st.session_state)

    # Verify durable SQLite state: 0 shifts, manual exception + coaching + mapping + 4 snapshots retained!
    async def _verify_manual_data_retained() -> None:
        async with sf() as db:
            shifts = (await db.execute(select(SamsaraShiftRecordORM))).scalars().all()
            assert shifts == []

            exc = (
                await db.execute(
                    select(PerformanceExceptionORM).where(
                        PerformanceExceptionORM.id == exc_id
                    )
                )
            ).scalar_one()
            assert exc.logical_shift_key == shift_logical_key
            assert exc.samsara_shift_record_id is None
            assert exc.notes == "Tire blowout retained across undo"
            assert exc.exclude_from_drive_time is True
            assert exc.exclude_from_target_rate is True

            coach = (
                await db.execute(
                    select(DriverCoachingRecordORM).where(
                        DriverCoachingRecordORM.id == coaching_id
                    )
                )
            ).scalar_one()
            assert coach.agreed_objectives == "Maintain pre-trip inspection checklist"
            assert coach.manager_notes == "Retained manager coaching note"

            mappings = (
                (await db.execute(select(SamsaraDriverMappingORM))).scalars().all()
            )
            assert len(mappings) == 1
            assert mappings[0].source_key == "id:D01"

            snapshots = (await db.execute(select(RankingSnapshotORM))).scalars().all()
            assert len(snapshots) == 4  # 2 commits + 2 reversals

    asyncio.run(_verify_manual_data_retained())


def test_33c_real_streamlit_apptest_undo_confirmation_and_post_undo_rerun(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Runs integrated `render_samsara_import_view` + `render_samsara_import_history`
    inside real `streamlit.testing.v1.AppTest` (Streamlit 1.68.0) verifying zero
    widget crashes across confirm checkbox -> click Undo -> post-undo rerun!
    """
    from streamlit.testing.v1 import AppTest

    db_file = tmp_path / "apptest_33c.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    csv2_bytes = _make_csv_bytes(
        [
            "Driver name",
            "Shift date (PT, date shift began)",
            "On-duty start time",
            "Garage departure time (first drive segment start)",
            "Garage return time (last drive segment end)",
            "Off-duty time",
            "Total driving duration (HH:MM)",
            "Total on-duty duration (HH:MM)",
            "Total break duration (HH:MM)",
            "Total speeding duration (HH:MM)",
            "Speeding percentage",
            "6h30m driving target achieved",
            "Data notes",
            "Speed-tracked driving duration (HH:MM)",
        ],
        [
            [
                "Fixture Driver 01",
                "2026-12-18",
                "06:00",
                "06:05",
                "13:05",
                "13:10",
                "06:30",
                "07:10",
                "00:40",
                "00:01",
                "0.25%",
                "Yes",
                "",
                "06:30",
            ]
        ],
    )

    async def _seed_one_committed_batch() -> int:
        eng = create_async_engine(db_url)
        _enable_sqlite_fks(eng)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sf = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        await _seed_roster(sf)
        upload = RawCsvUpload(filename="undo_app.csv", content=csv2_bytes)
        prev = await imp_mod.build_samsara_import_preview(
            [upload], auth_context=_MGR, as_of_date=_TODAY, session_factory=sf
        )
        committed = await commit_samsara_import(
            [upload],
            acknowledgement=SamsaraImportAcknowledgement(
                reviewed_preview_fingerprint=prev.preview.preview_fingerprint,
                explicitly_acknowledged=False,
                acknowledged_yellow_issue_ids=(),
            ),
            auth_context=_MGR,
            as_of_date=_TODAY,
            session_factory=sf,
        )
        await eng.dispose()
        assert committed.batch_id is not None
        return committed.batch_id

    async def _final_counts() -> tuple[int, int, str]:
        eng = create_async_engine(db_url)
        sf = async_sessionmaker(
            bind=eng, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
        async with sf() as db:
            shifts = int(
                (
                    await db.scalar(
                        select(func.count()).select_from(SamsaraShiftRecordORM)
                    )
                )
                or 0
            )
            snaps = int(
                (await db.scalar(select(func.count()).select_from(RankingSnapshotORM)))
                or 0
            )
            batch = (await db.execute(select(SamsaraImportBatchORM))).scalar_one()
            status = str(batch.status)
        await eng.dispose()
        return shifts, snaps, status

    batch_id = asyncio.run(_seed_one_committed_batch())

    monkeypatch.undo()
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", "fleet.manager@example.com")
    monkeypatch.setenv("MANAGER_PIN", "987654")
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    def _app_script(db_url_arg: str) -> None:
        import asyncio as _asyncio
        from contextlib import asynccontextmanager as _acm
        from datetime import date as _date
        from typing import Any as _Any

        import streamlit as _st
        from sqlalchemy.ext.asyncio import (
            AsyncSession as _AsyncSession,
        )
        from sqlalchemy.ext.asyncio import (
            async_sessionmaker as _async_sessionmaker,
        )
        from sqlalchemy.ext.asyncio import (
            create_async_engine as _create_async_engine,
        )

        from src.auth import AuthContext as _AuthContext
        from src.ui import samsara_import_view as _view

        _orig_file_uploader = _st.file_uploader
        _st.file_uploader = lambda *_a, **_kw: []  # type: ignore[assignment]

        def _run_coro(coro: _Any) -> _Any:
            return _asyncio.run(coro)

        @_acm
        async def _sf() -> _Any:
            eng = _create_async_engine(db_url_arg)
            maker = _async_sessionmaker(
                bind=eng,
                class_=_AsyncSession,
                expire_on_commit=False,
                autoflush=False,
            )
            try:
                async with maker() as db:
                    yield db
            finally:
                await eng.dispose()

        try:
            _view.render_samsara_import_view(
                auth_context=_AuthContext.manager(
                    "fleet.manager@example.com", passcode_version=1
                ),
                session_factory=_sf,
                as_of_date=_date(2026, 12, 22),
                async_runner=_run_coro,
            )
        finally:
            _st.file_uploader = _orig_file_uploader

    orig_file_uploader = st.file_uploader
    at = AppTest.from_function(_app_script, args=(db_url,), default_timeout=30)

    # Run 1: History renders durable Committed batch; confirm checkbox False, Undo disabled
    at.run()
    assert not at.exception
    confirm_cb = next(
        c for c in at.checkbox if c.key == f"samsara_undo_confirm_{batch_id}"
    )
    assert confirm_cb.value is False
    undo_btn = next(b for b in at.button if b.key == f"samsara_undo_btn_{batch_id}")
    assert undo_btn.disabled is True

    # Run 2: Check confirmation -> Undo button enables
    confirm_cb.check().run()
    assert not at.exception
    undo_btn = next(b for b in at.button if b.key == f"samsara_undo_btn_{batch_id}")
    assert undo_btn.disabled is False

    # Run 3: Click Undo -> reverses cleanly with ZERO Streamlit widget crash!
    undo_btn.click().run()
    assert not at.exception
    assert any(f"batch #{batch_id}" in str(s.value).lower() for s in at.success)

    # Run 4: Post-undo rerun completes cleanly with ZERO crash and Rolled Back status!
    at.run()
    assert not at.exception
    assert not any(b.key == f"samsara_undo_btn_{batch_id}" for b in at.button)
    assert asyncio.run(_final_counts()) == (0, 2, "rolled_back")
    assert st.file_uploader is orig_file_uploader


# ==============================================================================
# D-015 — CROSS-CHECK PREVIEW UI & QUICK FOLLOW-UP SHORTCUTS (WAVE 1 / TASK 3)
# ==============================================================================


def _make_d015_ui_csv2() -> bytes:
    headers = [
        "Driver name",
        "Shift date (PT, date shift began)",
        "On-duty start time",
        "Garage departure time (first drive segment start)",
        "Garage return time (last drive segment end)",
        "Off-duty time",
        "Total driving duration (HH:MM)",
        "Total on-duty duration (HH:MM)",
        "Total break duration (HH:MM)",
        "Total speeding duration (HH:MM)",
        "Speeding percentage",
        "6h30m driving target achieved",
        "First trip departed from (address)",
        "Last trip arrived at (address)",
        "Data notes",
        "Samsara driver ID",
        "Shift ID",
        "Speed-tracked driving duration (HH:MM)",
    ]
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    # D01 shift on 2026-12-10 with missing speed-tracked duration ->
    # 1 generic Yellow (MISSING_SPEED_TRACKED_DENOMINATOR_UNAVAILABLE) +
    # 1 Check 1 Yellow (SAMSARA_SHIFT_ON_CALLED_OUT_OR_PTO_DAY).
    writer.writerow(
        [
            "Fixture Driver 01",
            "2026-12-10",
            "06:00",
            "06:10",
            "12:40",
            "13:34",
            "06:30",
            "07:34",
            "01:04",
            "00:02",
            "0.51%",
            "Yes",
            "123 DROP_ORIGIN_CANARY Rd",
            "456 DROP_DESTINATION_CANARY Ave",
            "",
            "D01",
            "SH-UI-CC-1",
            "",
        ]
    )
    return buf.getvalue().encode("utf-8")


async def _seed_d015_ui_scenario(
    sf: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_roster(sf)
    async with sf() as db:
        db.add(
            VehicleSpecORM(
                vehicle_id="VAN-1",
                status="Active",
                shifts_per_day=2,
                display_order=0,
            )
        )
        await db.flush()
        # D01 called out Morning on 2026-12-10 with sensitive note
        db.add(
            CallOutRecordORM(
                week_of="2026-12-07",
                day_idx=3,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="VAN-1",
                shift="Morning",
                driver="Fixture Driver 01",
                vacated_to_open=False,
                is_excused=False,
                incident_category="unexcused_callout",
                notes="SECRET_UI_CALLOUT_NOTE_CANARY",
            )
        )
        # D02 scheduled on 2026-12-10 with no Samsara / Call-Out / PTO -> Check 2
        db.add(
            AssignmentRecordORM(
                day_idx=3,
                week_num=1,
                day_label="Thu 10th",
                calendar_date="2026-12-10",
                vehicle="VAN-1",
                shift="Afternoon",
                driver="Fixture Driver 02",
            )
        )
        await db.commit()


def test_crosscheck_preview_deduplicates_generic_yellow_and_groups_sections(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cross-check warnings count in yellow_count & consent, never duplicate in generic Yellow table, and render grouped."""
    _engine, sf = sqlite_env
    asyncio.run(_seed_d015_ui_scenario(sf))

    csv2_file = _FakeUploadedFile("shifts_cc_ui.csv", _make_d015_ui_csv2())
    recorded = _install_fake_widgets(
        monkeypatch,
        uploaded_files=[csv2_file],
        inputs={
            "samsara_use_explicit_window": True,
            "samsara_window_start": date(2026, 12, 10),
            "samsara_window_end": date(2026, 12, 11),
        },
    )

    res = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res is not None
    assert res.preview_result is not None
    assert res.preview_display is not None

    disp = res.preview_display
    assert res.preview_result.yellow_count == 3
    assert disp.yellow_count == 3
    assert disp.requires_yellow_ack is True

    # Consent checkbox must reflect all 3 Yellow warnings
    ack_cb = recorded["checkboxes"].get(imp_mod.SAMSARA_YELLOW_ACK_KEY)
    assert ack_cb is not None
    assert "3 Yellow" in ack_cb["label"]

    # Display model separates generic Yellow (1) from Cross-Check Check 1 (1) & Check 2 (1)
    assert hasattr(disp, "generic_yellow_issues")
    assert hasattr(disp, "cross_check_driving_on_absence_issues")
    assert hasattr(disp, "cross_check_missing_samsara_issues")
    assert len(disp.generic_yellow_issues) == 1
    assert len(disp.cross_check_driving_on_absence_issues) == 1
    assert len(disp.cross_check_missing_samsara_issues) == 1

    # Generic Yellow DataFrame must have ONLY the 1 non-cross-check row (0 duplication)
    generic_issue_dfs = [
        df
        for df in recorded["dataframes"]
        if list(df.columns)
        == [
            "Severity",
            "File",
            "Row",
            "Field",
            "Driver / Shift",
            "Source",
            "Reason",
            "Expected",
            "Computed",
            "Delta",
            "Unit",
            "Remedy",
        ]
        and not df.empty
        and all("Yellow" in str(v) for v in df["Severity"])
    ]
    assert len(generic_issue_dfs) == 1
    assert len(generic_issue_dfs[0]) == 1
    generic_text = generic_issue_dfs[0].to_string()
    assert "speed-tracked" in generic_text.lower()
    assert "despite" not in generic_text.lower()
    assert "was scheduled" not in generic_text.lower()

    # Caption references the 2 cross-check warnings below, and dedicated grouped section renders
    rendered_text = _collect_all_rendered_text(recorded)
    assert "Schedule & Call-Out Cross-Check" in rendered_text
    assert "Samsara Shift on Called-Out / PTO Day" in rendered_text
    assert "Scheduled Shift Missing Samsara Data" in rendered_text
    assert any(
        "2" in cap and "cross-check" in cap.lower() for cap in recorded["captions"]
    )

    # Privacy: private call-out note and street address canaries must NEVER render
    for forbidden in (
        "SECRET_UI_CALLOUT_NOTE_CANARY",
        "DROP_ORIGIN_CANARY",
        "DROP_DESTINATION_CANARY",
    ):
        assert forbidden not in rendered_text


def test_crosscheck_quick_followup_bar_per_driver_toggle_and_logout_purge(
    sqlite_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default compact Quick Follow-Up bar and toggled per-driver shortcuts queue Manager navigation under `samsara_*` keys."""
    _engine, sf = sqlite_env
    asyncio.run(_seed_d015_ui_scenario(sf))
    csv2_file = _FakeUploadedFile("shifts_cc_nav.csv", _make_d015_ui_csv2())

    # 1. Compact Quick Follow-Up bar (default) -> click Driver Scorecard for Driver 02
    reruns = {"count": 0}
    monkeypatch.setattr(
        st, "rerun", lambda: reruns.__setitem__("count", reruns["count"] + 1)
    )
    recorded_bar_sc = _install_fake_widgets(
        monkeypatch,
        uploaded_files=[csv2_file],
        inputs={
            "samsara_use_explicit_window": True,
            "samsara_window_start": date(2026, 12, 10),
            "samsara_window_end": date(2026, 12, 11),
            "samsara_crosscheck_per_driver_shortcuts": False,
            "samsara_crosscheck_followup_driver": "Fixture Driver 02",
            "samsara_crosscheck_open_scorecard_btn": True,
        },
    )
    res_bar = imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert res_bar is not None
    assert "samsara_crosscheck_followup_driver" in recorded_bar_sc["selectboxes"]
    assert recorded_bar_sc["selectboxes"]["samsara_crosscheck_followup_driver"][
        "options"
    ] == ["Fixture Driver 01", "Fixture Driver 02"]
    nav_target = st.session_state.get("perf_pending_nav_target")
    assert nav_target == {
        "subview": "Driver Scorecards",
        "driver_key": "scheduler:fixture driver 02",
        "window_start": "2026-12-10",
        "window_end": "2026-12-11",
        "source": "Samsara Imports & History",
    }
    assert reruns["count"] == 1

    # 2. Compact Quick Follow-Up bar -> click Performance Exceptions for Driver 01
    st.session_state.clear()
    st.session_state["db_read_error"] = False
    _install_fake_widgets(
        monkeypatch,
        uploaded_files=[csv2_file],
        inputs={
            "samsara_use_explicit_window": True,
            "samsara_window_start": date(2026, 12, 10),
            "samsara_window_end": date(2026, 12, 11),
            "samsara_crosscheck_per_driver_shortcuts": False,
            "samsara_crosscheck_followup_driver": "Fixture Driver 01",
            "samsara_crosscheck_open_exceptions_btn": True,
        },
    )
    imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert st.session_state.get("perf_pending_nav_target") == {
        "subview": "Performance Exceptions",
        "driver_key": "scheduler:fixture driver 01",
        "window_start": "2026-12-10",
        "window_end": "2026-12-11",
        "source": "Samsara Imports & History",
    }

    # 3. Toggled per-driver 1-click shortcut view
    st.session_state.clear()
    st.session_state["db_read_error"] = False
    d01_tok = imp_mod.identity_widget_key_token("Fixture Driver 01")
    d02_tok = imp_mod.identity_widget_key_token("Fixture Driver 02")
    recorded_per_drv = _install_fake_widgets(
        monkeypatch,
        uploaded_files=[csv2_file],
        inputs={
            "samsara_use_explicit_window": True,
            "samsara_window_start": date(2026, 12, 10),
            "samsara_window_end": date(2026, 12, 11),
            "samsara_crosscheck_per_driver_shortcuts": True,
            f"samsara_crosscheck_drv_scorecard_{d01_tok}": True,
        },
    )
    imp_mod.render_samsara_import_view(
        auth_context=_MGR,
        session_factory=sf,
        as_of_date=_TODAY,
    )
    assert (
        f"samsara_crosscheck_drv_scorecard_{d01_tok}"
        in recorded_per_drv["buttons_by_key"]
    )
    assert (
        f"samsara_crosscheck_drv_exceptions_{d02_tok}"
        in recorded_per_drv["buttons_by_key"]
    )
    assert st.session_state.get("perf_pending_nav_target") == {
        "subview": "Driver Scorecards",
        "driver_key": "scheduler:fixture driver 01",
        "window_start": "2026-12-10",
        "window_end": "2026-12-11",
        "source": "Samsara Imports & History",
    }

    # 4. Every widget key written by samsara_import_view starts with `samsara_`
    for key in recorded_per_drv["session_keys_written"]:
        assert key.startswith("samsara_"), f"Non-samsara_ widget key written: {key!r}"

    # 5. Logout purges all `samsara_*` and `perf_*` keys cleanly
    st.session_state.clear_locked_widget_keys()
    logout_manager(session_state=st.session_state)
    remaining_samsara = [
        k for k in st.session_state if str(k).startswith(("samsara_", "perf_"))
    ]
    assert remaining_samsara == []
