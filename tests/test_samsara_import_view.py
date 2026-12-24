"""Tests for Manager-only Samsara CSV upload view (`src/ui/samsara_import_view.py`, Row 32a).

Executes against real async SQLite, real `tests/fixtures/scorecards/` CSVs, and real
`src/samsara_preview.py` / `src/samsara_csv.py` (zero mocked local `src/` services),
mocking only the Streamlit widget boundary.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import date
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

from src.auth import (
    SESSION_MANAGER_EMAIL_KEY,
    AuthContext,
    AuthorizationError,
    logout_manager,
)
from src.database import (
    Base,
    DriverProfileORM,
    PerformanceArchivedDriverORM,
    SamsaraDriverMappingORM,
)
from src.performance_models import (
    CsvFileKind,
    DateWindow,
    DriverIdentityKind,
    IdentityResolutionAction,
)
from src.samsara_csv import (
    RawCsvUpload,
    compute_batch_source_digest,
    compute_file_sha256,
)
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
    values = inputs or {}
    recorded: dict[str, Any] = {
        "errors": [],
        "warnings": [],
        "infos": [],
        "captions": [],
        "subheaders": [],
        "markdowns": [],
        "codes": [],
        "expanders": [],
        "dataframes": [],
        "file_uploaders": [],
        "selectboxes": {},
        "text_inputs": {},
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
        st,
        "code",
        lambda body, language=None, **_kw: recorded["codes"].append(
            {"body": str(body), "language": language}
        ),
    )
    monkeypatch.setattr(
        st, "dataframe", lambda df, **_kw: recorded["dataframes"].append(df.copy())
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
        "captions",
        "subheaders",
        "markdowns",
        "expanders",
    ):
        parts.extend(str(item) for item in recorded[key])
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
    assert len(recorded["dataframes"]) == 1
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
    assert len(recorded["dataframes"]) == 1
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
    assert "samsara_yellow_ack" not in st.session_state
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
