"""Asynchronous SQLAlchemy 2.0 ORM Schema & Neon Serverless PostgreSQL Engine Configuration."""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import logging
import os
import ssl
import threading
import weakref
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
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

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(dotenv_path=_REPO_ROOT / ".env", override=False)

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
DEFAULT_RUN_ASYNC_TIMEOUT_SECONDS: float = 45.0


def _pacific_today_iso() -> str:
    """Returns today's operational calendar date in America/Los_Angeles as ISO-8601."""
    return datetime.now(PACIFIC_TZ).date().isoformat()


class DatabaseConfigurationError(RuntimeError):
    """Raised when no valid PostgreSQL database URL is configured."""


# ==============================================================================
# 1. NEON SERVERLESS POSTGRESQL CONNECTION & ENGINE SETUP
# ==============================================================================


_VALID_SSL_MODES: frozenset[str] = frozenset(
    {"verify-full", "verify-ca", "require", "prefer", "allow", "disable"}
)
_TRUTHY_SSL_MODES: frozenset[str] = frozenset({"true", "1", "yes"})


def _normalize_ssl_mode(raw_value: str) -> str:
    """Normalizes PostgreSQL `ssl`/`sslmode` values and fails closed on unrecognized modes."""
    cleaned = raw_value.strip().lower().replace("_", "-")
    if cleaned in _TRUTHY_SSL_MODES:
        return "require"
    if cleaned in _VALID_SSL_MODES:
        return cleaned
    raise DatabaseConfigurationError(
        f"Unrecognized PostgreSQL ssl/sslmode value {raw_value!r}. "
        "Expected one of: verify-full, verify-ca, require, prefer, allow, disable."
    )


def normalize_database_url(raw_url: str) -> str:
    """Normalizes a PostgreSQL URL for `postgresql+asyncpg` while preserving strict TLS modes."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise DatabaseConfigurationError("Database URL cannot be empty.")

    if not cleaned.startswith(
        ("postgres://", "postgresql://", "postgresql+asyncpg://")
    ):
        return cleaned

    if cleaned.startswith("postgres://"):
        cleaned = cleaned.replace("postgres://", "postgresql+asyncpg://", 1)
    elif cleaned.startswith("postgresql://") and "+asyncpg" not in cleaned:
        cleaned = cleaned.replace("postgresql://", "postgresql+asyncpg://", 1)

    parts = urlsplit(cleaned)
    query_params = dict(parse_qsl(parts.query, keep_blank_values=True))
    if "sslmode" in query_params:
        normalized_sslmode = _normalize_ssl_mode(query_params.pop("sslmode"))
        if "ssl" in query_params:
            query_params["ssl"] = _normalize_ssl_mode(query_params["ssl"])
        else:
            query_params["ssl"] = normalized_sslmode
    elif "ssl" in query_params:
        query_params["ssl"] = _normalize_ssl_mode(query_params["ssl"])
    # asyncpg does not accept libpq's channel_binding parameter
    query_params.pop("channel_binding", None)

    normalized_query = urlencode(query_params)
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, normalized_query, parts.fragment)
    )


def build_asyncpg_connect_args(database_url: str) -> tuple[str, dict[str, Any]]:
    """
    Returns `(clean_url, connect_args)` for `create_async_engine`.
    Preserves `ssl.create_default_context()` verification for Neon `verify-full`/`verify-ca`
    instead of downgrading TLS to unverified `ssl=require`, and fails closed on unknown modes.
    """
    if not database_url.startswith(
        ("postgres://", "postgresql://", "postgresql+asyncpg://")
    ):
        return database_url, {}

    normalized = normalize_database_url(database_url)
    parts = urlsplit(normalized)
    query_params = dict(parse_qsl(parts.query, keep_blank_values=True))
    raw_ssl = query_params.pop("ssl", None)
    ssl_mode = _normalize_ssl_mode(raw_ssl) if raw_ssl is not None else None

    connect_args: dict[str, Any] = {
        "statement_cache_size": 0,
        "command_timeout": 30,
    }
    if ssl_mode in ("verify-full", "verify-ca"):
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.verify_mode = ssl.CERT_REQUIRED
        ssl_ctx.check_hostname = ssl_mode == "verify-full"
        connect_args["ssl"] = ssl_ctx
    elif ssl_mode in ("require", "prefer", "allow", "disable"):
        connect_args["ssl"] = ssl_mode

    clean_url = urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            parts.path,
            urlencode(query_params),
            parts.fragment,
        )
    )
    return clean_url, connect_args


def _resolve_neon_database_url() -> str:
    """
    Resolves the Neon PostgreSQL connection string from environment variables or
    Streamlit secrets and normalizes it for SQLAlchemy's `postgresql+asyncpg` driver.
    Fails loudly if no connection URL is configured.
    """
    # Prioritize an explicit local development override ahead of DATABASE_URL
    raw_url = (
        os.getenv("LOCAL_DEV_DATABASE_URL", "").strip()
        or os.getenv("DATABASE_URL", "").strip()
        or os.getenv("NEON_DATABASE_URL", "").strip()
    )
    if not raw_url:
        try:
            import streamlit as st

            if "LOCAL_DEV_DATABASE_URL" in st.secrets:
                raw_url = str(st.secrets["LOCAL_DEV_DATABASE_URL"]).strip()
            elif "DATABASE_URL" in st.secrets:
                raw_url = str(st.secrets["DATABASE_URL"]).strip()
            elif "neon" in st.secrets and "url" in st.secrets["neon"]:
                raw_url = str(st.secrets["neon"]["url"]).strip()
        except (
            ImportError,
            KeyError,
            FileNotFoundError,
            AttributeError,
            RuntimeError,
        ) as exc:
            logger.debug(
                "Streamlit secrets unavailable while resolving database URL: %s", exc
            )

    if not raw_url:
        raise DatabaseConfigurationError(
            "Database URL is not configured. Set LOCAL_DEV_DATABASE_URL or DATABASE_URL "
            "in .env, environment variables, or .streamlit/secrets.toml."
        )

    return normalize_database_url(raw_url)


def get_database_url() -> str:
    """Returns the resolved and normalized database URL on demand."""
    return _resolve_neon_database_url()


def _use_null_pool() -> bool:
    """Returns whether Neon PgBouncer-safe NullPool is enabled (default True)."""
    return os.getenv("NEON_USE_NULL_POOL", "true").strip().lower() in (
        "1",
        "true",
        "yes",
    )


USE_NULL_POOL: bool = _use_null_pool()

_bg_loop: asyncio.AbstractEventLoop | None = None
_bg_loop_thread: threading.Thread | None = None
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
                name="fleet-hub-db-event-loop",
                daemon=True,
            )
            thread.start()
            ready_event.wait()
            _bg_loop = loop
            _bg_loop_thread = thread
        return _bg_loop


def _resolve_run_async_timeout(timeout: float | None) -> float:
    """Resolves the bounded wait timeout for `run_async()`."""
    if timeout is not None:
        if timeout <= 0:
            raise ValueError("run_async() timeout must be positive.")
        return float(timeout)
    raw_env = os.getenv("DB_RUN_ASYNC_TIMEOUT_SECONDS", "").strip()
    if raw_env:
        try:
            parsed = float(raw_env)
            if parsed > 0:
                return parsed
        except ValueError:
            logger.warning("Ignoring invalid DB_RUN_ASYNC_TIMEOUT_SECONDS=%r", raw_env)
    return DEFAULT_RUN_ASYNC_TIMEOUT_SECONDS


def run_async(coro: Any, timeout: float | None = None) -> Any:
    """
    Executes an async coroutine on the persistent background event loop thread
    via `asyncio.run_coroutine_threadsafe` with re-entrancy and timeout protection.
    """
    # Prevent self-deadlock if called from inside the background DB event loop thread
    if _bg_loop_thread is not None and threading.current_thread() is _bg_loop_thread:
        if inspect.iscoroutine(coro):
            coro.close()
        raise RuntimeError(
            "run_async() cannot be called re-entrantly from the background DB event loop; "
            "await the coroutine directly."
        )
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is not None and _bg_loop is not None and running_loop is _bg_loop:
        if inspect.iscoroutine(coro):
            coro.close()
        raise RuntimeError(
            "run_async() cannot be called re-entrantly from the background DB event loop; "
            "await the coroutine directly."
        )

    try:
        effective_timeout = _resolve_run_async_timeout(timeout)
    except ValueError:
        if inspect.iscoroutine(coro):
            coro.close()
        raise
    loop = get_background_event_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return future.result(timeout=effective_timeout)
    except concurrent.futures.TimeoutError as exc:
        future.cancel()
        raise TimeoutError(
            f"Database coroutine timed out after {effective_timeout:.1f}s."
        ) from exc


def create_neon_async_engine(database_url: str | None = None) -> AsyncEngine:
    """
    Creates an AsyncEngine tuned for Neon Serverless PostgreSQL (scale-to-zero & PgBouncer).
    - Uses `NullPool` by default (recommended for serverless / Streamlit reruns with PgBouncer)
      or `pool_pre_ping=True` with `pool_recycle=300` when connection pooling is enabled.
    - Sets `statement_cache_size=0` and preserves verified `ssl.SSLContext` for Neon TLS.
    """
    raw_url = database_url if database_url is not None else _resolve_neon_database_url()
    clean_url, connect_args = build_asyncpg_connect_args(raw_url)

    if not clean_url.startswith("postgresql"):
        return create_async_engine(clean_url, connect_args=connect_args, echo=False)

    if _use_null_pool():
        return create_async_engine(
            clean_url,
            poolclass=NullPool,
            connect_args=connect_args,
            echo=False,
        )
    return create_async_engine(
        clean_url,
        pool_pre_ping=True,
        pool_recycle=300,
        pool_size=5,
        max_overflow=10,
        connect_args=connect_args,
        echo=False,
    )


engine: AsyncEngine | None = None
# Re-entrant because get_session_factory() calls get_engine() while holding _engine_lock.
_engine_lock = threading.RLock()
_session_factory: async_sessionmaker[AsyncSession] | None = None
_session_factory_engine: AsyncEngine | None = None


def get_engine() -> AsyncEngine:
    """Lazily initializes and returns the module-level AsyncEngine."""
    global engine
    if engine is not None:
        return engine
    with _engine_lock:
        if engine is None:
            engine = create_neon_async_engine()
        return engine


def reset_engine_cache() -> None:
    """Clears the cached lazy AsyncEngine and session factory (used in tests)."""
    global engine, _session_factory, _session_factory_engine, _db_initialized
    with _engine_lock:
        engine = None
        _session_factory = None
        _session_factory_engine = None
        _db_initialized = False


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Returns an `async_sessionmaker` bound to the active lazy AsyncEngine."""
    global _session_factory, _session_factory_engine
    active_engine = get_engine()
    if _session_factory is None or _session_factory_engine is not active_engine:
        with _engine_lock:
            active_engine = get_engine()
            if _session_factory is None or _session_factory_engine is not active_engine:
                _session_factory = async_sessionmaker(
                    bind=active_engine,
                    class_=AsyncSession,
                    expire_on_commit=False,
                    autoflush=False,
                )
                _session_factory_engine = active_engine
    return _session_factory


class _LazyAsyncSessionMaker:
    """Backwards-compatible lazy proxy for `AsyncSessionLocal()`."""

    def __call__(self, *args: Any, **kwargs: Any) -> AsyncSession:
        return get_session_factory()(*args, **kwargs)


AsyncSessionLocal = _LazyAsyncSessionMaker()


@asynccontextmanager
async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Asynchronous context manager yielding a transactional SQLAlchemy `AsyncSession`."""
    async with get_session_factory()() as session:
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
    """Declarative base class for all Fleet Hub Scheduling Engine ORM models."""


# ------------------------------------------------------------------------------
# 2.1 SystemConstraintParams -> `system_constraint_params`
# ------------------------------------------------------------------------------
class SystemConstraintParamsORM(Base):
    """Relational mapping for `SystemConstraintParams` (Section 2 of Control Panel)."""

    __tablename__ = "system_constraint_params"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    max_shifts_per_driver_day: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1
    )
    high_availability_threshold_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=6
    )
    target_band_min: Mapped[int] = mapped_column(Integer, nullable=False, default=7)
    target_band_max: Mapped[int] = mapped_column(Integer, nullable=False, default=9)
    fair_share_target_avg: Mapped[int] = mapped_column(
        Integer, nullable=False, default=8
    )
    total_driver_headcount: Mapped[int] = mapped_column(
        Integer, nullable=False, default=18
    )
    morning_drivers_headcount: Mapped[int] = mapped_column(
        Integer, nullable=False, default=9
    )
    afternoon_drivers_headcount: Mapped[int] = mapped_column(
        Integer, nullable=False, default=9
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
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
    def from_domain(
        cls, params: SystemConstraintParams, row_id: int = 1
    ) -> SystemConstraintParamsORM:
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
    __table_args__ = (
        CheckConstraint(
            "weight_tier2_soft_max_excess >= 0",
            name="ck_solver_configs_tier2_soft_max_non_neg",
        ),
        CheckConstraint(
            "weight_hard_floor_shortfall >= 0",
            name="ck_solver_configs_hard_floor_non_neg",
        ),
        CheckConstraint(
            "weight_soft_min_shortfall >= 0",
            name="ck_solver_configs_soft_min_non_neg",
        ),
        CheckConstraint(
            "weight_rank_priority_bonus >= 0",
            name="ck_solver_configs_rank_priority_non_neg",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    time_limit_seconds: Mapped[float] = mapped_column(
        Float, nullable=False, default=15.0
    )
    num_search_workers: Mapped[int] = mapped_column(Integer, nullable=False, default=8)
    enforce_exact_weekly_targets: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    strict_shift_type: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    freeze_before_day_idx: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    preserve_existing_schedule: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    weight_2wk_variance: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1200
    )
    weight_weekly_split_variance: Mapped[int] = mapped_column(
        Integer, nullable=False, default=250
    )
    weight_priority_boost_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, default=600
    )
    weight_30d_equity_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, default=350
    )
    weight_preferred_vehicle: Mapped[int] = mapped_column(
        Integer, nullable=False, default=12000
    )
    weight_vehicle_consistency: Mapped[int] = mapped_column(
        Integer, nullable=False, default=400
    )
    weight_consecutive_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=40
    )
    weight_reference_similarity: Mapped[int] = mapped_column(
        Integer, nullable=False, default=10
    )
    weight_day_work_change: Mapped[int] = mapped_column(
        Integer, nullable=False, default=450
    )
    weight_unaffected_vehicle_change: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1400
    )
    use_rank_priority_mode: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    weight_tier2_soft_max_excess: Mapped[int] = mapped_column(
        Integer, nullable=False, default=180000, server_default=text("180000")
    )
    weight_hard_floor_shortfall: Mapped[int] = mapped_column(
        Integer, nullable=False, default=80000, server_default=text("80000")
    )
    weight_soft_min_shortfall: Mapped[int] = mapped_column(
        Integer, nullable=False, default=35000, server_default=text("35000")
    )
    weight_rank_priority_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, default=4000, server_default=text("4000")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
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
            use_rank_priority_mode=bool(self.use_rank_priority_mode),
            weight_tier2_soft_max_excess=int(self.weight_tier2_soft_max_excess),
            weight_hard_floor_shortfall=int(self.weight_hard_floor_shortfall),
            weight_soft_min_shortfall=int(self.weight_soft_min_shortfall),
            weight_rank_priority_bonus=int(self.weight_rank_priority_bonus),
        )

    @classmethod
    def from_domain(cls, cfg: SolverConfig, row_id: int = 1) -> SolverConfigORM:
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
            use_rank_priority_mode=bool(cfg.use_rank_priority_mode),
            weight_tier2_soft_max_excess=int(cfg.weight_tier2_soft_max_excess),
            weight_hard_floor_shortfall=int(cfg.weight_hard_floor_shortfall),
            weight_soft_min_shortfall=int(cfg.weight_soft_min_shortfall),
            weight_rank_priority_bonus=int(cfg.weight_rank_priority_bonus),
        )


# ------------------------------------------------------------------------------
# 2.3 CycleDateConfig -> `cycle_date_configs`
# ------------------------------------------------------------------------------
class CycleDateConfigORM(Base):
    """Relational mapping for `CycleDateConfig` (Section 3: Modular Cycle Date Engine)."""

    __tablename__ = "cycle_date_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    week1_start: Mapped[date] = mapped_column(
        Date, nullable=False, default=date(2026, 10, 25)
    )
    cycle_length_days: Mapped[int] = mapped_column(Integer, nullable=False, default=14)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    def to_domain(self) -> CycleDateConfig:
        return CycleDateConfig(
            week1_start=self.week1_start,
            cycle_length_days=int(self.cycle_length_days),
        )

    @classmethod
    def from_domain(cls, cd: CycleDateConfig, row_id: int = 1) -> CycleDateConfigORM:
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
        CheckConstraint(
            "grounded_from_day_idx >= 0", name="ck_vehicle_grounded_day_idx_non_neg"
        ),
    )

    vehicle_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("vehicle_specs.vehicle_id", ondelete="CASCADE"),
        primary_key=True,
    )
    grounded_from_day_idx: Mapped[int] = mapped_column(Integer, nullable=False)

    vehicle: Mapped[VehicleSpecORM] = relationship(
        "VehicleSpecORM",
        back_populates="grounding_record",
    )


class VehicleSpecORM(Base):
    """Relational mapping for `VehicleSpec` (Section 1: Active Fleet & Shift Capacity Engine)."""

    __tablename__ = "vehicle_specs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('Active', 'Grounded')", name="ck_vehicle_specs_status"
        ),
        CheckConstraint("shifts_per_day >= 1", name="ck_vehicle_specs_shifts_per_day"),
    )

    vehicle_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="Active")
    shifts_per_day: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    grounding_record: Mapped[VehicleGroundedDayORM | None] = relationship(
        "VehicleGroundedDayORM",
        back_populates="vehicle",
        uselist=False,
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    @property
    def grounded_from_day_idx(self) -> int | None:
        return (
            self.grounding_record.grounded_from_day_idx
            if self.grounding_record is not None
            else None
        )

    @grounded_from_day_idx.setter
    def grounded_from_day_idx(self, value: int | None) -> None:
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
    def from_domain(cls, spec: VehicleSpec, display_order: int = 0) -> VehicleSpecORM:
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
        CheckConstraint(
            "weekday_idx >= 0 AND weekday_idx <= 6",
            name="ck_driver_avail_weekday_range",
        ),
    )

    driver_name: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("driver_profiles.name", ondelete="CASCADE"),
        primary_key=True,
    )
    weekday_idx: Mapped[int] = mapped_column(Integer, primary_key=True)

    driver: Mapped[DriverProfileORM] = relationship(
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

    driver: Mapped[DriverProfileORM] = relationship(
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
        UniqueConstraint(
            "driver_name", "preference_rank", name="uq_driver_pref_vehicle_rank"
        ),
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

    driver: Mapped[DriverProfileORM] = relationship(
        "DriverProfileORM",
        back_populates="preferred_vehicle_rows",
    )


def _default_driver_hard_min_wkly(context: Any) -> int:
    """Clamps omitted `hard_min_wkly` to `min(2, max(0, min_wkly))` for pre-Task-9 upserts."""
    params = context.get_current_parameters() if context is not None else {}
    raw_min = params.get("min_wkly")
    if raw_min is None:
        return 2
    try:
        min_wkly_val = max(0, int(raw_min))
    except (TypeError, ValueError):
        return 2
    return min(2, min_wkly_val)


class DriverProfileORM(Base):
    """Relational mapping for `DriverProfile` (Section 4: Driver Roster & Priority Shift Allocator)."""

    __tablename__ = "driver_profiles"
    __table_args__ = (
        CheckConstraint(
            "shift_type IN ('Morning', 'Afternoon')", name="ck_driver_shift_type"
        ),
        CheckConstraint("status IN ('Active', 'Inactive')", name="ck_driver_status"),
        CheckConstraint(
            "hard_min_wkly >= 0 AND hard_min_wkly <= min_wkly",
            name="ck_driver_profiles_hard_min_wkly",
        ),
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
    require_consecutive_days: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    min_weekend_days_off: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    max_consecutive_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5
    )
    priority_boost: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    previous_cycle_shifts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=8
    )
    last_30_days_shifts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=16
    )
    custom_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    roster_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    hard_min_wkly: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=_default_driver_hard_min_wkly,
        server_default=text("2"),
    )

    available_weekday_rows: Mapped[list[DriverAvailableWeekdayORM]] = relationship(
        "DriverAvailableWeekdayORM",
        back_populates="driver",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="DriverAvailableWeekdayORM.weekday_idx",
    )
    unavailable_day_rows: Mapped[list[DriverUnavailableDayORM]] = relationship(
        "DriverUnavailableDayORM",
        back_populates="driver",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="DriverUnavailableDayORM.day_idx",
    )
    preferred_vehicle_rows: Mapped[list[DriverPreferredVehicleORM]] = relationship(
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
            for r in sorted(
                self.preferred_vehicle_rows, key=lambda x: x.preference_rank
            )
        ]
        return DriverProfile(
            name=self.name,
            shift_type=self.shift_type,
            status=self.status,
            avail_days_per_wk=len(avail_weekdays)
            if avail_weekdays
            else int(self.avail_days_per_wk),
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
            hard_min_wkly=int(self.hard_min_wkly),
        )

    @classmethod
    def from_domain(
        cls,
        prof: DriverProfile,
        roster_order: int = 0,
        valid_vehicle_ids: set[str] | None = None,
    ) -> DriverProfileORM:
        unique_weekdays = sorted(
            {int(w) for w in prof.available_weekdays if 0 <= int(w) <= 6}
        )
        unique_unavail = sorted({int(d) for d in prof.unavailable_days if int(d) >= 0})

        seen_vehs: set[str] = set()
        ordered_prefs: list[str] = []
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
            hard_min_wkly=int(prof.hard_min_wkly),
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
        UniqueConstraint(
            "day_idx", "vehicle", "shift", name="uq_assignment_day_vehicle_shift"
        ),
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
    shift: Mapped[str] = mapped_column(String(32), nullable=False)
    # Intentionally NOT a cascading FK to driver_profiles.name so removing a driver from
    # the active roster preserves their existing shifts on the current schedule intact.
    driver: Mapped[str] = mapped_column(String(64), nullable=False)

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
    def from_domain(cls, rec: AssignmentRecord) -> AssignmentRecordORM:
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
    solve_time_seconds: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0
    )
    grid_lookup_serialized: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    driver_lookup_serialized: Mapped[dict[str, list[str]]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    saved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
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

    cycle_record: Mapped[HistoricalCycleRecordORM] = relationship(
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
    shift: Mapped[str] = mapped_column(String(32), primary_key=True)
    assigned_value: Mapped[str] = mapped_column(String(128), nullable=False)

    cycle_record: Mapped[HistoricalCycleRecordORM] = relationship(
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
    driver_shift_counts: Mapped[dict[str, int]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    driver_targets: Mapped[dict[str, int]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    grid_lookup_serialized: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")

    driver_stat_rows: Mapped[list[HistoricalDriverStatORM]] = relationship(
        "HistoricalDriverStatORM",
        back_populates="cycle_record",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    grid_cell_rows: Mapped[list[HistoricalGridCellORM]] = relationship(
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
    def from_domain(cls, rec: HistoricalCycleRecord) -> HistoricalCycleRecordORM:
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

        cell_rows: list[HistoricalGridCellORM] = []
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
        CheckConstraint(
            "request_kind IS NULL OR request_kind IN ('swap', 'pickup', 'giveaway', 'time_off')",
            name="ck_swap_requests_request_kind",
        ),
        Index("ix_swap_requests_status_submitted", "status", "submitted_at"),
        Index("ix_swap_requests_week_of", "week_of"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    submittedAt: Mapped[str] = mapped_column(
        "submitted_at",
        String(32),
        nullable=False,
        default=_pacific_today_iso,
    )
    weekOf: Mapped[str] = mapped_column(
        "week_of", String(32), nullable=False, default=""
    )
    driver1: Mapped[str] = mapped_column(String(64), nullable=False)
    driver2: Mapped[str] = mapped_column(String(64), nullable=False)
    driver1DayIdx: Mapped[int | None] = mapped_column(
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
    driver2DayIdx: Mapped[int | None] = mapped_column(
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
    request_kind: Mapped[str | None] = mapped_column(
        "request_kind", String(24), nullable=True
    )
    pto_day_indices: Mapped[list[int] | None] = mapped_column(
        "pto_day_indices", JSONB, nullable=True
    )
    vacated_slots: Mapped[list[dict[str, Any]] | None] = mapped_column(
        "vacated_slots", JSONB, nullable=True
    )
    submitted_by_role: Mapped[str | None] = mapped_column(
        "submitted_by_role", String(32), nullable=True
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

    def to_dict(self) -> dict[str, Any]:
        """Serializes the `SwapRequest` using structured columns only (never parses user `notes`)."""
        d2_up = (self.driver2 or "").strip().upper()
        is_non_human_partner = (
            not d2_up
            or d2_up == "OPEN SHIFTS"
            or d2_up.startswith("TIME OFF")
            or d2_up in ("PTO", "DAY OFF", "DAYS OFF", "DROP SHIFT", "CALL OUT")
        )
        if self.request_kind is not None:
            is_giveaway = (
                self.openShiftRequestMode == "giveaway"
                or self.request_kind == "giveaway"
            )
        else:
            # Legacy pre-Task-8 giveaway rows store open_shift_request_mode='swap' with
            # driver1_day_idx set and driver2_day_idx=None for a human recipient.
            is_giveaway = self.openShiftRequestMode == "giveaway" or (
                self.openShiftRequestMode == "swap"
                and self.driver1DayIdx is not None
                and self.driver2DayIdx is None
                and bool((self.driver1 or "").strip())
                and not is_non_human_partner
            )
        effective_mode = "giveaway" if is_giveaway else self.openShiftRequestMode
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
            "openShiftRequestMode": effective_mode,
            "requestKind": self.request_kind,
            "ptoDayIndices": list(self.pto_day_indices)
            if self.pto_day_indices is not None
            else None,
            "vacatedSlots": list(self.vacated_slots)
            if self.vacated_slots is not None
            else None,
            "submittedByRole": self.submitted_by_role,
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
        CheckConstraint(
            "(is_excused = false AND incident_category = 'unexcused_callout') OR "
            "(is_excused = true AND incident_category IN ('excused_sick', 'excused_pto', 'excused_other'))",
            name="ck_call_out_records_excused_category_parity",
        ),
        CheckConstraint(
            "notice_minutes IS NULL OR notice_minutes >= 0",
            name="ck_call_out_records_notice_minutes_non_neg",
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
    vacated_to_open: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    is_excused: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    incident_category: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="unexcused_callout",
        server_default=text("'unexcused_callout'"),
    )
    scheduled_start_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    notice_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    def to_dict(self) -> dict[str, Any]:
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
            "isExcused": bool(self.is_excused),
            "incidentCategory": self.incident_category,
            "notes": self.notes or "",
            "createdAt": self.created_at.strftime("%Y-%m-%d %H:%M:%S")
            if self.created_at
            else "",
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
        CheckConstraint(
            "(is_excused = false AND incident_category = 'unexcused_tardy') OR "
            "(is_excused = true AND incident_category = 'excused_tardy')",
            name="ck_tardiness_records_excused_category_parity",
        ),
        CheckConstraint(
            "minutes_late IS NULL OR minutes_late >= 0",
            name="ck_tardiness_records_minutes_late_non_neg",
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
    is_excused: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    incident_category: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="unexcused_tardy",
        server_default=text("'unexcused_tardy'"),
    )
    scheduled_start_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    actual_arrival_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    minutes_late: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": int(self.id),
            "weekOf": self.week_of,
            "dayIdx": int(self.day_idx),
            "dayLabel": self.day_label,
            "calendarDate": self.calendar_date,
            "vehicle": self.vehicle,
            "shift": self.shift,
            "driver": self.driver,
            "isExcused": bool(self.is_excused),
            "incidentCategory": self.incident_category,
            "notes": self.notes or "",
            "createdAt": self.created_at.strftime("%Y-%m-%d %H:%M:%S")
            if self.created_at
            else "",
        }


# ------------------------------------------------------------------------------
# 2.11 AppSecuritySettingsORM -> `app_security_settings` (Shared App Passcode)
# ------------------------------------------------------------------------------
class AppSecuritySettingsORM(Base):
    """
    Singleton security table storing the salted scrypt hash of the shared app entry
    passcode and monotonic `passcode_version` used for immediate session kickout (D-001).
    """

    __tablename__ = "app_security_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_app_security_settings_singleton"),
        CheckConstraint(
            "passcode_version >= 1", name="ck_app_security_passcode_version_pos"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    passcode_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    passcode_salt: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    passcode_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str] = mapped_column(
        String(128), nullable=False, default="system"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.12 DriverPinORM -> `driver_pins` (Individual Driver Self-Registered PINs)
# ------------------------------------------------------------------------------
class DriverPinORM(Base):
    """
    Stores per-driver salted scrypt PIN hashes (D-003). Intentionally decoupled from
    `driver_profiles` cascade deletes so roster reloads never wipe active driver PINs.
    """

    __tablename__ = "driver_pins"
    __table_args__ = (
        CheckConstraint("pin_version >= 1", name="ck_driver_pins_version_pos"),
        Index("uq_driver_pins_lower_name", text("lower(driver_name)"), unique=True),
    )

    driver_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    pin_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    pin_salt: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    pin_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    reset_by: Mapped[str | None] = mapped_column(String(128), nullable=True)


# ------------------------------------------------------------------------------
# 2.13 EmailDispatchLogORM -> `email_dispatch_logs` (Append-Only Email Log)
# ------------------------------------------------------------------------------
class EmailDispatchLogORM(Base):
    """
    Append-only log of SMTP / prepared email notifications (D-005). Replaces mutating
    the reserved `EMAIL_SETTINGS_META_ID=5` row in `active_schedule_metadata`.
    """

    __tablename__ = "email_dispatch_logs"
    __table_args__ = (
        CheckConstraint(
            "delivery_status IN ('sent', 'prepared', 'skipped', 'error')",
            name="ck_email_dispatch_logs_status",
        ),
        Index("ix_email_dispatch_logs_created_at", "created_at"),
        Index("ix_email_dispatch_logs_category_status", "category", "delivery_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    category: Mapped[str] = mapped_column(String(64), nullable=False, default="Alert")
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    recipients: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    delivery_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="prepared"
    )
    delivery_summary: Mapped[str] = mapped_column(
        String(512), nullable=False, default=""
    )
    error_summary: Mapped[str | None] = mapped_column(String(512), nullable=True)
    body_preview: Mapped[str] = mapped_column(Text, nullable=False, default="")
    gmail_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    mailto_url: Mapped[str] = mapped_column(Text, nullable=False, default="")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": int(self.id),
            "timestamp": self.created_at.isoformat() if self.created_at else "",
            "category": self.category,
            "subject": self.subject,
            "recipients": list(self.recipients or []),
            "deliveryStatus": self.delivery_status,
            "delivery": self.delivery_summary,
            "errorSummary": self.error_summary,
            "body": self.body_preview,
            "gmail_url": self.gmail_url,
            "mailto_url": self.mailto_url,
        }


# ------------------------------------------------------------------------------
# 2.14 RankingPolicyConfigORM -> `ranking_policy_configs` (Singleton Policy)
# ------------------------------------------------------------------------------
class RankingPolicyConfigORM(Base):
    """
    Singleton Manager-only policy table for Weighted Driver Ranking & Two-Tier
    Attendance Reliability Bounds (`D-013`).
    """

    __tablename__ = "ranking_policy_configs"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_ranking_policy_configs_singleton"),
        CheckConstraint(
            "tier1_reliability_threshold >= 0.0 AND tier1_reliability_threshold <= 100.0",
            name="ck_ranking_policy_tier1_threshold_range",
        ),
        CheckConstraint(
            "tier2_floor_reliability_pct >= 0.0 AND tier2_floor_reliability_pct <= 100.0",
            name="ck_ranking_policy_tier2_floor_range",
        ),
        CheckConstraint(
            "tier2_floor_reliability_pct < tier1_reliability_threshold",
            name="ck_ranking_policy_tier2_below_tier1",
        ),
        CheckConstraint(
            "tardy_weight >= 0.0", name="ck_ranking_policy_tardy_weight_non_neg"
        ),
        CheckConstraint(
            "lookback_days >= 1", name="ck_ranking_policy_lookback_days_pos"
        ),
        CheckConstraint(
            "min_scheduled_shifts_for_tier2 >= 0",
            name="ck_ranking_policy_min_shifts_non_neg",
        ),
        CheckConstraint(
            "driving_target_minutes > 0",
            name="ck_ranking_policy_driving_target_pos",
        ),
        CheckConstraint(
            "min_performance_shifts > 0",
            name="ck_ranking_policy_min_perf_shifts_pos",
        ),
        CheckConstraint(
            "short_shift_display_minutes > 0",
            name="ck_ranking_policy_short_shift_display_pos",
        ),
        CheckConstraint(
            "morning_shift_start_time < shift_midpoint_cutoff_time "
            "AND shift_midpoint_cutoff_time < afternoon_shift_start_time",
            name="ck_ranking_policy_shift_clock_order",
        ),
        CheckConstraint(
            "scorecard_drive_weight >= 0",
            name="ck_ranking_policy_sc_drive_w_non_neg",
        ),
        CheckConstraint(
            "scorecard_on_time_weight >= 0",
            name="ck_ranking_policy_sc_on_time_w_non_neg",
        ),
        CheckConstraint(
            "scorecard_speed_weight >= 0",
            name="ck_ranking_policy_sc_speed_w_non_neg",
        ),
        CheckConstraint(
            "scorecard_target_weight >= 0",
            name="ck_ranking_policy_sc_target_w_non_neg",
        ),
        CheckConstraint(
            "scorecard_incomplete_weight >= 0",
            name="ck_ranking_policy_sc_incomp_w_non_neg",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    tier1_reliability_threshold: Mapped[float] = mapped_column(
        Float, nullable=False, default=95.0, server_default=text("95.0")
    )
    tier2_floor_reliability_pct: Mapped[float] = mapped_column(
        Float, nullable=False, default=70.0, server_default=text("70.0")
    )
    tardy_weight: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.5, server_default=text("0.5")
    )
    lookback_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=60, server_default=text("60")
    )
    min_scheduled_shifts_for_tier2: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    legacy_review_acknowledged: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    use_scorecard_ranking_inputs: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    driving_target_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=390, server_default=text("390")
    )
    min_performance_shifts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    morning_shift_start_time: Mapped[time] = mapped_column(
        Time,
        nullable=False,
        default=time(6, 0),
        server_default=text("'06:00:00'"),
    )
    afternoon_shift_start_time: Mapped[time] = mapped_column(
        Time,
        nullable=False,
        default=time(14, 30),
        server_default=text("'14:30:00'"),
    )
    shift_midpoint_cutoff_time: Mapped[time] = mapped_column(
        Time,
        nullable=False,
        default=time(12, 0),
        server_default=text("'12:00:00'"),
    )
    short_shift_display_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=360, server_default=text("360")
    )
    scorecard_drive_weight: Mapped[Decimal] = mapped_column(
        Numeric(7, 4),
        nullable=False,
        default=Decimal("50.0000"),
        server_default=text("50.0000"),
    )
    scorecard_on_time_weight: Mapped[Decimal] = mapped_column(
        Numeric(7, 4),
        nullable=False,
        default=Decimal("30.0000"),
        server_default=text("30.0000"),
    )
    scorecard_speed_weight: Mapped[Decimal] = mapped_column(
        Numeric(7, 4),
        nullable=False,
        default=Decimal("20.0000"),
        server_default=text("20.0000"),
    )
    scorecard_target_weight: Mapped[Decimal] = mapped_column(
        Numeric(7, 4),
        nullable=False,
        default=Decimal("0.0000"),
        server_default=text("0.0000"),
    )
    scorecard_incomplete_weight: Mapped[Decimal] = mapped_column(
        Numeric(7, 4),
        nullable=False,
        default=Decimal("0.0000"),
        server_default=text("0.0000"),
    )
    updated_by: Mapped[str] = mapped_column(
        String(128), nullable=False, default="system", server_default=text("'system'")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.15 RankingMetricDefinitionORM -> `ranking_metric_definitions`
# ------------------------------------------------------------------------------
class RankingMetricDefinitionORM(Base):
    """
    Defines built-in and custom numeric ranking metrics, weights, direction,
    and normalization mode (`percent_0_100` vs `fleet_minmax`).
    """

    __tablename__ = "ranking_metric_definitions"
    __table_args__ = (
        CheckConstraint("weight >= 0.0", name="ck_ranking_metric_defs_weight_non_neg"),
        CheckConstraint(
            "direction IN ('higher_is_better', 'lower_is_better')",
            name="ck_ranking_metric_defs_direction",
        ),
        CheckConstraint(
            "normalization_mode IN ('percent_0_100', 'fleet_minmax')",
            name="ck_ranking_metric_defs_norm_mode",
        ),
        Index("ix_ranking_metric_defs_order", "display_order", "metric_key"),
    )

    metric_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    is_builtin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    weight: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0.0")
    )
    direction: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="higher_is_better",
        server_default=text("'higher_is_better'"),
    )
    normalization_mode: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="fleet_minmax",
        server_default=text("'fleet_minmax'"),
    )
    display_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.16 DriverRankingValueORM -> `driver_ranking_values`
# ------------------------------------------------------------------------------
class DriverRankingValueORM(Base):
    """
    Stores per-driver custom numeric metric values. Intentionally decoupled from
    `driver_profiles.name` (zero FK) so roster reloads (`delete(DriverProfileORM)`)
    never wipe driver stats, while cascading deletes on custom metric removal.
    """

    __tablename__ = "driver_ranking_values"
    __table_args__ = (
        Index("ix_driver_ranking_values_driver_name", "driver_name"),
        Index("ix_driver_ranking_values_metric_key", "metric_key"),
    )

    driver_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    metric_key: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("ranking_metric_definitions.metric_key", ondelete="CASCADE"),
        primary_key=True,
    )
    numeric_value: Mapped[float] = mapped_column(Float, nullable=False)
    updated_by: Mapped[str] = mapped_column(
        String(128), nullable=False, default="system", server_default=text("'system'")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.17 DriverRankOverrideORM -> `driver_rank_overrides`
# ------------------------------------------------------------------------------
class DriverRankOverrideORM(Base):
    """
    Stores Manager manual shift-rank pins with logged reasons (`D-013c`).
    Intentionally decoupled from `driver_profiles.name` (zero FK) so roster reloads
    never wipe overrides, and omits `shift_type` so live `DriverProfile.shift_type`
    remains the single source of truth.
    """

    __tablename__ = "driver_rank_overrides"
    __table_args__ = (
        CheckConstraint(
            "manual_rank >= 1", name="ck_driver_rank_overrides_manual_rank_pos"
        ),
        CheckConstraint(
            "length(trim(override_reason)) > 0",
            name="ck_driver_rank_overrides_reason_non_empty",
        ),
        Index(
            "uq_driver_rank_overrides_lower_name",
            text("lower(driver_name)"),
            unique=True,
        ),
    )

    driver_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    manual_rank: Mapped[int] = mapped_column(Integer, nullable=False)
    override_reason: Mapped[str] = mapped_column(Text, nullable=False)
    updated_by: Mapped[str] = mapped_column(
        String(128), nullable=False, default="system", server_default=text("'system'")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.18 SamsaraImportBatchORM -> `samsara_import_batches` (`D-014h`)
# ------------------------------------------------------------------------------
class SamsaraImportBatchORM(Base):
    """
    Tracks Samsara CSV import batch provenance, reconciliation summary, preview digest,
    yellow-issue acknowledgements, and commit/rollback lifecycle (`D-014h/i`).
    """

    __tablename__ = "samsara_import_batches"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_samsara_import_batches"),
        CheckConstraint(
            "status IN ('preview', 'committed', 'rolled_back')",
            name="ck_samsara_import_batches_status",
        ),
        CheckConstraint(
            "window_start_date <= window_end_date",
            name="ck_samsara_import_batches_window_order",
        ),
        CheckConstraint(
            "inserted_shift_count >= 0",
            name="ck_samsara_import_batches_ins_cnt_non_neg",
        ),
        CheckConstraint(
            "updated_shift_count >= 0",
            name="ck_samsara_import_batches_upd_cnt_non_neg",
        ),
        CheckConstraint(
            "unchanged_shift_count >= 0",
            name="ck_samsara_import_batches_unch_cnt_non_neg",
        ),
        CheckConstraint(
            "skipped_shift_count >= 0",
            name="ck_samsara_import_batches_skip_cnt_non_neg",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_samsara_import_batches_version_pos",
        ),
        Index(
            "ix_samsara_import_batches_window",
            "window_start_date",
            "window_end_date",
        ),
        Index("ix_samsara_import_batches_status", "status"),
        Index(
            "uq_samsara_import_batches_active_committed",
            "content_set_digest",
            "window_start_date",
            "window_end_date",
            unique=True,
            sqlite_where=text("status = 'committed'"),
            postgresql_where=text("status = 'committed'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="preview",
        server_default=text("'preview'"),
    )
    window_start_date: Mapped[date] = mapped_column(Date, nullable=False)
    window_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    source_basenames_json: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'")
    )
    file_sha256_hashes_json: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    content_set_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    reconciliation_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    inserted_shift_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    updated_shift_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    unchanged_shift_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    skipped_shift_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    preview_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    yellow_acknowledgements_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    committed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    rolled_back_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    rolled_back_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


# ------------------------------------------------------------------------------
# 2.19 PerformanceArchivedDriverORM -> `performance_archived_drivers`
# ------------------------------------------------------------------------------
class PerformanceArchivedDriverORM(Base):
    """
    Stores archived performance-only drivers decoupled from active scheduling roster.
    Never creates or references `driver_profiles`.
    """

    __tablename__ = "performance_archived_drivers"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_performance_archived_drivers"),
        CheckConstraint(
            "length(trim(display_label)) > 0",
            name="ck_perf_archived_drivers_label_non_empty",
        ),
        CheckConstraint(
            "length(trim(normalized_label)) > 0",
            name="ck_perf_archived_drivers_norm_non_empty",
        ),
        Index("ix_perf_archived_drivers_normalized_label", "normalized_label"),
        Index(
            "uq_perf_archived_drivers_samsara_id",
            "samsara_driver_id",
            unique=True,
            sqlite_where=text("samsara_driver_id IS NOT NULL"),
            postgresql_where=text("samsara_driver_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    display_label: Mapped[str] = mapped_column(String(128), nullable=False)
    normalized_label: Mapped[str] = mapped_column(String(128), nullable=False)
    samsara_driver_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.20 SamsaraDriverMappingORM -> `samsara_driver_mappings`
# ------------------------------------------------------------------------------
class SamsaraDriverMappingORM(Base):
    """
    Maps a unique namespaced Samsara source key to EITHER a scheduler driver name
    (non-FK so roster reloads never wipe mappings) OR an archived driver ID.
    """

    __tablename__ = "samsara_driver_mappings"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_samsara_driver_mappings"),
        UniqueConstraint("source_key", name="uq_samsara_driver_mappings_source_key"),
        CheckConstraint(
            "length(trim(source_key)) > 0",
            name="ck_samsara_driver_mappings_src_key_non_empty",
        ),
        CheckConstraint(
            "(scheduler_driver_name IS NOT NULL AND length(trim(scheduler_driver_name)) > 0 "
            "AND archived_driver_id IS NULL) OR "
            "(scheduler_driver_name IS NULL AND archived_driver_id IS NOT NULL)",
            name="ck_samsara_driver_mappings_exactly_one_target",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_samsara_driver_mappings_version_pos",
        ),
        Index("ix_samsara_driver_mappings_scheduler_name", "scheduler_driver_name"),
        Index("ix_samsara_driver_mappings_archived_id", "archived_driver_id"),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    source_key: Mapped[str] = mapped_column(String(160), nullable=False)
    source_label: Mapped[str] = mapped_column(String(128), nullable=False)
    samsara_driver_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Intentionally NOT a FK to driver_profiles.name so roster reloads preserve mappings.
    scheduler_driver_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    archived_driver_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "performance_archived_drivers.id",
            ondelete="RESTRICT",
            name="fk_samsara_driver_mappings_archived_driver_id",
        ),
        nullable=True,
    )
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


# ------------------------------------------------------------------------------
# 2.21 SamsaraShiftRecordORM -> `samsara_shift_records`
# ------------------------------------------------------------------------------
class SamsaraShiftRecordORM(Base):
    """
    Authoritative per-shift Samsara telemetry record (CSV 2) keyed by canonical
    driver identity and PT shift start date (`D-014d/h`).
    """

    __tablename__ = "samsara_shift_records"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_samsara_shift_records"),
        UniqueConstraint(
            "natural_shift_key", name="uq_samsara_shift_records_natural_key"
        ),
        CheckConstraint(
            "driving_seconds >= 0",
            name="ck_samsara_shift_records_drive_non_neg",
        ),
        CheckConstraint(
            "break_seconds >= 0",
            name="ck_samsara_shift_records_break_non_neg",
        ),
        CheckConstraint(
            "speeding_seconds >= 0",
            name="ck_samsara_shift_records_speed_non_neg",
        ),
        CheckConstraint(
            "on_duty_seconds IS NULL OR on_duty_seconds >= 0",
            name="ck_samsara_shift_records_duty_non_neg",
        ),
        CheckConstraint(
            "speed_tracked_seconds IS NULL OR speed_tracked_seconds >= 0",
            name="ck_samsara_shift_records_tracked_non_neg",
        ),
        CheckConstraint(
            "speed_tracked_seconds IS NULL OR speeding_seconds <= speed_tracked_seconds",
            name="ck_samsara_shift_records_speed_lte_tracked",
        ),
        CheckConstraint(
            "displayed_speeding_pct IS NULL OR "
            "(displayed_speeding_pct >= 0 AND displayed_speeding_pct <= 100)",
            name="ck_samsara_shift_records_disp_pct_range",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_samsara_shift_records_version_pos",
        ),
        Index(
            "ix_samsara_shift_records_driver_date",
            "canonical_driver_key",
            "shift_date",
        ),
        Index("ix_samsara_shift_records_shift_date", "shift_date"),
        Index("ix_samsara_shift_records_source_batch", "source_import_batch_id"),
        Index("ix_samsara_shift_records_last_batch", "last_updated_batch_id"),
        Index(
            "uq_samsara_shift_records_samsara_id",
            "samsara_shift_id",
            unique=True,
            sqlite_where=text("samsara_shift_id IS NOT NULL"),
            postgresql_where=text("samsara_shift_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    canonical_driver_key: Mapped[str] = mapped_column(String(160), nullable=False)
    shift_date: Mapped[date] = mapped_column(Date, nullable=False)
    on_duty_start_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    first_drive_departure_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_drive_return_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    off_duty_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    driving_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    break_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    speeding_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    on_duty_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    speed_tracked_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    displayed_speeding_pct: Mapped[Decimal | None] = mapped_column(
        Numeric(6, 3), nullable=True
    )
    duty_record_incomplete: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    quality_codes_json: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'")
    )
    data_notes_sanitized: Mapped[str | None] = mapped_column(Text, nullable=True)
    samsara_shift_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    natural_shift_key: Mapped[str] = mapped_column(String(256), nullable=False)
    source_import_batch_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "samsara_import_batches.id",
            ondelete="RESTRICT",
            name="fk_samsara_shift_records_source_batch_id",
        ),
        nullable=False,
    )
    last_updated_batch_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "samsara_import_batches.id",
            ondelete="RESTRICT",
            name="fk_samsara_shift_records_last_batch_id",
        ),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.22 SamsaraShiftRevisionORM -> `samsara_shift_revisions`
# ------------------------------------------------------------------------------
class SamsaraShiftRevisionORM(Base):
    """
    Immutable per-batch shift insert/update revision log supporting safe batch reversal.
    Intentionally carries NO FK to `samsara_shift_records` so rollback can delete
    inserted shift rows while preserving complete revision evidence.
    """

    __tablename__ = "samsara_shift_revisions"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_samsara_shift_revisions"),
        UniqueConstraint(
            "batch_id",
            "logical_shift_key",
            "sequence_no",
            name="uq_samsara_shift_revisions_batch_key_seq",
        ),
        CheckConstraint(
            "sequence_no >= 1",
            name="ck_samsara_shift_revisions_seq_pos",
        ),
        CheckConstraint(
            "operation IN ('insert', 'update')",
            name="ck_samsara_shift_revisions_operation",
        ),
        CheckConstraint(
            "resulting_version >= 1",
            name="ck_samsara_shift_revisions_version_pos",
        ),
        Index("ix_samsara_shift_revisions_batch_id", "batch_id"),
        Index("ix_samsara_shift_revisions_logical_key", "logical_shift_key"),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "samsara_import_batches.id",
            ondelete="RESTRICT",
            name="fk_samsara_shift_revisions_batch_id",
        ),
        nullable=False,
    )
    logical_shift_key: Mapped[str] = mapped_column(String(256), nullable=False)
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    before_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    after_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    resulting_version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.23 SamsaraDriverSummaryORM -> `samsara_driver_summaries`
# ------------------------------------------------------------------------------
class SamsaraDriverSummaryORM(Base):
    """
    Persisted CSV 1 per-driver summary row with explicit PT reporting window,
    reconciliation status, and covered-row fingerprint for validated speed bridging.
    """

    __tablename__ = "samsara_driver_summaries"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_samsara_driver_summaries"),
        UniqueConstraint(
            "batch_id",
            "source_identity_key",
            name="uq_samsara_driver_summaries_batch_src",
        ),
        CheckConstraint(
            "window_start_date <= window_end_date",
            name="ck_samsara_driver_summaries_window_order",
        ),
        CheckConstraint(
            "total_shifts_worked >= 0",
            name="ck_samsara_driver_summaries_shifts_non_neg",
        ),
        CheckConstraint(
            "total_drive_seconds >= 0",
            name="ck_samsara_driver_summaries_drive_non_neg",
        ),
        CheckConstraint(
            "avg_drive_seconds IS NULL OR avg_drive_seconds >= 0",
            name="ck_samsara_driver_summaries_avg_drv_non_neg",
        ),
        CheckConstraint(
            "avg_on_duty_seconds IS NULL OR avg_on_duty_seconds >= 0",
            name="ck_samsara_driver_summaries_avg_duty_non_neg",
        ),
        CheckConstraint(
            "avg_break_seconds IS NULL OR avg_break_seconds >= 0",
            name="ck_samsara_driver_summaries_avg_brk_non_neg",
        ),
        CheckConstraint(
            "total_speeding_seconds IS NULL OR total_speeding_seconds >= 0",
            name="ck_samsara_driver_summaries_spd_non_neg",
        ),
        CheckConstraint(
            "pooled_speeding_pct IS NULL OR "
            "(pooled_speeding_pct >= 0 AND pooled_speeding_pct <= 100)",
            name="ck_samsara_driver_summaries_spd_pct_range",
        ),
        CheckConstraint(
            "speeding_pct_precision >= 0 AND speeding_pct_precision <= 6",
            name="ck_samsara_driver_summaries_spd_prec_range",
        ),
        CheckConstraint(
            "shifts_gte_6h IS NULL OR shifts_gte_6h >= 0",
            name="ck_samsara_driver_summaries_gte6h_non_neg",
        ),
        CheckConstraint(
            "pct_meeting_6h30_target IS NULL OR "
            "(pct_meeting_6h30_target >= 0 AND pct_meeting_6h30_target <= 100)",
            name="ck_samsara_driver_summaries_pct630_range",
        ),
        CheckConstraint(
            "shifts_lt_6h IS NULL OR shifts_lt_6h >= 0",
            name="ck_samsara_driver_summaries_lt6h_non_neg",
        ),
        CheckConstraint(
            "shifts_lt_4h IS NULL OR shifts_lt_4h >= 0",
            name="ck_samsara_driver_summaries_lt4h_non_neg",
        ),
        CheckConstraint(
            "validation_result IN ('validated', 'mismatched', 'unvalidated', 'skipped')",
            name="ck_samsara_driver_summaries_val_result",
        ),
        Index(
            "ix_samsara_driver_summaries_driver_window",
            "resolved_driver_key",
            "window_start_date",
            "window_end_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "samsara_import_batches.id",
            ondelete="RESTRICT",
            name="fk_samsara_driver_summaries_batch_id",
        ),
        nullable=False,
    )
    source_identity_key: Mapped[str] = mapped_column(String(160), nullable=False)
    source_driver_name: Mapped[str] = mapped_column(String(128), nullable=False)
    resolved_driver_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    driver_status: Mapped[str] = mapped_column(String(32), nullable=False)
    window_start_date: Mapped[date] = mapped_column(Date, nullable=False)
    window_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    total_shifts_worked: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    total_drive_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    avg_drive_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    avg_on_duty_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    avg_break_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_speeding_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pooled_speeding_pct: Mapped[Decimal | None] = mapped_column(
        Numeric(7, 4), nullable=True
    )
    speeding_pct_precision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=2, server_default=text("2")
    )
    shifts_gte_6h: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pct_meeting_6h30_target: Mapped[Decimal | None] = mapped_column(
        Numeric(6, 3), nullable=True
    )
    shifts_lt_6h: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shifts_lt_4h: Mapped[int | None] = mapped_column(Integer, nullable=True)
    validation_result: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="unvalidated",
        server_default=text("'unvalidated'"),
    )
    covered_row_fingerprint: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    raw_summary_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.24 SamsaraHubSummaryORM -> `samsara_hub_summaries`
# ------------------------------------------------------------------------------
class SamsaraHubSummaryORM(Base):
    """
    Persisted CSV 3 hub-level summary metric row kept distinct from accepted shift totals.
    """

    __tablename__ = "samsara_hub_summaries"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_samsara_hub_summaries"),
        UniqueConstraint(
            "batch_id",
            "metric_name",
            name="uq_samsara_hub_summaries_batch_metric",
        ),
        CheckConstraint(
            "length(trim(metric_name)) > 0",
            name="ck_samsara_hub_summaries_metric_non_empty",
        ),
        Index("ix_samsara_hub_summaries_batch_id", "batch_id"),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "samsara_import_batches.id",
            ondelete="RESTRICT",
            name="fk_samsara_hub_summaries_batch_id",
        ),
        nullable=False,
    )
    metric_name: Mapped[str] = mapped_column(String(128), nullable=False)
    value_text: Mapped[str] = mapped_column(String(128), nullable=False)
    numeric_value: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    unit: Mapped[str] = mapped_column(
        String(32), nullable=False, default="", server_default=text("''")
    )
    basis_note: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    validation_delta_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.25 PerformanceExceptionORM -> `performance_exceptions` (`D-014e/g`)
# ------------------------------------------------------------------------------
class PerformanceExceptionORM(Base):
    """
    Manual performance & operational exception record with five independent metric
    exclusion flags and soft-delete versioning (`D-014e/g`).
    Deleting a linked `samsara_shift_records` row nulls `samsara_shift_record_id`
    while preserving this record and its durable `logical_shift_key`.
    """

    __tablename__ = "performance_exceptions"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_performance_exceptions"),
        CheckConstraint(
            "duration_minutes IS NULL OR duration_minutes >= 0",
            name="ck_perf_exceptions_duration_non_neg",
        ),
        CheckConstraint(
            "category IN ("
            "'tardiness', 'absence', 'late_cancellation', 'early_departure', "
            "'incomplete_shift', 'vehicle_failure', 'weather_interruption', "
            "'mandatory_meeting', 'training', 'management_directed', "
            "'safety_fatigue_return', 'other')",
            name="ck_perf_exceptions_category",
        ),
        CheckConstraint(
            "category != 'other' OR "
            "(custom_reason IS NOT NULL AND length(trim(custom_reason)) > 0)",
            name="ck_perf_exceptions_other_custom_reason",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_perf_exceptions_version_pos",
        ),
        Index(
            "ix_perf_exceptions_driver_date",
            "canonical_driver_key",
            "shift_date",
        ),
        Index("ix_perf_exceptions_shift_record_id", "samsara_shift_record_id"),
        Index("ix_perf_exceptions_logical_shift_key", "logical_shift_key"),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    canonical_driver_key: Mapped[str] = mapped_column(String(160), nullable=False)
    shift_date: Mapped[date] = mapped_column(Date, nullable=False)
    schedule_calendar_date: Mapped[str | None] = mapped_column(
        String(16), nullable=True
    )
    schedule_vehicle: Mapped[str | None] = mapped_column(String(16), nullable=True)
    schedule_shift_key: Mapped[str | None] = mapped_column(String(32), nullable=True)
    samsara_shift_record_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "samsara_shift_records.id",
            ondelete="SET NULL",
            name="fk_perf_exceptions_samsara_shift_id",
        ),
        nullable=True,
    )
    logical_shift_key: Mapped[str | None] = mapped_column(String(256), nullable=True)
    occurred_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    custom_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    notes: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    is_excused: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    exclude_from_attendance: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    exclude_from_punctuality: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    exclude_from_drive_time: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    exclude_from_target_rate: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    exclude_from_incomplete_rate: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.26 PerformanceExceptionAuditLogORM -> `performance_exception_audit_logs`
# ------------------------------------------------------------------------------
class PerformanceExceptionAuditLogORM(Base):
    """
    Append-only audit trail for every `performance_exceptions` lifecycle change.
    `ON DELETE RESTRICT` prevents hard-deleting an audited exception.
    """

    __tablename__ = "performance_exception_audit_logs"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_performance_exception_audit_logs"),
        CheckConstraint(
            "action IN ('create', 'update', 'reclassify', 'soft_delete', 'restore')",
            name="ck_perf_exc_audit_logs_action",
        ),
        Index(
            "ix_perf_exc_audit_logs_exc_time_id",
            "exception_id",
            "created_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    exception_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "performance_exceptions.id",
            ondelete="RESTRICT",
            name="fk_perf_exc_audit_logs_exception_id",
        ),
        nullable=False,
    )
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    before_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    after_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.27 DriverCoachingRecordORM -> `driver_coaching_records` (`D-014i`)
# ------------------------------------------------------------------------------
class DriverCoachingRecordORM(Base):
    """
    Dated 1-on-1 coaching record with separate employee-facing objectives and
    confidential manager notes (`D-014i`).
    """

    __tablename__ = "driver_coaching_records"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_driver_coaching_records"),
        CheckConstraint(
            "length(trim(agreed_objectives)) > 0",
            name="ck_driver_coaching_objectives_non_empty",
        ),
        CheckConstraint(
            "follow_up_date IS NULL OR follow_up_date >= coaching_date",
            name="ck_driver_coaching_followup_gte_date",
        ),
        CheckConstraint(
            "completion_status IN ('Open', 'In Progress', 'Completed')",
            name="ck_driver_coaching_status",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_driver_coaching_version_pos",
        ),
        Index(
            "ix_driver_coaching_records_driver_date",
            "canonical_driver_key",
            "coaching_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    canonical_driver_key: Mapped[str] = mapped_column(String(160), nullable=False)
    coaching_date: Mapped[date] = mapped_column(Date, nullable=False)
    agreed_objectives: Mapped[str] = mapped_column(Text, nullable=False)
    manager_notes: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    follow_up_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    completion_status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="Open",
        server_default=text("'Open'"),
    )
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


# ------------------------------------------------------------------------------
# 2.28 PerformanceReviewSnapshotORM -> `performance_review_snapshots`
# ------------------------------------------------------------------------------
class PerformanceReviewSnapshotORM(Base):
    """
    Immutable point-in-time driver scorecard review snapshot optionally linked
    to a coaching record (`ON DELETE SET NULL`).
    """

    __tablename__ = "performance_review_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_performance_review_snapshots"),
        CheckConstraint(
            "window_start_date <= window_end_date",
            name="ck_perf_review_snapshots_window_order",
        ),
        Index(
            "ix_perf_review_snapshots_driver_as_of",
            "canonical_driver_key",
            "as_of_date",
        ),
        Index("ix_perf_review_snapshots_coaching_id", "coaching_record_id"),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    canonical_driver_key: Mapped[str] = mapped_column(String(160), nullable=False)
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    window_start_date: Mapped[date] = mapped_column(Date, nullable=False)
    window_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    snapshot_payload_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    coaching_record_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "driver_coaching_records.id",
            ondelete="SET NULL",
            name="fk_perf_review_snapshots_coaching_id",
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


# ------------------------------------------------------------------------------
# 2.29 RankingSnapshotORM -> `ranking_snapshots` (`D-014c/i`)
# ------------------------------------------------------------------------------
class RankingSnapshotORM(Base):
    """
    Immutable fleet ranking history snapshot emitted atomically with every committed
    Samsara import or effective ranking configuration mutation.
    """

    __tablename__ = "ranking_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_ranking_snapshots"),
        UniqueConstraint("event_id", name="uq_ranking_snapshots_event_id"),
        CheckConstraint(
            "window_start_date <= window_end_date",
            name="ck_ranking_snapshots_window_order",
        ),
        CheckConstraint(
            "ranking_mode IN ('legacy', 'scorecard')",
            name="ck_ranking_snapshots_mode",
        ),
        Index("ix_ranking_snapshots_created_at", "created_at"),
        Index("ix_ranking_snapshots_import_batch_id", "import_batch_id"),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    cause: Mapped[str] = mapped_column(String(64), nullable=False)
    import_batch_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "samsara_import_batches.id",
            ondelete="SET NULL",
            name="fk_ranking_snapshots_import_batch_id",
        ),
        nullable=True,
    )
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    window_start_date: Mapped[date] = mapped_column(Date, nullable=False)
    window_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    ranking_mode: Mapped[str] = mapped_column(String(24), nullable=False)
    policy_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    weights_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    input_summary_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    driver_entries_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False
    )


# ==============================================================================
# 3. SCHEMA INITIALIZATION HELPER
# ==============================================================================

_db_initialized: bool = False
_init_db_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


async def init_db(target_engine: AsyncEngine | None = None) -> None:
    """Creates all relational tables and junction tables in PostgreSQL if they do not exist."""
    global _db_initialized
    is_default_engine = target_engine is None or (
        engine is not None and target_engine is engine
    )
    if is_default_engine and _db_initialized:
        return

    active_engine = target_engine if target_engine is not None else get_engine()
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
