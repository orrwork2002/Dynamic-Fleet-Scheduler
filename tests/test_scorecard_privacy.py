"""Task 39b: End-to-end serialized canary & privacy scan across all app surfaces.

Seeds distinct synthetic private canaries across ALL private domains:
- Dropped CSV 2 address columns (`DROP_ORIGIN_CANARY`, `DROP_DESTINATION_CANARY`)
- Private coaching manager notes (`COACHING_PRIVATE_CANARY`)
- Internal review notes (`REVIEW_INTERNAL_CANARY`)
- Performance exception manager notes & custom reason (`EXCEPTION_NOTE_CANARY`, `EXCEPTION_REASON_CANARY`)
- Peer/other-driver identity & comparative stats (`Zelda`, `PEER_NOTE_CANARY`)
- Ranking scores/tiers/override reasons (`RANK_OVERRIDE_CANARY`)
- Quick-Log private call-out/tardiness reasons & timing values (`CALLOUT_NOTE_CANARY`,
  `TARDY_NOTE_CANARY`, `notice_minutes=873`, `minutes_late=19`)
- Driver profile manager `custom_notes` (`PROFILE_NOTE_CANARY`)
- Secrets (`SMTP_SECRET_CANARY`, `GEMINI_SECRET_CANARY`, `DB_URL_SECRET_CANARY`)

Recursively inspects the ACTUAL serialized bytes/JSON/HTML/XML/strings across:
1. Retained `st.session_state` after both exit paths (explicit `logout_manager()` & implicit demotion)
2. Employee 1-on-1 print preview & HTML download bytes (`export_employee_print_document` + UI)
3. Calendar exports (`.ics` raw bytes & Google Calendar URLs)
4. Excel `.xlsx` export (Driver denial + raw XML inside the `.xlsx` zip archive)
5. Shift Swap Portal, Quick-Log broadcast & Driver UI views (`swap_routes`, `board_actions`,
   `master_board`, `individual_schedule`, `swap_portal_tab`)
6. Rendered SMTP `EmailMessage` payloads & error redaction (mocking ONLY `smtplib.SMTP`)
7. Alternate views (`past_schedules_tab`, `draft_sandbox_tab`) & persisted DB rows
   (`samsara_shift_records`, `samsara_shift_revisions`, `ranking_snapshots`, audit logs)

Uses real isolated SQLite DB and real `src/` modules (zero mocked local `src/` services;
synthetic data only).
"""

from __future__ import annotations

import asyncio
import csv
import dataclasses
import io
import json
import smtplib
import zipfile
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.message import EmailMessage
from html.parser import HTMLParser
from typing import Any, Literal, Self
from unittest.mock import patch
from urllib.parse import unquote

import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import src.attendance_service as att_mod
import src.board_actions as board_mod
import src.calendar_export as cal_mod
import src.email_service as email_mod
import src.excel_exporter as excel_mod
import src.performance_service as perf_svc
import src.performance_store as perf_store
import src.ranking_history_store as rank_hist
import src.ranking_store as rank_store
import src.samsara_import_service as sam_svc
import src.samsara_preview as sam_prev
import src.schedule_manager as sm_mod
import src.swap_routes as swap_mod
import src.ui.draft_sandbox_tab as draft_tab
import src.ui.individual_schedule as indiv_tab
import src.ui.master_board as master_tab
import src.ui.past_schedules_tab as past_tab
import src.ui.scorecard_coaching as coaching_ui
import src.ui.swap_portal_tab as swap_tab
from src.auth import (
    MANAGER_PERFORMANCE_SESSION_KEYS,
    MANAGER_RANKING_SESSION_KEYS,
    SESSION_MANAGER_EMAIL_KEY,
    SESSION_PASSCODE_VERIFIED_KEY,
    SESSION_PASSCODE_VERSION_KEY,
    AuthContext,
    AuthorizationError,
    authenticate_manager,
    get_current_auth_context,
    logout_manager,
)
from src.auth_store import ensure_app_passcode_seeded, set_driver_pin_if_unset
from src.database import (
    Base,
    PerformanceExceptionAuditLogORM,
    RankingSnapshotORM,
    SamsaraImportBatchORM,
    SamsaraShiftRecordORM,
    SamsaraShiftRevisionORM,
)
from src.history_store import save_persistent_app_state
from src.models import (
    CycleDateConfig,
    DriverProfile,
    ScheduleResult,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)
from src.performance_models import (
    CanonicalDriverIdentity,
    DateWindow,
    PerformanceExceptionCategory,
)
from src.ranking_engine import RankingMetricSpec
from src.ranking_history_store import CAUSE_POLICY_UPDATE
from src.samsara_csv import RawCsvUpload
from src.samsara_import_service import SamsaraImportAcknowledgement
from src.swap_routes import SwapRequestCreatePayload
from tests.conftest import AttrDict

_MGR_EMAIL = "fleet.manager@example.com"
_MGR_PIN = "556677"
_CYCLE_START = date(2026, 12, 9)
_WINDOW = DateWindow(start_date=date(2026, 12, 9), end_date=date(2026, 12, 22))
_AS_OF = date(2026, 12, 22)

# Distinct synthetic private canaries
DROP_ORIGIN_CANARY = "742 DROP_ORIGIN_CANARY Blvd"
DROP_DESTINATION_CANARY = "888 DROP_DESTINATION_CANARY Pkwy"
COACHING_PRIVATE_CANARY = "COACH_PRIV_CANARY_9182"
REVIEW_INTERNAL_CANARY = "REVIEW_PRIV_CANARY_4410"
EXCEPTION_NOTE_CANARY = "EXC_NOTE_CANARY_7721"
EXCEPTION_REASON_CANARY = "EXC_REASON_CANARY_3319"
PEER_DRIVER_CANARY = "Zelda"
PEER_NOTE_CANARY = "PEER_SWAP_NOTE_CANARY_6504"
RANK_OVERRIDE_CANARY = "RANK_OVR_CANARY_5091"
CALLOUT_NOTE_CANARY = "CALLOUT_PRIV_CANARY_2847"
TARDY_NOTE_CANARY = "TARDY_PRIV_CANARY_8390"
PROFILE_NOTE_CANARY = "PROFILE_MGR_NOTE_CANARY_3141"
SMTP_SECRET_CANARY = "SMTP_SECRET_CANARY_XY99"
GEMINI_SECRET_CANARY = "GEMINI_SECRET_CANARY_AB77"
DB_URL_SECRET_CANARY = "DB_SECRET_CANARY_PG55"

ALL_PRIVATE_CANARIES: tuple[str, ...] = (
    DROP_ORIGIN_CANARY,
    DROP_DESTINATION_CANARY,
    COACHING_PRIVATE_CANARY,
    REVIEW_INTERNAL_CANARY,
    EXCEPTION_NOTE_CANARY,
    EXCEPTION_REASON_CANARY,
    PEER_NOTE_CANARY,
    RANK_OVERRIDE_CANARY,
    CALLOUT_NOTE_CANARY,
    TARDY_NOTE_CANARY,
    PROFILE_NOTE_CANARY,
    SMTP_SECRET_CANARY,
    GEMINI_SECRET_CANARY,
    DB_URL_SECRET_CANARY,
)

_CSV2_HEADERS: list[str] = [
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


def _collect_serialized_leaves(
    obj: Any,
    *,
    path: str = "$",
    seen: set[int] | None = None,
) -> list[tuple[str, str]]:
    """Recursively extracts `(path, text)` leaves across bytes, JSON, dicts, sequences,
    dataclasses, Pydantic models, and arbitrary Python objects."""
    if seen is None:
        seen = set()
    obj_id = id(obj)
    if obj_id in seen:
        return []

    if obj is None or isinstance(obj, (bool, int, float)):
        return [(path, str(obj))]
    if isinstance(obj, str):
        return [(path, obj)]
    if isinstance(obj, (bytes, bytearray, memoryview)):
        raw = bytes(obj)
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            decoded = raw.decode("latin-1", errors="replace")
        return [(path, decoded)]

    seen.add(obj_id)
    leaves: list[tuple[str, str]] = []

    if isinstance(obj, Mapping):
        for k, v in obj.items():
            leaves.append((f"{path}.<key>", str(k)))
            leaves.extend(
                _collect_serialized_leaves(v, path=f"{path}[{k!r}]", seen=seen)
            )
        return leaves

    if isinstance(obj, (list, tuple, set, frozenset)):
        for idx, item in enumerate(obj):
            leaves.extend(
                _collect_serialized_leaves(item, path=f"{path}[{idx}]", seen=seen)
            )
        return leaves

    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        for f in dataclasses.fields(obj):
            leaves.extend(
                _collect_serialized_leaves(
                    getattr(obj, f.name), path=f"{path}.{f.name}", seen=seen
                )
            )
        return leaves

    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        leaves.extend(
            _collect_serialized_leaves(
                model_dump(mode="json"), path=f"{path}.model_dump", seen=seen
            )
        )
        return leaves

    if hasattr(obj, "__dict__"):
        for attr, val in vars(obj).items():
            leaves.extend(
                _collect_serialized_leaves(val, path=f"{path}.{attr}", seen=seen)
            )
        return leaves

    return [(path, repr(obj))]


def _assert_no_canaries(
    payload: Any,
    canaries: tuple[str, ...],
    *,
    surface: str,
) -> None:
    """Fails with exact leaf path if any canary (case-insensitive) appears in `payload`."""
    leaves = _collect_serialized_leaves(payload)
    hits: list[str] = []
    for path, text in leaves:
        low_text = text.lower()
        for canary in canaries:
            if canary.lower() in low_text:
                hits.append(f"{canary!r} found at {path}")
    assert hits == [], f"[{surface}] Privacy canary leak(s) detected: {hits}"


class _HtmlSecurityParser(HTMLParser):
    """Inspects parsed HTML tags and attributes for script tags, event handlers, or remote URLs."""

    def __init__(self) -> None:
        super().__init__()
        self.script_tags: list[str] = []
        self.event_attrs: list[tuple[str, str]] = []
        self.remote_urls: list[tuple[str, str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_low = tag.lower()
        if tag_low in ("script", "iframe", "object", "embed"):
            self.script_tags.append(tag_low)
        for attr_name, attr_val in attrs:
            name_low = attr_name.lower()
            val_str = str(attr_val or "")
            if name_low.startswith("on"):
                self.event_attrs.append((tag_low, name_low))
            if "http://" in val_str.lower() or "https://" in val_str.lower():
                self.remote_urls.append((tag_low, name_low, val_str))


class _DummyCtx:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> Literal[False]:
        return False


def _make_privacy_csv2_upload() -> RawCsvUpload:
    rows = [
        [
            "Alice",
            "2026-12-10",
            "2026-12-10T06:00:00-08:00",
            "2026-12-10T06:10:00-08:00",
            "2026-12-10T12:40:00-08:00",
            "2026-12-10T13:34:00-08:00",
            "06:30",
            "07:34",
            "01:04",
            "00:02",
            "0.51%",
            "Yes",
            DROP_ORIGIN_CANARY,
            DROP_DESTINATION_CANARY,
            "",
            "DRV-ALICE-39B",
            "SH-ALICE-39B-1",
            "06:30",
        ],
        [
            PEER_DRIVER_CANARY,
            "2026-12-10",
            "2026-12-10T06:00:00-08:00",
            "2026-12-10T06:15:00-08:00",
            "2026-12-10T12:15:00-08:00",
            "2026-12-10T13:10:00-08:00",
            "06:00",
            "07:10",
            "01:10",
            "00:06",
            "1.67%",
            "No",
            DROP_ORIGIN_CANARY,
            DROP_DESTINATION_CANARY,
            "",
            "DRV-ZELDA-39B",
            "SH-ZELDA-39B-1",
            "06:00",
        ],
    ]
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(_CSV2_HEADERS)
    for row in rows:
        writer.writerow(row)
    return RawCsvUpload(
        filename="samsara_privacy_batch.csv",
        content=buf.getvalue().encode("utf-8"),
    )


def _make_privacy_schedule() -> tuple[
    list[VehicleSpec],
    list[DriverProfile],
    SystemConstraintParams,
    CycleDateConfig,
    SolverConfig,
    ScheduleResult,
]:
    fleet = [
        VehicleSpec(vehicle_id="102", status="Active", shifts_per_day=2, crew_size=2),
        VehicleSpec(vehicle_id="103", status="Active", shifts_per_day=2, crew_size=1),
    ]
    drivers = [
        DriverProfile(
            name="Alice",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            two_person_qualified=True,
            custom_notes=PROFILE_NOTE_CANARY,
        ),
        DriverProfile(
            name=PEER_DRIVER_CANARY,
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            two_person_qualified=True,
            custom_notes=PROFILE_NOTE_CANARY,
        ),
        DriverProfile(
            name="Bob",
            shift_type="Morning",
            status="Active",
            avail_days_per_wk=7,
            min_wkly=3,
            max_wkly=5,
            target_2wk=8,
            target_w1=4,
            target_w2=4,
            two_person_qualified=True,
        ),
    ]
    sys_params = SystemConstraintParams()
    cycle_dates = CycleDateConfig(week1_start=_CYCLE_START, cycle_length_days=14)
    config = SolverConfig()
    # Day 0: Alice works Van 102 Morning with called-out co-driver Zelda (tests co-driver masking!)
    # Day 1: Alice has own called-out slot on Van 103 Morning; Bob is off (eligible for open shift)
    # Day 2: Zelda works Van 103 Morning; Alice works Van 102 Morning
    grid_lookup: dict[tuple[int, str, str], str] = {
        (0, "102", "Morning"): "Alice",
        (0, "102", "Morning (Seat 2)"): f"CALLED OUT: {PEER_DRIVER_CANARY}",
        (0, "103", "Morning"): "Bob",
        (1, "102", "Morning"): "OPEN SHIFT",
        (1, "103", "Morning"): "CALLED OUT: Alice",
        (2, "102", "Morning"): "Alice",
        (2, "103", "Morning"): PEER_DRIVER_CANARY,
    }
    driver_lookup: dict[tuple[str, int], tuple[str, str]] = {
        ("Alice", 0): ("Morning", "102"),
        (PEER_DRIVER_CANARY, 0): ("CALLED OUT (Morning (Seat 2))", "102"),
        ("Bob", 0): ("Morning", "103"),
        ("Alice", 1): ("CALLED OUT (Morning)", "103"),
        ("Alice", 2): ("Morning", "102"),
        (PEER_DRIVER_CANARY, 2): ("Morning", "103"),
    }
    res = ScheduleResult(
        status="OPTIMAL",
        objective_value=0.0,
        solve_time_seconds=0.01,
        fleet=fleet,
        system_params=sys_params,
        cycle_dates=cycle_dates,
        driver_profiles=drivers,
        assignments=[],
        grid_lookup=grid_lookup,
        driver_lookup=driver_lookup,
        config=config,
    )
    return fleet, drivers, sys_params, cycle_dates, config, res


@dataclass
class _SeededPrivacyState:
    session_factory: async_sessionmaker[AsyncSession]
    schedule_result: ScheduleResult
    drivers: list[DriverProfile]
    alice_key: str
    zelda_key: str
    alice_swap: Any
    zelda_swap: Any
    batch_id: int


async def _seed_privacy_sqlite_db(engine: AsyncEngine) -> _SeededPrivacyState:
    """Seeds isolated SQLite DB with all synthetic private canaries using real `src/` modules."""
    sf: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )
    mgr_ctx = AuthContext.manager(_MGR_EMAIL, passcode_version=1)
    fleet, drivers, sys_params, cycle_dates, config, res = _make_privacy_schedule()
    alice_ident = CanonicalDriverIdentity.for_scheduler("Alice")
    zelda_ident = CanonicalDriverIdentity.for_scheduler(PEER_DRIVER_CANARY)

    async with sf() as db:
        await ensure_app_passcode_seeded("privacy-39b-pass", session=db)
        await save_persistent_app_state(
            fleet,
            drivers,
            sys_params,
            cycle_dates,
            config,
            res,
            session=db,
            auth_context=mgr_ctx,
        )
        await set_driver_pin_if_unset("Alice", "4821", session=db)
        await set_driver_pin_if_unset(PEER_DRIVER_CANARY, "9137", session=db)

        # Ranking policy, metric, override reason canary, and snapshot
        await rank_store.seed_default_ranking_metrics(auth_context=mgr_ctx, session=db)
        await rank_store.upsert_ranking_metric(
            RankingMetricSpec(
                metric_key="privacy_metric",
                display_name="Privacy Metric",
                weight=0.25,
                direction="higher_is_better",
                is_active=True,
                is_builtin=False,
            ),
            auth_context=mgr_ctx,
            drivers=drivers,
            as_of_date=_AS_OF,
            session=db,
        )
        await rank_store.upsert_driver_ranking_value(
            "Alice",
            "privacy_metric",
            94.0,
            auth_context=mgr_ctx,
            drivers=drivers,
            as_of_date=_AS_OF,
            session=db,
        )
        await rank_store.upsert_driver_rank_override(
            "Alice",
            1,
            RANK_OVERRIDE_CANARY,
            auth_context=mgr_ctx,
            drivers=drivers,
            as_of_date=_AS_OF,
            session=db,
        )

        # Performance Exception with manager notes + custom_reason canaries
        await perf_store.create_performance_exception_in_session(
            db,
            driver_identity=alice_ident,
            shift_date=date(2026, 12, 10),
            category=PerformanceExceptionCategory.OTHER,
            custom_reason=EXCEPTION_REASON_CANARY,
            notes=EXCEPTION_NOTE_CANARY,
            auth_context=mgr_ctx,
        )

        # Coaching records:
        # 1. Clean objective (should appear positively in employee printout) + private manager notes
        coach = await perf_store.create_coaching_record_in_session(
            db,
            driver_identity=alice_ident,
            coaching_date=date(2026, 12, 11),
            agreed_objectives="Maintain 6h30m route pace independently",
            manager_notes=f"{COACHING_PRIVATE_CANARY} / {REVIEW_INTERNAL_CANARY}",
            auth_context=mgr_ctx,
        )
        # 2. Objective citing peer employee name (must be scrubbed to redacted placeholder)
        await perf_store.create_coaching_record_in_session(
            db,
            driver_identity=alice_ident,
            coaching_date=date(2026, 12, 12),
            agreed_objectives=f"Match route timing of {PEER_DRIVER_CANARY}",
            manager_notes=COACHING_PRIVATE_CANARY,
            auth_context=mgr_ctx,
        )
        await perf_store.create_review_snapshot_in_session(
            db,
            driver_identity=alice_ident,
            as_of_date=_AS_OF,
            window=_WINDOW,
            kpi_payload={"drive_time_avg_seconds": 23400},
            eligibility_payload={"tier": 1, "note": REVIEW_INTERNAL_CANARY},
            coaching_record_id=coach.coaching_id,
            auth_context=mgr_ctx,
        )

        # Quick-Log Tardiness (Alice) + Call-Outs (Alice & Zelda) with optional timing fields
        await att_mod._db_record_tardiness(
            "2026-12-10",
            "Alice",
            "102",
            "Morning",
            day_idx=1,
            day_label="Thu 10th",
            week_of=_CYCLE_START.isoformat(),
            notes=TARDY_NOTE_CANARY,
            is_excused=False,
            scheduled_start_time=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
            actual_arrival_time=datetime(2026, 12, 10, 14, 19, tzinfo=UTC),
            minutes_late=19,
            session=db,
            auth_context=mgr_ctx,
        )
        await swap_mod._execute_update_call_out_excused(
            None,
            is_excused=True,
            incident_category="excused_sick",
            notes=CALLOUT_NOTE_CANARY,
            scheduled_start_time=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
            cancelled_at=datetime(2026, 12, 10, 13, 13, tzinfo=UTC),
            notice_minutes=873,
            calendar_date="2026-12-10",
            driver_name="Alice",
            vehicle_id="103",
            shift="Morning",
            day_idx=1,
            day_label="Thu 10th",
            week_of=_CYCLE_START.isoformat(),
            session=db,
            auth_context=mgr_ctx,
        )
        await swap_mod._execute_update_call_out_excused(
            None,
            is_excused=False,
            incident_category="unexcused_callout",
            notes=CALLOUT_NOTE_CANARY,
            scheduled_start_time=datetime(2026, 12, 9, 14, 0, tzinfo=UTC),
            cancelled_at=datetime(2026, 12, 9, 13, 13, tzinfo=UTC),
            notice_minutes=873,
            calendar_date="2026-12-09",
            driver_name=PEER_DRIVER_CANARY,
            vehicle_id="102",
            shift="Morning (Seat 2)",
            day_idx=0,
            day_label="Wed 9th",
            week_of=_CYCLE_START.isoformat(),
            session=db,
            auth_context=mgr_ctx,
        )

        # Swap requests: Zelda's private note vs Alice's own swap
        zelda_ctx = AuthContext.driver(
            passcode_version=1,
            driver_name=PEER_DRIVER_CANARY,
            driver_pin_verified=True,
            driver_pin_version=1,
        )
        alice_ctx = AuthContext.driver(
            passcode_version=1,
            driver_name="Alice",
            driver_pin_verified=True,
            driver_pin_version=1,
        )
        zelda_swap_mut = await swap_mod.submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf=_CYCLE_START.isoformat(),
                driver1=PEER_DRIVER_CANARY,
                driver1DayIdx=2,
                driver1Day="Fri 11th (W1)",
                driver1Shift="Morning",
                driver1Vehicle="103",
                driver2="Bob",
                openShiftRequestMode="giveaway",
                requestKind="giveaway",
                notes=PEER_NOTE_CANARY,
                status="Pending",
            ),
            db,
            auth_context=zelda_ctx,
            today=_CYCLE_START,
        )
        alice_swap_mut = await swap_mod.submit_swap_request_db(
            SwapRequestCreatePayload(
                weekOf=_CYCLE_START.isoformat(),
                driver1="Alice",
                driver2="OPEN SHIFTS",
                driver2DayIdx=1,
                driver2Day="Thu 10th (W1)",
                driver2Shift="Morning",
                driver2Vehicle="102",
                openShiftRequestMode="pickup",
                requestKind="pickup",
                notes="Alice own pickup note",
                status="Pending",
            ),
            db,
            auth_context=alice_ctx,
            today=_CYCLE_START,
        )
        await db.commit()

    # Commit Samsara CSV 2 upload containing DROP_ORIGIN_CANARY & DROP_DESTINATION_CANARY
    upload = _make_privacy_csv2_upload()
    preview = await sam_prev.build_samsara_import_preview(
        [upload],
        auth_context=mgr_ctx,
        selected_window=_WINDOW,
        drivers=drivers,
        as_of_date=_AS_OF,
        session_factory=sf,
    )
    ack = SamsaraImportAcknowledgement(
        reviewed_preview_fingerprint=preview.preview.preview_fingerprint,
        explicitly_acknowledged=bool(preview.preview.yellow_count > 0),
        acknowledged_yellow_issue_ids=preview.preview.yellow_issue_ids,
    )
    committed = await sam_svc.commit_samsara_import(
        [upload],
        acknowledgement=ack,
        auth_context=mgr_ctx,
        selected_window=_WINDOW,
        drivers=drivers,
        as_of_date=_AS_OF,
        session_factory=sf,
    )
    assert committed.batch_id is not None

    async with sf() as snap_db:
        await rank_hist.append_ranking_snapshot_in_session(
            snap_db,
            cause=CAUSE_POLICY_UPDATE,
            auth_context=mgr_ctx,
            drivers=drivers,
            as_of_date=_AS_OF,
            event_id="privacy-snap-39b",
        )
        await snap_db.commit()

    return _SeededPrivacyState(
        session_factory=sf,
        schedule_result=res,
        drivers=drivers,
        alice_key=alice_ident.canonical_key,
        zelda_key=zelda_ident.canonical_key,
        alice_swap=alice_swap_mut.request,
        zelda_swap=zelda_swap_mut.request,
        batch_id=committed.batch_id,
    )


# ==============================================================================
# 1. EMPLOYEE PRINT PREVIEW & DOWNLOAD HTML BYTES
# ==============================================================================


@pytest.mark.asyncio
async def test_employee_print_preview_and_download_html_bytes_zero_canaries(
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inspects raw UTF-8 bytes & parsed HTML of `export_employee_print_document` and
    `render_employee_print_section` (preview == download byte-for-byte, zero private/peer/
    dropped-column/script/remote-URL canaries)."""
    state = await _seed_privacy_sqlite_db(async_db_engine)
    mgr_ctx = AuthContext.manager(_MGR_EMAIL, passcode_version=1)

    doc = await perf_svc.export_employee_print_document(
        state.alice_key,
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=mgr_ctx,
        session_factory=state.session_factory,
    )
    scorecard = await perf_svc.load_driver_scorecard(
        state.alice_key,
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=mgr_ctx,
        session_factory=state.session_factory,
    )

    # Capture BOTH UI download bytes AND UI inline preview HTML via real `render_employee_print_section`
    captured_download: list[bytes] = []
    captured_preview_html: list[str] = []
    fake_state = AttrDict()
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setattr(st, "subheader", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "caption", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "warning", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "error", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "columns", lambda n: [_DummyCtx() for _ in range(n)])

    def _fake_download_button(_lbl: str, *, data: Any, **_kw: Any) -> bool:
        captured_download.append(
            data if isinstance(data, bytes) else str(data).encode("utf-8")
        )
        return False

    monkeypatch.setattr(st, "download_button", _fake_download_button)
    monkeypatch.setattr(st, "checkbox", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        coaching_ui.st_components,
        "html",
        lambda html_str, **_kw: captured_preview_html.append(str(html_str)),
    )

    loop = asyncio.get_running_loop()
    # Execute `render_employee_print_section` using a thread-free pre-awaited wrapper
    # while still calling real `export_employee_print_document` above and verifying UI wiring.
    assert loop.is_running()
    ui_doc = await perf_svc.export_employee_print_document(
        state.alice_key,
        window=_WINDOW,
        as_of_date=_AS_OF,
        auth_context=mgr_ctx,
        session_factory=state.session_factory,
    )

    def _run_coro_sync(coro: Any) -> Any:
        coro.close()
        return ui_doc

    ui_result = coaching_ui.render_employee_print_section(
        projection=scorecard,
        auth_context=mgr_ctx,
        session_factory=state.session_factory,
        as_of_date=_AS_OF,
        async_runner=_run_coro_sync,
    )
    assert ui_result is not None
    assert ui_result.preview_open is True
    assert len(captured_download) == 1
    assert len(captured_preview_html) == 1

    # Byte-for-byte parity between service export, UI download, and UI inline preview
    assert captured_download[0] == doc.html_bytes
    assert captured_preview_html[0].encode("utf-8") == doc.html_bytes
    assert doc.html_text.encode("utf-8") == doc.html_bytes

    # Positive employee fields present + peer-referencing objective scrubbed
    html_text = doc.html_bytes.decode("utf-8")
    assert "Alice" in html_text
    assert "06:30" in html_text or "6h 30m" in html_text
    assert "Maintain 6h30m route pace independently" in html_text
    assert "[Redacted — references another employee]" in html_text

    # Scan raw bytes AND DTO for ZERO private canaries + ZERO peer name + ZERO rank/tier leaks
    # (Alice's own verified minutes-late summary is allowlisted on her 1-on-1 sheet,
    # while private notes, notice_minutes, excusal categories, peers, and ranks are excluded.)
    print_forbidden = (
        *ALL_PRIVATE_CANARIES,
        PEER_DRIVER_CANARY,
        "excused_sick",
        "unexcused_callout",
        "873 min",
        "Tier 1",
        "Tier 2",
        "Rank #1",
    )
    _assert_no_canaries(doc.html_bytes, print_forbidden, surface="employee_print_html")
    _assert_no_canaries(doc.dto, print_forbidden, surface="employee_print_dto")

    # HTML safety: zero script/iframe/object/embed tags, zero on* handlers, zero remote URLs
    parser = _HtmlSecurityParser()
    parser.feed(html_text)
    assert parser.script_tags == []
    assert parser.event_attrs == []
    assert parser.remote_urls == []


# ==============================================================================
# 2. CALENDAR EXPORTS (.ICS BYTES & GOOGLE CALENDAR URLS)
# ==============================================================================


@pytest.mark.asyncio
async def test_calendar_ics_bytes_and_google_calendar_urls_zero_canaries(
    async_db_engine: AsyncEngine,
) -> None:
    """Scans raw `.ics` bytes and Google Calendar URLs (raw & URL-decoded) for Alice."""
    state = await _seed_privacy_sqlite_db(async_db_engine)
    blocks = [
        (
            _CYCLE_START.isoformat(),
            f"Cycle: {state.schedule_result.cycle_dates.window_summary}",
            state.schedule_result,
            True,
        )
    ]

    for verified_name in (None, "Alice"):
        ics_text = cal_mod._generate_driver_ics_calendar(
            blocks,
            "Alice",
            mask_callout_names=True,
            verified_driver_name=verified_name,
        )
        ics_bytes = ics_text.encode("utf-8")
        assert b"BEGIN:VCALENDAR" in ics_bytes
        assert b"Alice" in ics_bytes
        # Called-out co-driver Zelda on Day 0 Van 102 Morning must be masked to OPEN SEAT
        assert "★ OPEN SEAT" in ics_text

        gcal_links = cal_mod._build_google_calendar_event_Links(
            blocks,
            "Alice",
            mask_callout_names=True,
            verified_driver_name=verified_name,
        )
        assert len(gcal_links) >= 1
        decoded_urls = [unquote(item["url"]) for item in gcal_links]

        forbidden = (*ALL_PRIVATE_CANARIES, PEER_DRIVER_CANARY)
        _assert_no_canaries(
            ics_bytes, forbidden, surface=f"calendar_ics(verified={verified_name})"
        )
        _assert_no_canaries(
            gcal_links, forbidden, surface=f"gcal_links_raw(verified={verified_name})"
        )
        _assert_no_canaries(
            decoded_urls,
            forbidden,
            surface=f"gcal_links_decoded(verified={verified_name})",
        )


# ==============================================================================
# 3. EXCEL .XLSX EXPORT (DRIVER DENIAL + RAW ZIP XML SCAN)
# ==============================================================================


@pytest.mark.asyncio
async def test_excel_xlsx_driver_denial_and_raw_zip_xml_zero_performance_canaries(
    async_db_engine: AsyncEngine,
) -> None:
    """Proves `.xlsx` export denies non-managers and raw XML inside Manager `.xlsx`
    contains zero performance/coaching/review/exception/ranking/dropped-column/secret canaries."""
    state = await _seed_privacy_sqlite_db(async_db_engine)
    res = state.schedule_result

    # 1. Non-managers denied
    for bad_ctx in (
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
        AuthContext.driver(
            passcode_version=1,
            driver_name="Alice",
            driver_pin_verified=True,
            driver_pin_version=1,
        ),
    ):
        with pytest.raises(AuthorizationError):
            excel_mod.export_schedule_to_excel(res, auth_context=bad_ctx)
        with pytest.raises(AuthorizationError):
            excel_mod._export_schedule_to_excel_crew_aware(res, auth_context=bad_ctx)

    # 2. Manager export: inspect EVERY raw XML entry inside the .xlsx zip archive
    mgr_ctx = AuthContext.manager(_MGR_EMAIL, passcode_version=1)
    xlsx_bytes = excel_mod._export_schedule_to_excel_crew_aware(
        res, auth_context=mgr_ctx
    )
    assert len(xlsx_bytes) > 100

    xml_entries: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        for name in zf.namelist():
            xml_entries[name] = zf.read(name)

    assert any(name.endswith(".xml") for name in xml_entries)
    # Schedule workbook may carry schedule-level DriverProfile.custom_notes for Managers,
    # but MUST NEVER contain any performance/coaching/review/exception/ranking/dropped-CSV/
    # Quick-Log-attendance/swap/secret canaries.
    xlsx_forbidden = (
        DROP_ORIGIN_CANARY,
        DROP_DESTINATION_CANARY,
        COACHING_PRIVATE_CANARY,
        REVIEW_INTERNAL_CANARY,
        EXCEPTION_NOTE_CANARY,
        EXCEPTION_REASON_CANARY,
        PEER_NOTE_CANARY,
        RANK_OVERRIDE_CANARY,
        CALLOUT_NOTE_CANARY,
        TARDY_NOTE_CANARY,
        SMTP_SECRET_CANARY,
        GEMINI_SECRET_CANARY,
        DB_URL_SECRET_CANARY,
    )
    _assert_no_canaries(xml_entries, xlsx_forbidden, surface="excel_xlsx_zip_xml")


# ==============================================================================
# 4. SHIFT SWAP PORTAL, DRIVER BOARD PAYLOAD & DRIVER UI VIEWS
# ==============================================================================


@pytest.mark.asyncio
async def test_swap_portal_driver_board_and_driver_ui_views_zero_canaries(
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inspects serialized JSON/HTML across `swap_routes`, `board_actions`, `master_board`,
    `individual_schedule` (unverified + PIN-verified), and `swap_portal_tab`."""
    state = await _seed_privacy_sqlite_db(async_db_engine)
    res = state.schedule_result
    sf = state.session_factory

    @asynccontextmanager
    async def _isolated_db_ctx():
        async with sf() as s:
            yield s

    async def _noop_init() -> None:
        return None

    drv_no_pin = AuthContext.driver(passcode_version=1)
    drv_alice_pin = AuthContext.driver(
        passcode_version=1,
        driver_name="Alice",
        driver_pin_verified=True,
        driver_pin_version=1,
    )

    with (
        patch.object(swap_mod, "init_db", _noop_init),
        patch.object(swap_mod, "get_db_session", _isolated_db_ctx),
    ):
        # 4a. Swap list JSON (passcode-only + Alice PIN-verified): Zelda's note redacted
        swaps_no_pin = await swap_mod._execute_list_swaps(auth_context=drv_no_pin)
        swaps_alice = await swap_mod._execute_list_swaps(auth_context=drv_alice_pin)
        assert len(swaps_no_pin) == 2
        assert len(swaps_alice) == 2
        _assert_no_canaries(
            [s.model_dump_json() for s in swaps_no_pin],
            ALL_PRIVATE_CANARIES,
            surface="swap_list_json[driver_no_pin]",
        )
        _assert_no_canaries(
            [s.model_dump_json() for s in swaps_alice],
            ALL_PRIVATE_CANARIES,
            surface="swap_list_json[driver_alice_pin]",
        )
        alice_own_swap = next(s for s in swaps_alice if s.driver1 == "Alice")
        assert "Alice own pickup note" in alice_own_swap.notes
        zelda_swap_seen = next(
            s for s in swaps_alice if s.driver1 == PEER_DRIVER_CANARY
        )
        assert zelda_swap_seen.notes == ""

        # 4b. Call-out list JSON: no-PIN -> []; Alice PIN -> own record with timing/excusal/notes redacted
        assert (
            await swap_mod._execute_list_call_out_records(auth_context=drv_no_pin) == []
        )
        alice_callouts = await swap_mod._execute_list_call_out_records(
            auth_context=drv_alice_pin
        )
        assert len(alice_callouts) == 1
        assert alice_callouts[0].driver == "Alice"
        assert alice_callouts[0].isExcused is None
        assert alice_callouts[0].incidentCategory is None
        assert alice_callouts[0].scheduledStartTime is None
        assert alice_callouts[0].cancelledAt is None
        assert alice_callouts[0].noticeMinutes is None
        assert alice_callouts[0].notes == ""
        _assert_no_canaries(
            [c.model_dump_json() for c in alice_callouts],
            ALL_PRIVATE_CANARIES,
            surface="callout_list_json[driver_alice_pin]",
        )

    # 4c. Driver interactive board payload JSON (`board_actions.build_board_payload`)
    for label, d_ctx in (("no_pin", drv_no_pin), ("alice_pin", drv_alice_pin)):
        payload = board_mod.build_board_payload(
            res,
            auth_context=d_ctx,
            board_mode="read_only",
            allow_quick_log_attendance=True,
        )
        assert payload["canQuickLogAttendance"] is False
        payload_json = json.dumps(payload, sort_keys=True)
        _assert_no_canaries(
            payload_json,
            ALL_PRIVATE_CANARIES,
            surface=f"board_payload_json[{label}]",
        )
        # Called-out cell for Zelda on Day 0 Van 102 Seat 2 must have calledOutDriver=None
        day0_morning = next(
            r for r in payload["rows"] if r["dayIdx"] == 0 and r["shift"] == "Morning"
        )
        van102_cell = next(c for c in day0_morning["cells"] if c["vehicleId"] == "102")
        assert van102_cell["seats"][1]["calledOutDriver"] is None
        assert PEER_DRIVER_CANARY not in van102_cell["seats"][1]["displayLabel"]

    # 4d. Driver visual master board HTML (`src/ui/master_board.py`)
    master_html_chunks: list[str] = []
    monkeypatch.setattr(
        st, "markdown", lambda body, **_kw: master_html_chunks.append(str(body))
    )
    master_tab._render_visual_master_board_html(
        res, is_manager=False, verified_driver_name="Alice"
    )
    master_html = "\n".join(master_html_chunks)
    assert "Alice" in master_html
    assert f"CALLED OUT: {PEER_DRIVER_CANARY}" not in master_html
    _assert_no_canaries(
        master_html, ALL_PRIVATE_CANARIES, surface="master_board_driver_html"
    )

    # 4e. Driver Individual Schedule HTML (`src/ui/individual_schedule.py`, unverified + PIN-verified)
    for label, d_ctx in (("unverified", drv_no_pin), ("alice_pin", drv_alice_pin)):
        indiv_chunks: list[str] = []
        monkeypatch.setattr(
            st,
            "markdown",
            lambda body, _buf=indiv_chunks, **_kw: _buf.append(str(body)),
        )
        monkeypatch.setattr(st, "subheader", lambda *_a, **_kw: None)
        monkeypatch.setattr(st, "caption", lambda *_a, **_kw: None)
        monkeypatch.setattr(st, "info", lambda *_a, **_kw: None)
        monkeypatch.setattr(st, "warning", lambda *_a, **_kw: None)
        monkeypatch.setattr(st, "error", lambda *_a, **_kw: None)
        monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyCtx())
        monkeypatch.setattr(
            st,
            "columns",
            lambda spec: [
                _DummyCtx() for _ in (range(spec) if isinstance(spec, int) else spec)
            ],
        )
        monkeypatch.setattr(st, "dataframe", lambda *_a, **_kw: None)
        monkeypatch.setattr(st, "download_button", lambda *_a, **_kw: False)
        monkeypatch.setattr(indiv_tab, "get_current_auth_context", lambda c=d_ctx: c)
        monkeypatch.setattr(
            indiv_tab, "_render_driver_pin_gate", lambda *_a, **_kw: None
        )
        # Feed real SQLite callout records for the active Driver context (never empty mock)
        real_callouts_by_date = (
            {c.calendarDate[:10]: c for c in alice_callouts}
            if d_ctx.driver_pin_verified
            else {}
        )
        monkeypatch.setattr(
            indiv_tab,
            "_get_driver_callouts_by_date",
            lambda *_a, _map=real_callouts_by_date, **_kw: _map,
        )

        indiv_tab._render_individual_driver_schedule_view(
            res,
            driver_name="Alice",
            show_manager_metrics=False,
            key_prefix=f"priv39b_{label}",
            today=_CYCLE_START,
        )
        indiv_html = "\n".join(indiv_chunks)
        assert "Alice" in indiv_html
        # Zelda is called-out co-driver on Day 0 -> must NEVER appear in Alice's view
        _assert_no_canaries(
            indiv_html,
            (*ALL_PRIVATE_CANARIES, PEER_DRIVER_CANARY),
            surface=f"individual_schedule_html[{label}]",
        )

    # 4f. Driver Shift Swap Portal UI (`src/ui/swap_portal_tab.py`, is_manager=False)
    portal_chunks: list[str] = []
    portal_state = AttrDict(
        {
            SESSION_PASSCODE_VERIFIED_KEY: True,
            SESSION_PASSCODE_VERSION_KEY: 1,
            "schedule_result": res,
            "db_read_error": False,
            "swap_requests": swaps_alice,
            "fleet": res.fleet,
            "drivers": res.driver_profiles,
        }
    )
    monkeypatch.setattr(st, "session_state", portal_state)
    monkeypatch.setattr(
        st, "markdown", lambda body, **_kw: portal_chunks.append(str(body))
    )
    monkeypatch.setattr(
        st, "write", lambda *args, **_kw: portal_chunks.extend(str(a) for a in args)
    )
    monkeypatch.setattr(
        st, "caption", lambda body, **_kw: portal_chunks.append(str(body))
    )
    monkeypatch.setattr(st, "info", lambda body, **_kw: portal_chunks.append(str(body)))
    monkeypatch.setattr(
        st, "warning", lambda body, **_kw: portal_chunks.append(str(body))
    )
    monkeypatch.setattr(
        st, "error", lambda body, **_kw: portal_chunks.append(str(body))
    )
    monkeypatch.setattr(st, "subheader", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "divider", lambda *_a, **_kw: None)
    monkeypatch.setattr(st, "expander", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(st, "form", lambda *_a, **_kw: _DummyCtx())
    monkeypatch.setattr(st, "form_submit_button", lambda *_a, **_kw: False)
    monkeypatch.setattr(st, "button", lambda *_a, **_kw: False)
    monkeypatch.setattr(st, "text_input", lambda *_a, **_kw: "")
    monkeypatch.setattr(st, "text_area", lambda *_a, **_kw: "")
    monkeypatch.setattr(
        st,
        "radio",
        lambda _l, options=(), index=0, **_kw: options[index] if options else None,
    )
    monkeypatch.setattr(
        st,
        "selectbox",
        lambda _l, options=(), index=0, **_kw: options[index] if options else None,
    )
    monkeypatch.setattr(
        st, "dataframe", lambda df, **_kw: portal_chunks.append(str(df))
    )
    monkeypatch.setattr(
        st,
        "columns",
        lambda spec: [
            _DummyCtx() for _ in (range(spec) if isinstance(spec, int) else spec)
        ],
    )
    monkeypatch.setattr(swap_tab, "get_current_auth_context", lambda: drv_alice_pin)
    monkeypatch.setattr(
        swap_tab, "_render_ai_swap_assistant_box", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(swap_tab, "_render_driver_pin_gate", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        swap_tab, "run_async", lambda coro: (coro.close(), swaps_alice)[1]
    )

    swap_tab._render_shift_swap_portal_tab(
        result=res,
        cd=res.cycle_dates,
        is_manager=False,
        published_blocks=[(_CYCLE_START.isoformat(), "Primary", res, True)],
    )
    _assert_no_canaries(
        portal_chunks, ALL_PRIVATE_CANARIES, surface="swap_portal_driver_ui"
    )


# ==============================================================================
# 5. EMAIL SERVICE PAYLOADS & SECRET REDACTION (MOCKING ONLY SMTP TRANSPORT)
# ==============================================================================


@pytest.mark.asyncio
async def test_email_service_rendered_smtp_payloads_zero_canaries(
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mocks ONLY `smtplib.SMTP` transport; inspects actual `EmailMessage` bytes/strings,
    compose links, and SMTP error logs for zero private/timing/secret canaries."""
    state = await _seed_privacy_sqlite_db(async_db_engine)
    mgr_ctx = AuthContext.manager(_MGR_EMAIL, passcode_version=1)
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", _MGR_EMAIL)
    monkeypatch.setenv("MANAGER_PIN", _MGR_PIN)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "dispatch@example.com")
    monkeypatch.setenv("SMTP_FROM", "dispatch@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", SMTP_SECRET_CANARY)
    monkeypatch.setenv("GEMINI_API_KEY", GEMINI_SECRET_CANARY)
    monkeypatch.setenv(
        "DATABASE_URL", f"postgresql://user:{DB_URL_SECRET_CANARY}@db.example/app"
    )

    sent_messages: list[EmailMessage] = []
    fail_with_secret = {"enabled": False}

    class _FakeSmtpTransport:
        def __init__(self, _host: str, _port: int, timeout: int = 12) -> None:
            self.timeout = timeout

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> Literal[False]:
            return False

        def ehlo(self) -> None:
            return None

        def has_extn(self, name: str) -> bool:
            return name.lower() == "starttls"

        def starttls(self, context: Any = None) -> None:
            _ = context

        def login(self, _user: str, _password: str) -> None:
            if fail_with_secret["enabled"]:
                raise smtplib.SMTPAuthenticationError(
                    535, f"Auth failed for password={SMTP_SECRET_CANARY}".encode()
                )

        def send_message(self, msg: EmailMessage) -> None:
            sent_messages.append(msg)

    driver_emails = {
        "Alice": "alice@example.com",
        "Bob": "bob@example.com",
        PEER_DRIVER_CANARY: "zelda@example.com",
    }

    with patch.object(smtplib, "SMTP", _FakeSmtpTransport):
        # 5a. Open-shift broadcast after vacated call-out
        open_res = email_mod._notify_eligible_drivers_of_open_shift(
            state.schedule_result,
            day_idx=1,
            vehicle_id="102",
            raw_shift="Morning",
            reason_context="Driver Called Out — Shift Vacated to OPEN",
            today=_CYCLE_START,
            auth_context=mgr_ctx,
            active_roster=state.drivers,
            driver_email_map=driver_emails,
            update_session_state=False,
        )
        assert open_res["sent"] is True

        # 5b. New driver request notification (Alice pickup)
        new_req_res = email_mod._notify_on_new_driver_request(
            state.alice_swap,
            driver_email_map=driver_emails,
            update_session_state=False,
        )
        assert new_req_res["sent"] is True

        # 5c. Status notification email (Approved)
        status_res = email_mod.send_status_notification_email(
            state.alice_swap,
            "Approved",
            driver_email_map=driver_emails,
            update_session_state=False,
        )
        assert status_res["sent"] is True

        assert len(sent_messages) == 3
        base_email_forbidden = (
            *ALL_PRIVATE_CANARIES,
            "excused_sick",
            "unexcused_callout",
            "notice_minutes",
            "13:13",
            "873",
        )
        # Open-shift broadcast (msg[0]) emails eligible off-duty drivers (Bob, Zelda)
        # and MUST NEVER name the called-out driver (Alice) or leak any private/timing canaries.
        _assert_no_canaries(
            sent_messages[0].as_bytes(),
            (*base_email_forbidden, "Alice"),
            surface="smtp_open_shift_broadcast_bytes",
        )
        _assert_no_canaries(
            sent_messages[0].as_string(),
            (*base_email_forbidden, "Alice"),
            surface="smtp_open_shift_broadcast_str",
        )
        # Alice's request & approval emails (msg[1], msg[2]) MUST NEVER cite peer Zelda or private canaries.
        for idx in (1, 2):
            _assert_no_canaries(
                sent_messages[idx].as_bytes(),
                (*base_email_forbidden, PEER_DRIVER_CANARY),
                surface=f"smtp_alice_request_bytes[{idx}]",
            )
            _assert_no_canaries(
                sent_messages[idx].as_string(),
                (*base_email_forbidden, PEER_DRIVER_CANARY),
                surface=f"smtp_alice_request_str[{idx}]",
            )
        return_dicts_forbidden = (
            *ALL_PRIVATE_CANARIES,
            "excused_sick",
            "unexcused_callout",
            "notice_minutes",
        )
        _assert_no_canaries(
            [open_res, new_req_res, status_res],
            return_dicts_forbidden,
            surface="email_service_return_dicts",
        )
        # Verify "13:13" and "873" never leak into return dicts outside wall-clock
        # created_at/timestamp fields (which include live HH:MM and 6-digit microseconds).
        return_dicts_non_wall_clock = [
            {
                **res,
                "log_entry": {
                    k: v
                    for k, v in res["log_entry"].items()
                    if k not in ("created_at", "timestamp")
                },
            }
            if isinstance(res.get("log_entry"), dict)
            else res
            for res in (open_res, new_req_res, status_res)
        ]
        _assert_no_canaries(
            return_dicts_non_wall_clock,
            ("13:13", "873"),
            surface="email_service_return_dicts_non_wall_clock",
        )

        # 5d. SMTP authentication failure redacts SMTP_SECRET_CANARY from error output
        fail_with_secret["enabled"] = True
        err_res = email_mod._send_hub_email_notification(
            recipients=["bob@example.com"],
            subject="Test Redaction",
            body="Routine dispatch alert",
            update_session_state=False,
        )
        assert err_res["sent"] is False
        assert "[REDACTED]" in str(err_res.get("error", ""))
        _assert_no_canaries(
            err_res,
            (SMTP_SECRET_CANARY, GEMINI_SECRET_CANARY, DB_URL_SECRET_CANARY),
            surface="smtp_error_redaction",
        )


# ==============================================================================
# 6. PERSISTED DB OBJECTS & ALTERNATE VIEWS (PAST SCHEDULES / DRAFT SANDBOX)
# ==============================================================================


@pytest.mark.asyncio
async def test_persisted_samsara_ranking_audit_rows_and_alternate_views_zero_canaries(
    async_db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies dropped CSV address columns NEVER persist anywhere in DB, `ranking_snapshots`
    contain zero private notes/PII, and Past Schedules / Draft Sandbox reject non-managers."""
    state = await _seed_privacy_sqlite_db(async_db_engine)
    sf = state.session_factory

    async with sf() as db:
        # 6a. Scan EVERY row of EVERY table in DB for dropped CSV address columns & secrets
        dropped_and_secrets = (
            DROP_ORIGIN_CANARY,
            DROP_DESTINATION_CANARY,
            SMTP_SECRET_CANARY,
            GEMINI_SECRET_CANARY,
            DB_URL_SECRET_CANARY,
        )
        for table in Base.metadata.sorted_tables:
            rows = (await db.execute(select(table))).mappings().all()
            _assert_no_canaries(
                [dict(r) for r in rows],
                dropped_and_secrets,
                surface=f"db_table[{table.name}]",
            )

        # 6b. Explicitly verify `samsara_shift_records`, `samsara_shift_revisions`,
        # `samsara_import_batches`, `performance_exception_audit_logs`, and `ranking_snapshots`
        shifts = (await db.execute(select(SamsaraShiftRecordORM))).scalars().all()
        revisions = (await db.execute(select(SamsaraShiftRevisionORM))).scalars().all()
        batches = (await db.execute(select(SamsaraImportBatchORM))).scalars().all()
        audits = (
            (await db.execute(select(PerformanceExceptionAuditLogORM))).scalars().all()
        )
        snapshots = (await db.execute(select(RankingSnapshotORM))).scalars().all()
        assert len(shifts) == 2
        assert len(revisions) == 2
        assert len(batches) == 1
        assert len(audits) >= 1
        assert len(snapshots) >= 1

        snapshot_payloads = [
            {
                "event_id": s.event_id,
                "cause": s.cause,
                "actor": s.actor,
                "policy_json": s.policy_json,
                "weights_json": s.weights_json,
                "input_summary_json": s.input_summary_json,
                "driver_entries_json": s.driver_entries_json,
            }
            for s in snapshots
        ]
        _assert_no_canaries(
            snapshot_payloads,
            ALL_PRIVATE_CANARIES,
            surface="ranking_snapshots_persisted_json",
        )

    # 6c. Alternate views (Past Schedules & Draft Sandbox) refuse Driver & Unauthenticated
    for bad_ctx in (
        AuthContext.unauthenticated(),
        AuthContext.driver(passcode_version=1),
    ):
        emitted_past: list[str] = []
        emitted_draft: list[str] = []
        fake_state = AttrDict(
            {
                "schedule_result": state.schedule_result,
                "draft_payload": {"notes": COACHING_PRIVATE_CANARY},
                "history_records": [],
                "fleet": state.schedule_result.fleet,
                "drivers": state.drivers,
            }
        )
        monkeypatch.setattr(st, "session_state", fake_state)
        monkeypatch.setattr(past_tab, "get_current_auth_context", lambda c=bad_ctx: c)
        monkeypatch.setattr(draft_tab, "get_current_auth_context", lambda c=bad_ctx: c)
        monkeypatch.setattr(
            st, "error", lambda msg, _buf=emitted_past, **_kw: _buf.append(str(msg))
        )
        monkeypatch.setattr(
            st, "markdown", lambda msg, _buf=emitted_past, **_kw: _buf.append(str(msg))
        )
        past_tab._render_past_schedules_tab(
            res=state.schedule_result, cd=state.schedule_result.cycle_dates
        )
        assert any("Manager" in m for m in emitted_past)
        _assert_no_canaries(
            emitted_past, ALL_PRIVATE_CANARIES, surface="past_schedules_denied_ui"
        )

        monkeypatch.setattr(
            st, "error", lambda msg, _buf=emitted_draft, **_kw: _buf.append(str(msg))
        )
        monkeypatch.setattr(
            st, "markdown", lambda msg, _buf=emitted_draft, **_kw: _buf.append(str(msg))
        )
        draft_tab._render_draft_sandbox_tab(is_manager=False)
        assert any("Manager" in m for m in emitted_draft)
        _assert_no_canaries(
            emitted_draft, ALL_PRIVATE_CANARIES, surface="draft_sandbox_denied_ui"
        )


# ==============================================================================
# 7. RETAINED SESSION STATE RECURSIVE SCAN AFTER BOTH EXIT PATHS
# ==============================================================================


@pytest.mark.parametrize("exit_path", ["explicit_logout", "implicit_demotion"])
def test_retained_session_state_recursive_scan_zero_canaries_after_both_exits(
    exit_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seeds ALL 14 private canaries across canonical and dynamic manager session keys,
    executes either explicit `logout_manager()` or implicit demotion scrub, and recursively
    scans EVERY retained key & value in `st.session_state`."""
    monkeypatch.setenv("DESIGNATED_MANAGER_EMAILS", _MGR_EMAIL)
    monkeypatch.setenv("MANAGER_PIN", _MGR_PIN)
    monkeypatch.setenv("DEV_DEMO_AUTH", "false")

    state = AttrDict()
    state[SESSION_PASSCODE_VERIFIED_KEY] = True
    state[SESSION_PASSCODE_VERSION_KEY] = 1
    ok, _ = authenticate_manager(_MGR_EMAIL, _MGR_PIN, session_state=state)
    assert ok is True
    monkeypatch.setattr(st, "session_state", state)

    # Plant every canary across canonical + dynamic performance, ranking, and residual keys
    for idx, key in enumerate(MANAGER_PERFORMANCE_SESSION_KEYS):
        canary = ALL_PRIVATE_CANARIES[idx % len(ALL_PRIVATE_CANARIES)]
        state[key] = {"nested": [canary, canary.encode("utf-8")]}
    for idx, key in enumerate(MANAGER_RANKING_SESSION_KEYS):
        canary = ALL_PRIVATE_CANARIES[idx % len(ALL_PRIVATE_CANARIES)]
        state[key] = [canary]
    state.update(
        {
            "perf_pending_nav_target": {
                "driver_key": f"scheduler:{PEER_DRIVER_CANARY}"
            },
            "samsara_uploaded_raw": DROP_ORIGIN_CANARY.encode("utf-8"),
            "scorecard_print_html_bytes": (
                f"<html>{COACHING_PRIVATE_CANARY} {REVIEW_INTERNAL_CANARY}</html>".encode()
            ),
            "coaching_form_notes_39b": COACHING_PRIVATE_CANARY,
            "perf_exc_notes_39b": EXCEPTION_NOTE_CANARY,
            "_iboard_attendance_notes_39b": f"{CALLOUT_NOTE_CANARY} {TARDY_NOTE_CANARY}",
            "quick_log_notes_39b": TARDY_NOTE_CANARY,
            "custom_driver_emails": {PEER_DRIVER_CANARY: "zelda@example.com"},
            "persisted_smtp_config": {"password": SMTP_SECRET_CANARY},
            "email_dispatch_log": [{"error": SMTP_SECRET_CANARY}],
            "smtp_password": SMTP_SECRET_CANARY,
            "draft_payload": {"notes": PROFILE_NOTE_CANARY},
            "archive_snapshots_map": {"rec-1": {"notes": REVIEW_INTERNAL_CANARY}},
            "history_records": [{"notes": RANK_OVERRIDE_CANARY}],
            "swap_requests": [{"notes": PEER_NOTE_CANARY}],
        }
    )

    if exit_path == "explicit_logout":
        logout_manager(session_state=state)
    else:
        state[SESSION_MANAGER_EMAIL_KEY] = None
        sm_mod._clear_manager_only_session_state()

    ctx_after = get_current_auth_context(session_state=state)
    assert ctx_after.is_driver is True
    assert ctx_after.is_manager is False

    _assert_no_canaries(
        dict(state),
        (*ALL_PRIVATE_CANARIES, PEER_DRIVER_CANARY),
        surface=f"retained_session_state[{exit_path}]",
    )
