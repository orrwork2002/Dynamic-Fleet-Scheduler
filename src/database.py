"""Asynchronous SQLAlchemy 2.0 ORM Schema & Neon Serverless PostgreSQL Engine Configuration."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime
import os
import threading
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import weakref

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    synonym,
)
from sqlalchemy.pool import NullPool

from src.models import (
    AssignmentRecord,
    CycleDateConfig,
    DriverProfile,
    HistoricalCycleRecord,
    SolverConfig,
    SystemConstraintParams,
    VehicleSpec,
)


# ==============================================================================
# 1. NEON SERVERLESS POSTGRESQL CONNECTION & ENGINE SETUP
# ==============================================================================


def _resolve_neon_database_url() -> str:
    """
    Resolves the Neon PostgreSQL connection string from environment variables or
    Streamlit secrets and normalizes it for SQLAlchemy's `postgresql+asyncpg` driver.
    """
    # 1. Check for an explicit local development override first!
    raw_url = (
        os.getenv("LOCAL_DEV_DATABASE_URL")
        or os.getenv("DATABASE_URL")
        or os.getenv("NEON_DATABASE_URL")
    )
    if not raw_url:
        try:
            import streamlit as st

            if "LOCAL_DEV_DATABASE_URL" in st.secrets:
                raw_url = st.secrets["LOCAL_DEV_DATABASE_URL"]
            elif "DATABASE_URL" in st.secrets:
                raw_url = st.secrets["DATABASE_URL"]
            elif "neon" in st.secrets and "url" in st.secrets["neon"]:
                raw_url = st.secrets["neon"]["url"]
        except Exception:
            pass

    if not raw_url:
        raw_url = "postgresql+asyncpg://neondb_owner:password@ep-example.us-west-2.aws.neon.tech/neondb?ssl=require"

    # Normalize scheme for asyncpg
    if raw_url.startswith("postgres://"):
        raw_url = raw_url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif raw_url.startswith("postgresql://") and "+asyncpg" not in raw_url:
        raw_url = raw_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    # Translate libpq query params (sslmode=require, channel_binding=require) for asyncpg
    parts = urlsplit(raw_url)
    query_params = dict(parse_qsl(parts.query))
    if "sslmode" in query_params:
        ssl_mode = query_params.pop("sslmode")
        if ssl_mode in ("require", "verify-ca", "verify-full") and "ssl" not in query_params:
            query_params["ssl"] = "require"
    query_params.pop("channel_binding", None)

    normalized_query = urlencode(query_params)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, normalized_query, parts.fragment))


DATABASE_URL: str = _resolve_neon_database_url()
USE_NULL_POOL: bool = os.getenv("NEON_USE_NULL_POOL", "true").strip().lower() in ("1", "true", "yes")

_bg_loop: Optional[asyncio.AbstractEventLoop] = None
_bg_loop_thread: Optional[threading.Thread] = None
_bg_loop_lock = threading.Lock()


def get_background_event_loop() -> asyncio.AbstractEventLoop:
    """
    Returns a persistent background event loop running on a dedicated daemon thread
    so `AsyncEngine` connections never cross event loops.
    """
    global _bg_loop, _bg_loop_thread
    if (
        _bg_loop is not None
        and not _bg_loop.is_closed()
        and _bg_loop_thread is not None
        and _bg_loop_thread.is_alive()
    ):
        return _bg_loop

    with _bg_loop_lock:
        if (
            _bg_loop is None
            or _bg_loop.is_closed()
            or _bg_loop_thread is None
            or not _bg_loop_thread.is_alive()
        ):
            loop = asyncio.new_event_loop()
            ready_event = threading.Event()

            def _run_background_loop() -> None:
                asyncio.set_event_loop(loop)
                loop.call_soon(ready_event.set)
                loop.run_forever()

            thread = threading.Thread(
                target=_run_background_loop,
                name="seattle-hub-db-event-loop",
                daemon=True,
            )
            thread.start()
            ready_event.wait()
            _bg_loop = loop
            _bg_loop_thread = thread
        return _bg_loop


def run_async(coro: Any) -> Any:
    """
    Executes an async coroutine on the persistent background event loop thread
    via `asyncio.run_coroutine_threadsafe` so `AsyncEngine` connections never cross event loops.
    """
    loop = get_background_event_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result()


def create_neon_async_engine(database_url: Optional[str] = None) -> AsyncEngine:
    """
    Creates an AsyncEngine tuned for Neon Serverless PostgreSQL (scale-to-zero & PgBouncer).
    - Uses `NullPool` by default (recommended for serverless / Streamlit reruns with PgBouncer)
      or `pool_pre_ping=True` with `pool_recycle=300` when connection pooling is enabled.
    - Sets `statement_cache_size=0` in `connect_args` for compatibility with Neon's
      PgBouncer transaction pooler (`-pooler` endpoints).
    """
    url = database_url or DATABASE_URL
    connect_args = {
        "statement_cache_size": 0,
        "command_timeout": 30,
    }
    if USE_NULL_POOL:
        return create_async_engine(
            url,
            poolclass=NullPool,
            connect_args=connect_args,
            echo=False,
        )
    return create_async_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=300,
        pool_size=5,
        max_overflow=10,
        connect_args=connect_args,
        echo=False,
    )


engine: AsyncEngine = create_neon_async_engine()

AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


@asynccontextmanager
async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Asynchronous context manager yielding a transactional SQLAlchemy `AsyncSession`."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def get_async_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency yielding an `AsyncSession`."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


# ==============================================================================
# 2. DECLARATIVE BASE & RELATIONAL ORM MODELS
# ==============================================================================


class Base(DeclarativeBase):
    """Declarative base class for all Seattle Hub Scheduling Engine ORM models."""
    pass


# ------------------------------------------------------------------------------
# 2.1 SystemConstraintParams -> `system_constraint_params`
# ------------------------------------------------------------------------------
class SystemConstraintParamsORM(Base):
    """Relational mapping for `SystemConstraintParams` (Section 2 of Control Panel)."""

    __tablename__ = "system_constraint_params"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    max_shifts_per_driver_day: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    high_availability_threshold_days: Mapped[int] = mapped_column(Integer, nullable=False, default=6)
    target_band_min: Mapped[int] = mapped_column(Integer, nullable=False, default=7)
    target_band_max: Mapped[int] = mapped_column(Integer, nullable=False, default=9)
    fair_share_target_avg: Mapped[int] = mapped_column(Integer, nullable=False, default=8)
    total_driver_headcount: Mapped[int] = mapped_column(Integer, nullable=False, default=18)
    morning_drivers_headcount: Mapped[int] = mapped_column(Integer, nullable=False, default=9)
    afternoon_drivers_headcount: Mapped[int] = mapped_column(Integer, nullable=False, default=9)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    def to_domain(self) -> SystemConstraintParams:
        return SystemConstraintParams(
            max_shifts_per_driver_day=self.max_shifts_per_driver_day,
            high_availability_threshold_days=self.high_availability_threshold_days,
            target_band_min=self.target_band_min,
            target_band_max=self.target_band_max,
            fair_share_target_avg=self.fair_share_target_avg,
            total_driver_headcount=self.total_driver_headcount,
            morning_drivers_headcount=self.morning_drivers_headcount,
            afternoon_drivers_headcount=self.afternoon_drivers_headcount,
        )

    @classmethod
    def from_domain(cls, params: SystemConstraintParams, row_id: int = 1) -> "SystemConstraintParamsORM":
        return cls(
            id=row_id,
            max_shifts_per_driver_day=params.max_shifts_per_driver_day,
            high_availability_threshold_days=params.high_availability_threshold_days,
            target_band_min=params.target_band_min,
            target_band_max=params.target_band_max,
            fair_share_target_avg=params.fair_share_target_avg,
            total_driver_headcount=params.total_driver_headcount,
            morning_drivers_headcount=params.morning_drivers_headcount,
            afternoon_drivers_headcount=params.afternoon_drivers_headcount,
        )


# ------------------------------------------------------------------------------
# 2.2 SolverConfig -> `solver_configs`
# ------------------------------------------------------------------------------
class SolverConfigORM(Base):
    """Relational mapping for `SolverConfig` (OR-Tools CP-SAT execution & penalty weights)."""

    __tablename__ = "solver_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    time_limit_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=15.0)
    num_search_workers: Mapped[int] = mapped_column(Integer, nullable=False, default=8)
    enforce_exact_weekly_targets: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    strict_shift_type: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    freeze_before_day_idx: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    preserve_existing_schedule: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    weight_2wk_variance: Mapped[int] = mapped_column(Integer, nullable=False, default=1200)
    weight_weekly_split_variance: Mapped[int] = mapped_column(Integer, nullable=False, default=250)
    weight_priority_boost_bonus: Mapped[int] = mapped_column(Integer, nullable=False, default=600)
    weight_30d_equity_bonus: Mapped[int] = mapped_column(Integer, nullable=False, default=350)
    weight_preferred_vehicle: Mapped[int] = mapped_column(Integer, nullable=False, default=12000)
    weight_vehicle_consistency: Mapped[int] = mapped_column(Integer, nullable=False, default=400)
    weight_consecutive_days: Mapped[int] = mapped_column(Integer, nullable=False, default=40)
    weight_reference_similarity: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    weight_day_work_change: Mapped[int] = mapped_column(Integer, nullable=False, default=450)
    weight_unaffected_vehicle_change: Mapped[int] = mapped_column(Integer, nullable=False, default=1400)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    def to_domain(self) -> SolverConfig:
        return SolverConfig(
            time_limit_seconds=float(self.time_limit_seconds),
            num_search_workers=int(self.num_search_workers),
            enforce_exact_weekly_targets=bool(self.enforce_exact_weekly_targets),
            strict_shift_type=bool(self.strict_shift_type),
            freeze_before_day_idx=int(self.freeze_before_day_idx),
            preserve_existing_schedule=bool(self.preserve_existing_schedule),
            weight_2wk_variance=int(self.weight_2wk_variance),
            weight_weekly_split_variance=int(self.weight_weekly_split_variance),
            weight_priority_boost_bonus=int(self.weight_priority_boost_bonus),
            weight_30d_equity_bonus=int(self.weight_30d_equity_bonus),
            weight_preferred_vehicle=int(self.weight_preferred_vehicle),
            weight_vehicle_consistency=int(self.weight_vehicle_consistency),
            weight_consecutive_days=int(self.weight_consecutive_days),
            weight_reference_similarity=int(self.weight_reference_similarity),
            weight_day_work_change=int(self.weight_day_work_change),
            weight_unaffected_vehicle_change=int(self.weight_unaffected_vehicle_change),
        )

    @classmethod
    def from_domain(cls, cfg: SolverConfig, row_id: int = 1) -> "SolverConfigORM":
        return cls(
            id=row_id,
            time_limit_seconds=float(cfg.time_limit_seconds),
            num_search_workers=int(cfg.num_search_workers),
            enforce_exact_weekly_targets=bool(cfg.enforce_exact_weekly_targets),
            strict_shift_type=bool(cfg.strict_shift_type),
            freeze_before_day_idx=int(cfg.freeze_before_day_idx),
            preserve_existing_schedule=bool(cfg.preserve_existing_schedule),
            weight_2wk_variance=int(cfg.weight_2wk_variance),
            weight_weekly_split_variance=int(cfg.weight_weekly_split_variance),
            weight_priority_boost_bonus=int(cfg.weight_priority_boost_bonus),
            weight_30d_equity_bonus=int(cfg.weight_30d_equity_bonus),
            weight_preferred_vehicle=int(cfg.weight_preferred_vehicle),
            weight_vehicle_consistency=int(cfg.weight_vehicle_consistency),
            weight_consecutive_days=int(cfg.weight_consecutive_days),
            weight_reference_similarity=int(cfg.weight_reference_similarity),
            weight_day_work_change=int(cfg.weight_day_work_change),
            weight_unaffected_vehicle_change=int(cfg.weight_unaffected_vehicle_change),
        )


# ------------------------------------------------------------------------------
# 2.3 CycleDateConfig -> `cycle_date_configs`
# ------------------------------------------------------------------------------
class CycleDateConfigORM(Base):
    """Relational mapping for `CycleDateConfig` (Section 3: Modular Cycle Date Engine)."""

    __tablename__ = "cycle_date_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    week1_start: Mapped[date] = mapped_column(Date, nullable=False, default=date(2026, 10, 25))
    cycle_length_days: Mapped[int] = mapped_column(Integer, nullable=False, default=14)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    def to_domain(self) -> CycleDateConfig:
        return CycleDateConfig(
            week1_start=self.week1_start,
            cycle_length_days=int(self.cycle_length_days),
        )

    @classmethod
    def from_domain(cls, cd: CycleDateConfig, row_id: int = 1) -> "CycleDateConfigORM":
        return cls(
            id=row_id,
            week1_start=cd.week1_start,
            cycle_length_days=int(cd.cycle_length_days),
        )


# ------------------------------------------------------------------------------
# 2.4 VehicleSpec -> `vehicle_specs` + Junction Table `vehicle_grounded_days`
# ------------------------------------------------------------------------------
class VehicleGroundedDayORM(Base):
    """
    Junction/child table mapping a vehicle (`vehicle_id`) to its mid-cycle grounding
    cutoff (`grounded_from_day_idx`).
    """

    __tablename__ = "vehicle_grounded_days"
    __table_args__ = (
        CheckConstraint("grounded_from_day_idx >= 0", name="ck_vehicle_grounded_day_idx_non_neg"),
    )

    vehicle_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("vehicle_specs.vehicle_id", ondelete="CASCADE"),
        primary_key=True,
    )
    grounded_from_day_idx: Mapped[int] = mapped_column(Integer, nullable=False)

    vehicle: Mapped["VehicleSpecORM"] = relationship(
        "VehicleSpecORM",
        back_populates="grounding_record",
    )


class VehicleSpecORM(Base):
    """Relational mapping for `VehicleSpec` (Section 1: Active Fleet & Shift Capacity Engine)."""

    __tablename__ = "vehicle_specs"
    __table_args__ = (
        CheckConstraint("status IN ('Active', 'Grounded')", name="ck_vehicle_specs_status"),
        CheckConstraint("shifts_per_day >= 1", name="ck_vehicle_specs_shifts_per_day"),
    )

    vehicle_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="Active")
    shifts_per_day: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    grounding_record: Mapped[Optional[VehicleGroundedDayORM]] = relationship(
        "VehicleGroundedDayORM",
        back_populates="vehicle",
        uselist=False,
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    @property
    def grounded_from_day_idx(self) -> Optional[int]:
        return (
            self.grounding_record.grounded_from_day_idx
            if self.grounding_record is not None
            else None
        )

    @grounded_from_day_idx.setter
    def grounded_from_day_idx(self, value: Optional[int]) -> None:
        if value is None:
            self.grounding_record = None
        elif self.grounding_record is not None:
            self.grounding_record.grounded_from_day_idx = int(value)
        else:
            self.grounding_record = VehicleGroundedDayORM(
                vehicle_id=self.vehicle_id,
                grounded_from_day_idx=int(value),
            )

    def to_domain(self) -> VehicleSpec:
        return VehicleSpec(
            vehicle_id=self.vehicle_id,
            status=self.status,
            shifts_per_day=int(self.shifts_per_day),
            grounded_from_day_idx=self.grounded_from_day_idx,
        )

    @classmethod
    def from_domain(cls, spec: VehicleSpec, display_order: int = 0) -> "VehicleSpecORM":
        obj = cls(
            vehicle_id=spec.vehicle_id,
            status=spec.status,
            shifts_per_day=int(spec.shifts_per_day),
            display_order=display_order,
        )
        if spec.grounded_from_day_idx is not None:
            obj.grounding_record = VehicleGroundedDayORM(
                vehicle_id=spec.vehicle_id,
                grounded_from_day_idx=int(spec.grounded_from_day_idx),
            )
        return obj


# ------------------------------------------------------------------------------
# 2.5 DriverProfile -> `driver_profiles` + 3 Junction Tables:
#     - `driver_available_weekdays`
#     - `driver_unavailable_days`
#     - `driver_preferred_vehicles`
# ------------------------------------------------------------------------------
class DriverAvailableWeekdayORM(Base):
    """Junction table for `DriverProfile.available_weekdays` (0=Sun .. 6=Sat)."""

    __tablename__ = "driver_available_weekdays"
    __table_args__ = (
        CheckConstraint("weekday_idx >= 0 AND weekday_idx <= 6", name="ck_driver_avail_weekday_range"),
    )

    driver_name: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("driver_profiles.name", ondelete="CASCADE"),
        primary_key=True,
    )
    weekday_idx: Mapped[int] = mapped_column(Integer, primary_key=True)

    driver: Mapped["DriverProfileORM"] = relationship(
        "DriverProfileORM",
        back_populates="available_weekday_rows",
    )


class DriverUnavailableDayORM(Base):
    """Junction table for `DriverProfile.unavailable_days` (cycle day indices 0..13+)."""

    __tablename__ = "driver_unavailable_days"
    __table_args__ = (
        CheckConstraint("day_idx >= 0", name="ck_driver_unavail_day_non_neg"),
    )

    driver_name: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("driver_profiles.name", ondelete="CASCADE"),
        primary_key=True,
    )
    day_idx: Mapped[int] = mapped_column(Integer, primary_key=True)

    driver: Mapped["DriverProfileORM"] = relationship(
        "DriverProfileORM",
        back_populates="unavailable_day_rows",
    )


class DriverPreferredVehicleORM(Base):
    """
    Junction table for `DriverProfile.preferred_vehicles` preserving exact rank order
    (`preference_rank` 0, 1, 2, ...).
    """

    __tablename__ = "driver_preferred_vehicles"
    __table_args__ = (
        UniqueConstraint("driver_name", "preference_rank", name="uq_driver_pref_vehicle_rank"),
    )

    driver_name: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("driver_profiles.name", ondelete="CASCADE"),
        primary_key=True,
    )
    vehicle_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("vehicle_specs.vehicle_id", ondelete="CASCADE"),
        primary_key=True,
    )
    preference_rank: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    driver: Mapped["DriverProfileORM"] = relationship(
        "DriverProfileORM",
        back_populates="preferred_vehicle_rows",
    )


class DriverProfileORM(Base):
    """Relational mapping for `DriverProfile` (Section 4: Driver Roster & Priority Shift Allocator)."""

    __tablename__ = "driver_profiles"
    __table_args__ = (
        CheckConstraint("shift_type IN ('Morning', 'Afternoon')", name="ck_driver_shift_type"),
        CheckConstraint("status IN ('Active', 'Inactive')", name="ck_driver_status"),
    )

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    shift_type: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="Active")
    avail_days_per_wk: Mapped[int] = mapped_column(Integer, nullable=False, default=7)
    min_wkly: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    max_wkly: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    target_2wk: Mapped[int] = mapped_column(Integer, nullable=False, default=8)
    target_w1: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    target_w2: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    require_consecutive_days: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    min_weekend_days_off: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_consecutive_days: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    priority_boost: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    previous_cycle_shifts: Mapped[int] = mapped_column(Integer, nullable=False, default=8)
    last_30_days_shifts: Mapped[int] = mapped_column(Integer, nullable=False, default=16)
    custom_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    roster_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    available_weekday_rows: Mapped[List[DriverAvailableWeekdayORM]] = relationship(
        "DriverAvailableWeekdayORM",
        back_populates="driver",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="DriverAvailableWeekdayORM.weekday_idx",
    )
    unavailable_day_rows: Mapped[List[DriverUnavailableDayORM]] = relationship(
        "DriverUnavailableDayORM",
        back_populates="driver",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="DriverUnavailableDayORM.day_idx",
    )
    preferred_vehicle_rows: Mapped[List[DriverPreferredVehicleORM]] = relationship(
        "DriverPreferredVehicleORM",
        back_populates="driver",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="DriverPreferredVehicleORM.preference_rank",
    )

    def to_domain(self) -> DriverProfile:
        avail_weekdays = sorted(r.weekday_idx for r in self.available_weekday_rows)
        unavail_days = sorted(r.day_idx for r in self.unavailable_day_rows)
        pref_vehicles = [
            r.vehicle_id
            for r in sorted(self.preferred_vehicle_rows, key=lambda x: x.preference_rank)
        ]
        return DriverProfile(
            name=self.name,
            shift_type=self.shift_type,
            status=self.status,
            avail_days_per_wk=len(avail_weekdays) if avail_weekdays else int(self.avail_days_per_wk),
            min_wkly=int(self.min_wkly),
            max_wkly=int(self.max_wkly),
            target_2wk=int(self.target_2wk),
            target_w1=int(self.target_w1),
            target_w2=int(self.target_w2),
            preferred_vehicles=pref_vehicles,
            available_weekdays=avail_weekdays,
            unavailable_days=unavail_days,
            require_consecutive_days=bool(self.require_consecutive_days),
            min_weekend_days_off=int(self.min_weekend_days_off),
            max_consecutive_days=int(self.max_consecutive_days),
            priority_boost=bool(self.priority_boost),
            previous_cycle_shifts=int(self.previous_cycle_shifts),
            last_30_days_shifts=int(self.last_30_days_shifts),
            custom_notes=self.custom_notes or "",
        )

    @classmethod
    def from_domain(
        cls,
        prof: DriverProfile,
        roster_order: int = 0,
        valid_vehicle_ids: Optional[set[str]] = None,
    ) -> "DriverProfileORM":
        unique_weekdays = sorted({int(w) for w in prof.available_weekdays if 0 <= int(w) <= 6})
        unique_unavail = sorted({int(d) for d in prof.unavailable_days if int(d) >= 0})

        seen_vehs: set[str] = set()
        ordered_prefs: List[str] = []
        for v_id in prof.preferred_vehicles:
            if valid_vehicle_ids is not None and v_id not in valid_vehicle_ids:
                continue
            if v_id not in seen_vehs:
                seen_vehs.add(v_id)
                ordered_prefs.append(v_id)

        return cls(
            name=prof.name,
            shift_type=prof.shift_type,
            status=prof.status,
            avail_days_per_wk=len(unique_weekdays),
            min_wkly=int(prof.min_wkly),
            max_wkly=int(prof.max_wkly),
            target_2wk=int(prof.target_2wk),
            target_w1=int(prof.target_w1),
            target_w2=int(prof.target_w2),
            require_consecutive_days=bool(prof.require_consecutive_days),
            min_weekend_days_off=int(prof.min_weekend_days_off),
            max_consecutive_days=int(prof.max_consecutive_days),
            priority_boost=bool(prof.priority_boost),
            previous_cycle_shifts=int(prof.previous_cycle_shifts),
            last_30_days_shifts=int(prof.last_30_days_shifts),
            custom_notes=prof.custom_notes or "",
            roster_order=roster_order,
            available_weekday_rows=[
                DriverAvailableWeekdayORM(driver_name=prof.name, weekday_idx=w)
                for w in unique_weekdays
            ],
            unavailable_day_rows=[
                DriverUnavailableDayORM(driver_name=prof.name, day_idx=d)
                for d in unique_unavail
            ],
            preferred_vehicle_rows=[
                DriverPreferredVehicleORM(
                    driver_name=prof.name,
                    vehicle_id=v_id,
                    preference_rank=rank,
                )
                for rank, v_id in enumerate(ordered_prefs)
            ],
        )


# ------------------------------------------------------------------------------
# 2.6 AssignmentRecord -> `assignment_records` + `active_schedule_metadata`
# ------------------------------------------------------------------------------
class AssignmentRecordORM(Base):
    """Relational mapping for `AssignmentRecord` (active 2-week schedule assignments)."""

    __tablename__ = "assignment_records"
    __table_args__ = (
        UniqueConstraint("day_idx", "vehicle", "shift", name="uq_assignment_day_vehicle_shift"),
        Index("ix_assignment_records_driver_day", "driver", "day_idx"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day_idx: Mapped[int] = mapped_column(Integer, nullable=False)
    week_num: Mapped[int] = mapped_column(Integer, nullable=False)
    day_label: Mapped[str] = mapped_column(String(32), nullable=False)
    calendar_date: Mapped[str] = mapped_column(String(16), nullable=False)
    vehicle: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("vehicle_specs.vehicle_id", ondelete="CASCADE"),
        nullable=False,
    )
    shift: Mapped[str] = mapped_column(String(16), nullable=False)
    driver: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("driver_profiles.name", ondelete="CASCADE"),
        nullable=False,
    )

    def to_domain(self) -> AssignmentRecord:
        return AssignmentRecord(
            day_idx=int(self.day_idx),
            week_num=int(self.week_num),
            day_label=self.day_label,
            calendar_date=self.calendar_date,
            vehicle=self.vehicle,
            shift=self.shift,
            driver=self.driver,
        )

    @classmethod
    def from_domain(cls, rec: AssignmentRecord) -> "AssignmentRecordORM":
        return cls(
            day_idx=int(rec.day_idx),
            week_num=int(rec.week_num),
            day_label=rec.day_label,
            calendar_date=rec.calendar_date,
            vehicle=rec.vehicle,
            shift=rec.shift,
            driver=rec.driver,
        )


class ActiveScheduleMetadataORM(Base):
    """
    Stores solver status, objective metrics, and full grid/driver lookup state
    (including non-assignment cells like `GROUNDED`, `OPEN (Unfilled)`, or `Called out`)
    for the active `ScheduleResult`.
    """

    __tablename__ = "active_schedule_metadata"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    status: Mapped[str] = mapped_column(String(128), nullable=False, default="OPTIMAL")
    objective_value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    solve_time_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    grid_lookup_serialized: Mapped[Dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    driver_lookup_serialized: Mapped[Dict[str, List[str]]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    saved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


# ------------------------------------------------------------------------------
# 2.7 HistoricalCycleRecord -> `historical_cycle_records` + child tables
# ------------------------------------------------------------------------------
class HistoricalDriverStatORM(Base):
    """Normalized per-driver shift counts and targets for a `HistoricalCycleRecord`."""

    __tablename__ = "historical_driver_stats"

    record_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("historical_cycle_records.record_id", ondelete="CASCADE"),
        primary_key=True,
    )
    driver_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    shifts_worked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    target_shifts: Mapped[int] = mapped_column(Integer, nullable=False, default=8)

    cycle_record: Mapped["HistoricalCycleRecordORM"] = relationship(
        "HistoricalCycleRecordORM",
        back_populates="driver_stat_rows",
    )


class HistoricalGridCellORM(Base):
    """Normalized `(day_idx, vehicle_id, shift) -> assigned_value` cell for a `HistoricalCycleRecord`."""

    __tablename__ = "historical_grid_cells"

    record_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("historical_cycle_records.record_id", ondelete="CASCADE"),
        primary_key=True,
    )
    day_idx: Mapped[int] = mapped_column(Integer, primary_key=True)
    vehicle_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    shift: Mapped[str] = mapped_column(String(16), primary_key=True)
    assigned_value: Mapped[str] = mapped_column(String(64), nullable=False)

    cycle_record: Mapped["HistoricalCycleRecordORM"] = relationship(
        "HistoricalCycleRecordORM",
        back_populates="grid_cell_rows",
    )


class HistoricalCycleRecordORM(Base):
    """
    Relational mapping for `HistoricalCycleRecord` (replaces `history/schedule_archive.json`).
    Stores both normalized child rows (`historical_driver_stats`, `historical_grid_cells`)
    and indexed `JSONB` snapshots for fast single-query hydration.
    """

    __tablename__ = "historical_cycle_records"
    __table_args__ = (
        Index("ix_historical_cycle_records_cycle_label", "cycle_label"),
        Index("ix_historical_cycle_records_saved_at", "saved_at"),
    )

    record_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    cycle_label: Mapped[str] = mapped_column(String(255), nullable=False)
    saved_at: Mapped[str] = mapped_column(String(64), nullable=False)
    driver_shift_counts: Mapped[Dict[str, int]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    driver_targets: Mapped[Dict[str, int]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    grid_lookup_serialized: Mapped[Dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")

    driver_stat_rows: Mapped[List[HistoricalDriverStatORM]] = relationship(
        "HistoricalDriverStatORM",
        back_populates="cycle_record",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    grid_cell_rows: Mapped[List[HistoricalGridCellORM]] = relationship(
        "HistoricalGridCellORM",
        back_populates="cycle_record",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    def to_domain(self) -> HistoricalCycleRecord:
        shift_counts = (
            {r.driver_name: int(r.shifts_worked) for r in self.driver_stat_rows}
            if self.driver_stat_rows
            else {k: int(v) for k, v in (self.driver_shift_counts or {}).items()}
        )
        targets = (
            {r.driver_name: int(r.target_shifts) for r in self.driver_stat_rows}
            if self.driver_stat_rows
            else {k: int(v) for k, v in (self.driver_targets or {}).items()}
        )
        grid_serialized = (
            {
                f"{c.day_idx}|{c.vehicle_id}|{c.shift}": c.assigned_value
                for c in self.grid_cell_rows
            }
            if self.grid_cell_rows
            else dict(self.grid_lookup_serialized or {})
        )
        return HistoricalCycleRecord(
            record_id=self.record_id,
            cycle_label=self.cycle_label,
            saved_at=self.saved_at,
            driver_shift_counts=shift_counts,
            driver_targets=targets,
            grid_lookup_serialized=grid_serialized,
            notes=self.notes or "",
        )

    @classmethod
    def from_domain(cls, rec: HistoricalCycleRecord) -> "HistoricalCycleRecordORM":
        all_drivers = sorted(
            set(rec.driver_shift_counts.keys()) | set(rec.driver_targets.keys())
        )
        stat_rows = [
            HistoricalDriverStatORM(
                record_id=rec.record_id,
                driver_name=drv,
                shifts_worked=int(rec.driver_shift_counts.get(drv, 0)),
                target_shifts=int(rec.driver_targets.get(drv, 8)),
            )
            for drv in all_drivers
        ]

        cell_rows: List[HistoricalGridCellORM] = []
        for k_str, val in (rec.grid_lookup_serialized or {}).items():
            parts = k_str.split("|")
            if len(parts) == 3 and parts[0].strip().lstrip("-").isdigit():
                cell_rows.append(
                    HistoricalGridCellORM(
                        record_id=rec.record_id,
                        day_idx=int(parts[0]),
                        vehicle_id=parts[1],
                        shift=parts[2],
                        assigned_value=str(val),
                    )
                )

        return cls(
            record_id=rec.record_id,
            cycle_label=rec.cycle_label,
            saved_at=rec.saved_at,
            driver_shift_counts=dict(rec.driver_shift_counts),
            driver_targets=dict(rec.driver_targets),
            grid_lookup_serialized=dict(rec.grid_lookup_serialized),
            notes=rec.notes or "",
            driver_stat_rows=stat_rows,
            grid_cell_rows=cell_rows,
        )


# ------------------------------------------------------------------------------
# 2.8 SwapRequest -> `swap_requests` (replaces Google Sheet "Shift Swap Log")
# ------------------------------------------------------------------------------
class SwapRequest(Base):
    """
    Relational mapping for the Driver Portal's `Shift Swap Log` (replaces Google Apps Script
    `Code.gs` and `Index.html` local/sheet storage).
    Maps `id`, `submittedAt`, `weekOf`, `driver1`, `driver2`, `driver1DayIdx`, `driver1Shift`,
    `driver2DayIdx`, `driver2Shift`, `notes`, and `status`, plus vehicle and day-label context
    used by `applySwapToSchedule`.
    """

    __tablename__ = "swap_requests"
    __table_args__ = (
        CheckConstraint(
            "status IN ('Pending', 'Approved', 'Declined')",
            name="ck_swap_requests_status",
        ),
        CheckConstraint(
            "open_shift_request_mode IN ('pickup', 'swap', 'giveaway')",
            name="ck_swap_requests_open_mode",
        ),
        Index("ix_swap_requests_status_submitted", "status", "submitted_at"),
        Index("ix_swap_requests_week_of", "week_of"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    submittedAt: Mapped[str] = mapped_column(
        "submitted_at",
        String(32),
        nullable=False,
        default=lambda: date.today().isoformat(),
    )
    weekOf: Mapped[str] = mapped_column("week_of", String(32), nullable=False, default="")
    driver1: Mapped[str] = mapped_column(String(64), nullable=False)
    driver2: Mapped[str] = mapped_column(String(64), nullable=False)
    driver1DayIdx: Mapped[Optional[int]] = mapped_column(
        "driver1_day_idx", Integer, nullable=True
    )
    driver1Day: Mapped[str] = mapped_column(
        "driver1_day", String(64), nullable=False, default=""
    )
    driver1Shift: Mapped[str] = mapped_column(
        "driver1_shift", String(64), nullable=False, default=""
    )
    driver1Vehicle: Mapped[str] = mapped_column(
        "driver1_vehicle", String(16), nullable=False, default=""
    )
    driver2DayIdx: Mapped[Optional[int]] = mapped_column(
        "driver2_day_idx", Integer, nullable=True
    )
    driver2Day: Mapped[str] = mapped_column(
        "driver2_day", String(64), nullable=False, default=""
    )
    driver2Shift: Mapped[str] = mapped_column(
        "driver2_shift", String(64), nullable=False, default=""
    )
    driver2Vehicle: Mapped[str] = mapped_column(
        "driver2_vehicle", String(16), nullable=False, default=""
    )
    openShiftRequestMode: Mapped[str] = mapped_column(
        "open_shift_request_mode", String(16), nullable=False, default="swap"
    )
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Pending")
    updatedAt: Mapped[datetime] = mapped_column(
        "updated_at",
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    submitted_at = synonym("submittedAt")
    week_of = synonym("weekOf")
    updated_at = synonym("updatedAt")

    def to_dict(self) -> Dict[str, Any]:
        """Serializes the `SwapRequest` to the exact JSON payload expected by `Index.html`."""
        notes_up = (self.notes or "").upper()
        is_giveaway = (
            self.openShiftRequestMode == "giveaway"
            or "[GIVEAWAY]" in notes_up
            or "SHIFT GIVEAWAY:" in notes_up
        )
        return {
            "id": self.id,
            "submittedAt": self.submittedAt,
            "weekOf": self.weekOf,
            "driver1": self.driver1,
            "driver1Day": self.driver1Day,
            "driver1DayIdx": self.driver1DayIdx,
            "driver1Shift": self.driver1Shift,
            "driver1Vehicle": self.driver1Vehicle,
            "driver2": self.driver2,
            "driver2Day": self.driver2Day,
            "driver2DayIdx": self.driver2DayIdx,
            "driver2Shift": self.driver2Shift,
            "driver2Vehicle": self.driver2Vehicle,
            "openShiftRequestMode": "giveaway" if is_giveaway else self.openShiftRequestMode,
            "notes": self.notes or "",
            "status": self.status,
        }


# Alias for naming consistency with other ORM models
SwapRequestORM = SwapRequest
# ------------------------------------------------------------------------------
# 2.9 CallOutRecordORM -> `call_out_records` (Persistent 60-Day Call-Out Ledger)
# ------------------------------------------------------------------------------
class CallOutRecordORM(Base):
    """
    Stores shift call-out incidents tied to `(calendar_date, driver, vehicle, shift)`.
    Preserves the original driver's scheduled shift and call-out attribution even if the
    vehicle slot is vacated to `OPEN (Unfilled)` and subsequently covered by another driver.
    """

    __tablename__ = "call_out_records"
    __table_args__ = (
        UniqueConstraint(
            "calendar_date",
            "driver",
            "vehicle",
            "shift",
            name="uq_callout_date_driver_veh_shift",
        ),
        Index("ix_call_out_records_date_driver", "calendar_date", "driver"),
        Index("ix_call_out_records_week_of", "week_of"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    week_of: Mapped[str] = mapped_column(String(32), nullable=False)
    day_idx: Mapped[int] = mapped_column(Integer, nullable=False)
    day_label: Mapped[str] = mapped_column(String(32), nullable=False)
    calendar_date: Mapped[str] = mapped_column(String(16), nullable=False)
    vehicle: Mapped[str] = mapped_column(String(16), nullable=False)
    shift: Mapped[str] = mapped_column(String(32), nullable=False)
    driver: Mapped[str] = mapped_column(String(64), nullable=False)
    vacated_to_open: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": int(self.id),
            "weekOf": self.week_of,
            "dayIdx": int(self.day_idx),
            "dayLabel": self.day_label,
            "calendarDate": self.calendar_date,
            "vehicle": self.vehicle,
            "shift": self.shift,
            "driver": self.driver,
            "vacatedToOpen": bool(self.vacated_to_open),
            "notes": self.notes or "",
            "createdAt": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }
# ------------------------------------------------------------------------------
# 2.10 TardinessRecordORM -> `tardiness_records` (Internal 60-Day Tardiness Ledger)
# ------------------------------------------------------------------------------
class TardinessRecordORM(Base):
    """
    Stores internal driver tardiness incidents tied to `(calendar_date, driver, vehicle, shift)`.
    Does not mutate schedule grids or assignment records; strictly used for manager 60-day statistics.
    """

    __tablename__ = "tardiness_records"
    __table_args__ = (
        UniqueConstraint(
            "calendar_date",
            "driver",
            "vehicle",
            "shift",
            name="uq_tardiness_date_driver_veh_shift",
        ),
        Index("ix_tardiness_records_date_driver", "calendar_date", "driver"),
        Index("ix_tardiness_records_week_of", "week_of"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    week_of: Mapped[str] = mapped_column(String(32), nullable=False)
    day_idx: Mapped[int] = mapped_column(Integer, nullable=False)
    day_label: Mapped[str] = mapped_column(String(32), nullable=False)
    calendar_date: Mapped[str] = mapped_column(String(16), nullable=False)
    vehicle: Mapped[str] = mapped_column(String(16), nullable=False)
    shift: Mapped[str] = mapped_column(String(32), nullable=False)
    driver: Mapped[str] = mapped_column(String(64), nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": int(self.id),
            "weekOf": self.week_of,
            "dayIdx": int(self.day_idx),
            "dayLabel": self.day_label,
            "calendarDate": self.calendar_date,
            "vehicle": self.vehicle,
            "shift": self.shift,
            "driver": self.driver,
            "notes": self.notes or "",
            "createdAt": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }
# ==============================================================================
# 3. SCHEMA INITIALIZATION HELPER
# ==============================================================================

_db_initialized: bool = False
_init_db_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


async def init_db(target_engine: Optional[AsyncEngine] = None) -> None:
    """Creates all relational tables and junction tables in PostgreSQL if they do not exist."""
    global _db_initialized
    is_default_engine = target_engine is None or target_engine is engine
    if is_default_engine and _db_initialized:
        return

    active_engine = target_engine or engine
    if is_default_engine:
        loop = asyncio.get_running_loop()
        lock = _init_db_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _init_db_locks[loop] = lock
        async with lock:
            if _db_initialized:
                return
            async with active_engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            _db_initialized = True
    else:
        async with active_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

# --- Merged via refactoring_blueprint.txt ---
PRIMARY_ACTIVE_META_ID: int = 1

DRAFT_SANDBOX_META_ID: int = 2

STACKED_BLOCKS_META_ID: int = 3

ARCHIVE_SNAPSHOT_META_ID: int = 4
ARCHIVE_SNAPSHOTS_META_ID: int = 4

EMAIL_SETTINGS_META_ID: int = 5

PAYLOAD_JSON_KEY: str = "__payload_json__"
