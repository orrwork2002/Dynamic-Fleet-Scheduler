from __future__ import annotations

import html
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

import pandas as pd
import streamlit as st
from pandas.io.formats.style import Styler
from sqlalchemy.exc import SQLAlchemyError

from src.auth import AuthContext, AuthorizationError, get_current_auth_context
from src.board_actions import (
    BoardEditTarget,
    BoardMode,
    build_board_payload,
    get_live_schedule_version_token,
)
from src.database import DatabaseConfigurationError
from src.history_store import run_async
from src.models import (
    SEAT_2_SUFFIX,
    CycleDateConfig,
    ScheduleResult,
    _extract_called_out_driver,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_open_or_unassigned_cell,
    get_hub_today,
)
from src.schedule_block_windows import (
    analyze_published_block_coverage,
    classify_block_role_badge,
)
from src.schedule_manager import _refresh_session_cache_from_db
from src.serialization import _collect_grid_driver_shift_votes
from src.ui.board_dialogs import (
    PENDING_ATTENDANCE_EVENT_KEY,
    PENDING_LIVE_EDIT_KEY,
    PENDING_PICKUP_EVENT_KEY,
    _live_edit_conflict_key,
    _pickup_conflict_key,
    attendance_quick_log_dialog,
    board_flash_notice_key,
    live_edit_review_dialog,
    open_shift_pickup_dialog,
)
from src.ui.interactive_board import (
    InteractiveBoardAttendanceEvent,
    InteractiveBoardEvent,
    InteractiveBoardPickupEvent,
    InteractiveBoardSaveEvent,
    render_interactive_board,
)
from src.ui.performance_tab import (
    render_manager_scorecard_shortcut_button,
    resolve_scheduler_scorecard_driver_key,
)

logger = logging.getLogger(__name__)

MasterBoardMode = Literal[
    "read_only",
    "driver_pickup",
    "manager_live_edit",
    "manager_draft_edit",
]


def _resolve_master_board_viewer_context(
    is_manager: bool | None = None,
    verified_driver_name: str | None = None,
) -> tuple[bool, str | None]:
    """Resolves `(is_manager, verified_driver_name)` from explicit args or current `AuthContext`."""
    if is_manager is None:
        auth_ctx = get_current_auth_context()
        eff_verified = (
            verified_driver_name
            if verified_driver_name is not None
            else (auth_ctx.driver_name if auth_ctx.driver_pin_verified else None)
        )
        return (auth_ctx.is_manager, eff_verified)

    eff_is_manager = bool(is_manager)
    if eff_is_manager or verified_driver_name is not None:
        return (eff_is_manager, verified_driver_name)

    auth_ctx = get_current_auth_context()
    return (False, auth_ctx.driver_name if auth_ctx.driver_pin_verified else None)


def _format_callout_cell_label(
    raw_cell: str,
    *,
    is_manager: bool,
    verified_driver_name: str | None = None,
    html_single_seat: bool = False,
) -> str:
    """
    Formats a called-out cell label enforcing `D-003` Driver View privacy:
    - Managers see full driver attribution.
    - PIN-verified Drivers see their own name on their own call-out slot.
    - Other drivers' call-out names are masked to status-only (`🚨 CALLED OUT`).
    """
    co_name = _extract_called_out_driver(raw_cell).strip()
    can_reveal = is_manager or (
        bool(verified_driver_name)
        and bool(co_name)
        and co_name.lower() == str(verified_driver_name).strip().lower()
    )
    if not can_reveal or not co_name:
        return "🚨 CALLED OUT"
    if html_single_seat:
        return f"🚨 CALLED OUT: {co_name}"
    return f"🚨 CALLED OUT ({co_name})"


def _cell_matches_driver(cell_str: str, target_hl: str) -> bool:
    """
    Exact case-insensitive driver match for Master Board dataframe highlighting,
    matching the HTML renderer's exact equality semantics (no substring false positives).
    """
    hl = target_hl.strip().lower()
    if not hl:
        return False
    cleaned = cell_str.replace("👥", "").replace("👤", "").strip()
    if not cleaned:
        return False
    parts = [p.strip().lower() for p in cleaned.split("+") if p.strip()]
    return hl in parts or cleaned.lower() == hl


def _build_master_dataframe(
    result: ScheduleResult,
    week_filter: int = 0,
    week_offset: int = 0,
    block_tag: str = "",
    today: date | None = None,
    *,
    is_manager: bool | None = None,
    verified_driver_name: str | None = None,
) -> pd.DataFrame:
    """
    Builds the 7-Vehicle Master Schedule grid with support for Solo (`Crew Size = 1`),
    2-Person Crew (`Crew Size = 2`, displaying `👥 Driver 1 + Driver 2`), and `🚨 CALLED OUT` badges.
    """
    eff_is_manager, eff_verified_driver = _resolve_master_board_viewer_context(
        is_manager=is_manager,
        verified_driver_name=verified_driver_name,
    )
    rows = []
    freeze_cutoff = max(0, int(result.config.freeze_before_day_idx))
    today_iso = (today or get_hub_today()).isoformat()
    for day_idx, week_num, day_label, iso_date in result.cycle_dates.day_labels:
        if week_filter in (1, 2) and week_num != week_filter:
            continue
        is_locked_day = day_idx < freeze_cutoff
        is_today = iso_date[:10] == today_iso
        disp_week_num = week_num + week_offset
        base_day_lbl = f"🔒 {day_label}" if is_locked_day else day_label
        day_cell_val = f"🟢 TODAY • {base_day_lbl}" if is_today else base_day_lbl
        for shift in ["Morning", "Afternoon"]:
            row_dict: dict[str, Any] = {}
            if block_tag:
                row_dict["Schedule Block"] = block_tag
            row_dict.update(
                {
                    "Week": f"W{disp_week_num}",
                    "Day": day_cell_val,
                    "Date": iso_date,
                    "Shift Window": "☀️ Morning"
                    if shift == "Morning"
                    else "🌇 Afternoon",
                }
            )
            for v_spec in result.fleet:
                v_id = v_spec.vehicle_id
                c_size = _get_vehicle_crew_size(v_spec, result=result)
                col_name = f"👥 Van {v_id} (2-Crew)" if c_size == 2 else f"Van {v_id}"
                drv1 = str(
                    result.grid_lookup.get((day_idx, v_id, shift), "UNASSIGNED")
                ).strip()
                if c_size == 2:
                    drv2 = str(
                        result.grid_lookup.get(
                            (day_idx, v_id, f"{shift}{SEAT_2_SUFFIX}"), "UNASSIGNED"
                        )
                    ).strip()
                    if (
                        drv1 == "GROUNDED"
                        or drv2 == "GROUNDED"
                        or (not v_spec.is_active_on_day(day_idx) and not is_locked_day)
                    ):
                        row_dict[col_name] = "— Grounded"
                    else:
                        s1_open = _is_open_or_unassigned_cell(drv1)
                        s2_open = _is_open_or_unassigned_cell(drv2)
                        p1_lbl = (
                            _format_callout_cell_label(
                                drv1,
                                is_manager=eff_is_manager,
                                verified_driver_name=eff_verified_driver,
                            )
                            if _is_called_out_cell(drv1)
                            else ("★ OPEN SEAT" if s1_open else drv1)
                        )
                        p2_lbl = (
                            _format_callout_cell_label(
                                drv2,
                                is_manager=eff_is_manager,
                                verified_driver_name=eff_verified_driver,
                            )
                            if _is_called_out_cell(drv2)
                            else ("★ OPEN SEAT" if s2_open else drv2)
                        )
                        row_dict[col_name] = f"👥 {p1_lbl} + {p2_lbl}"
                else:
                    if drv1 == "GROUNDED" or (
                        not v_spec.is_active_on_day(day_idx) and not is_locked_day
                    ):
                        row_dict[col_name] = "— Grounded"
                    elif _is_called_out_cell(drv1):
                        row_dict[col_name] = _format_callout_cell_label(
                            drv1,
                            is_manager=eff_is_manager,
                            verified_driver_name=eff_verified_driver,
                        )
                    elif drv1.upper().startswith("OPEN") or drv1.upper().startswith(
                        "UNASSIGNED"
                    ):
                        row_dict[col_name] = "★ OPEN SHIFT"
                    else:
                        row_dict[col_name] = drv1
            rows.append(row_dict)
    return pd.DataFrame(rows)


def _style_master_dataframe(
    df: pd.DataFrame,
    highlight_driver: str = "ALL",
    today: date | None = None,
) -> Styler:
    """Applies semantic background colors to the 7-Vehicle Master Schedule table."""
    hl = (
        highlight_driver.strip().lower()
        if highlight_driver and highlight_driver != "ALL"
        else ""
    )
    van_cols = [c for c in df.columns if c.startswith(("Van ", "👥 Van "))]
    today_iso = (today or get_hub_today()).isoformat()

    def _style_row(row: pd.Series) -> list[str]:
        is_am = "Morning" in str(row.get("Shift Window", ""))
        is_today = str(row.get("Date", ""))[:10] == today_iso
        styles: list[str] = []
        for col in df.columns:
            val = str(row[col])
            if col == "Shift Window":
                if is_am:
                    styles.append(
                        "background-color: rgba(14, 165, 233, 0.18); color: #7dd3fc; font-weight: 700;"
                    )
                else:
                    styles.append(
                        "background-color: rgba(245, 158, 11, 0.18); color: #fcd34d; font-weight: 700;"
                    )
            elif col in van_cols:
                if "Grounded" in val:
                    styles.append(
                        "background-color: rgba(15, 23, 42, 0.45); color: #475569; font-style: italic;"
                    )
                elif "CALLED OUT" in val.upper():
                    styles.append(
                        "background-color: rgba(244, 63, 94, 0.28); color: #fda4af; font-weight: 800;"
                    )
                elif hl and _cell_matches_driver(val, hl):
                    styles.append(
                        "background-color: rgba(56, 189, 248, 0.40); color: #ffffff; font-weight: 800;"
                    )
                elif "OPEN" in val.upper():
                    styles.append(
                        "background-color: rgba(16, 185, 129, 0.22); color: #6ee7b7; font-weight: 800;"
                    )
                elif hl and not _cell_matches_driver(val, hl):
                    styles.append(
                        "background-color: rgba(15, 23, 42, 0.35); color: #475569;"
                    )
                else:
                    if is_am:
                        styles.append(
                            "background-color: rgba(14, 165, 233, 0.12); color: #e0f2fe; font-weight: 600;"
                        )
                    else:
                        styles.append(
                            "background-color: rgba(245, 158, 11, 0.12); color: #fef3c7; font-weight: 600;"
                        )
            elif is_today:
                styles.append(
                    "background-color: rgba(74, 222, 128, 0.22); color: #bbf7d0; font-weight: 800;"
                )
            else:
                styles.append("color: #cbd5e1; font-weight: 500;")
        return styles

    return df.style.apply(_style_row, axis=1)


def _build_visual_master_board_html(
    result: ScheduleResult,
    week_filter: int = 0,
    highlight_driver: str = "ALL",
    week_offset: int = 0,
    today: date | None = None,
    *,
    is_manager: bool | None = None,
    verified_driver_name: str | None = None,
) -> str:
    """Builds the high-contrast HTML dispatch matrix with today's row outline and D-003 call-out redaction."""
    eff_is_manager, eff_verified_driver = _resolve_master_board_viewer_context(
        is_manager=is_manager,
        verified_driver_name=verified_driver_name,
    )
    hl = (
        highlight_driver.strip().lower()
        if highlight_driver and highlight_driver != "ALL"
        else ""
    )
    freeze_cutoff = max(0, int(result.config.freeze_before_day_idx))
    today_iso = (today or get_hub_today()).isoformat()

    header_cells = ["<th>Week</th>", "<th>Day / Date</th>", "<th>Shift</th>"]
    for v_spec in result.fleet:
        status_dot = "🟢" if v_spec.is_active else "🔴"
        c_size = _get_vehicle_crew_size(v_spec, result=result)
        if c_size == 2:
            header_cells.append(
                f"<th>{status_dot} 👥 Van {html.escape(v_spec.vehicle_id)} (2-Crew)</th>"
            )
        else:
            header_cells.append(
                f"<th>{status_dot} Van {html.escape(v_spec.vehicle_id)}</th>"
            )

    body_rows: list[str] = []
    for day_idx, week_num, day_label, iso_date in result.cycle_dates.day_labels:
        if week_filter in (1, 2) and week_num != week_filter:
            continue
        is_locked_day = day_idx < freeze_cutoff
        is_today = iso_date[:10] == today_iso
        lock_icon = "🔒 " if is_locked_day else ""
        disp_wk = week_num + week_offset

        for s_idx, shift in enumerate(["Morning", "Afternoon"]):
            row_classes: list[str] = []
            if s_idx == 1:
                row_classes.append("day-separator")
            if is_today:
                row_classes.append("today-row")
                row_classes.append("today-row-am" if s_idx == 0 else "today-row-pm")
            row_class = " ".join(row_classes)
            shift_badge = (
                "<span class='pill-am' style='padding:3px 8px;border-radius:5px;font-size:0.74rem;font-weight:700;'>☀️ AM</span>"
                if shift == "Morning"
                else "<span class='pill-pm' style='padding:3px 8px;border-radius:5px;font-size:0.74rem;font-weight:700;'>🌇 PM</span>"
            )
            today_badge = (
                "<span class='today-pill'>TODAY</span>"
                if (is_today and s_idx == 0)
                else ""
            )
            day_color = "#dcfce7" if is_today else "#f8fafc"
            date_color = "#86efac" if is_today else "#64748b"
            cells = [
                f"<td style='color:#94a3b8;font-weight:700;'>W{disp_wk}</td>",
                (
                    f"<td><strong style='color:{day_color};'>{lock_icon}{html.escape(day_label)}</strong> "
                    f"<span style='color:{date_color};font-size:0.74rem;'>({html.escape(iso_date[5:])})</span>{today_badge}</td>"
                ),
                f"<td>{shift_badge}</td>",
            ]

            for v_spec in result.fleet:
                v_id = v_spec.vehicle_id
                c_size = _get_vehicle_crew_size(v_spec, result=result)
                drv1 = str(
                    result.grid_lookup.get((day_idx, v_id, shift), "UNASSIGNED")
                ).strip()
                if c_size == 2:
                    drv2 = str(
                        result.grid_lookup.get(
                            (day_idx, v_id, f"{shift}{SEAT_2_SUFFIX}"), "UNASSIGNED"
                        )
                    ).strip()
                    if (
                        drv1 == "GROUNDED"
                        or drv2 == "GROUNDED"
                        or (not v_spec.is_active_on_day(day_idx) and not is_locked_day)
                    ):
                        chip_html = (
                            "<div class='disp-chip disp-chip-grounded'>— Grounded</div>"
                        )
                    else:
                        s1_co = _is_called_out_cell(drv1)
                        s2_co = _is_called_out_cell(drv2)
                        s1_open = _is_open_or_unassigned_cell(drv1)
                        s2_open = _is_open_or_unassigned_cell(drv2)
                        p1_lbl = (
                            _format_callout_cell_label(
                                drv1,
                                is_manager=eff_is_manager,
                                verified_driver_name=eff_verified_driver,
                            )
                            if s1_co
                            else ("★ OPEN SEAT" if s1_open else drv1)
                        )
                        p2_lbl = (
                            _format_callout_cell_label(
                                drv2,
                                is_manager=eff_is_manager,
                                verified_driver_name=eff_verified_driver,
                            )
                            if s2_co
                            else ("★ OPEN SEAT" if s2_open else drv2)
                        )
                        pair_text = f"👥 {html.escape(p1_lbl)} + {html.escape(p2_lbl)}"
                        if s1_co or s2_co:
                            chip_html = (
                                "<div class='disp-chip' style='background:rgba(244,63,94,0.25);border:1px solid rgba(244,63,94,0.55);color:#fda4af;font-weight:800;'>"
                                f"{pair_text}</div>"
                            )
                        else:
                            if s1_open or s2_open:
                                base_cls = "disp-chip-open"
                            else:
                                base_cls = (
                                    "disp-chip-am"
                                    if shift == "Morning"
                                    else "disp-chip-pm"
                                )
                            if hl:
                                matches_pair = (not s1_open and drv1.lower() == hl) or (
                                    not s2_open and drv2.lower() == hl
                                )
                                extra_cls = (
                                    "disp-chip-highlight"
                                    if matches_pair
                                    else "disp-chip-dim"
                                )
                            else:
                                extra_cls = ""
                            chip_html = f"<div class='disp-chip {base_cls} {extra_cls}'>{pair_text}</div>"
                else:
                    if drv1 == "GROUNDED" or (
                        not v_spec.is_active_on_day(day_idx) and not is_locked_day
                    ):
                        chip_html = (
                            "<div class='disp-chip disp-chip-grounded'>— Grounded</div>"
                        )
                    elif _is_called_out_cell(drv1):
                        co_label = _format_callout_cell_label(
                            drv1,
                            is_manager=eff_is_manager,
                            verified_driver_name=eff_verified_driver,
                            html_single_seat=True,
                        )
                        chip_html = (
                            "<div class='disp-chip' style='background:rgba(244,63,94,0.25);border:1px solid rgba(244,63,94,0.55);color:#fda4af;font-weight:800;'>"
                            f"{html.escape(co_label)}</div>"
                        )
                    elif drv1.upper().startswith("OPEN") or drv1.upper().startswith(
                        "UNASSIGNED"
                    ):
                        chip_html = (
                            "<div class='disp-chip disp-chip-open'>★ OPEN SHIFT</div>"
                        )
                    else:
                        base_cls = (
                            "disp-chip-am" if shift == "Morning" else "disp-chip-pm"
                        )
                        if hl:
                            extra_cls = (
                                "disp-chip-highlight"
                                if drv1.lower() == hl
                                else "disp-chip-dim"
                            )
                        else:
                            extra_cls = ""
                        chip_html = (
                            f"<div class='disp-chip {base_cls} {extra_cls}'>"
                            f"👤 {html.escape(drv1)}</div>"
                        )
                cells.append(f"<td>{chip_html}</td>")

            body_rows.append(f"<tr class='{row_class}'>{''.join(cells)}</tr>")

    return (
        "<div class='master-board-wrap'>"
        "<table class='master-dispatch-table'>"
        f"<thead><tr>{''.join(header_cells)}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table></div>"
    )


def _render_visual_master_board_html(
    result: ScheduleResult,
    week_filter: int = 0,
    highlight_driver: str = "ALL",
    week_offset: int = 0,
    today: date | None = None,
    *,
    is_manager: bool | None = None,
    verified_driver_name: str | None = None,
) -> None:
    """Renders a high-contrast HTML dispatch matrix with pill badges for every vehicle & shift."""
    table_html = _build_visual_master_board_html(
        result,
        week_filter=week_filter,
        highlight_driver=highlight_driver,
        week_offset=week_offset,
        today=today,
        is_manager=is_manager,
        verified_driver_name=verified_driver_name,
    )
    st.markdown(table_html, unsafe_allow_html=True)


@dataclass(slots=True, frozen=True)
class _RenderedBoardBlock:
    """Rendered interactive board block paired with any fresh event emitted this rerun."""

    block_id: str
    block_res: ScheduleResult
    dialog_key_prefix: str
    event: InteractiveBoardEvent | None


def _render_visual_board_for_block(
    block_res: ScheduleResult,
    *,
    auth_ctx: AuthContext,
    component_mode: BoardMode | None,
    edit_target: BoardEditTarget | None = None,
    allow_quick_log_attendance: bool = False,
    block_label: str,
    is_primary: bool,
    week_filter: int,
    week_offset: int,
    highlight_driver: str,
    today: date,
    is_manager: bool,
    verified_driver_name: str | None,
    all_blocks: list[tuple[str, str, ScheduleResult, bool]],
    db_degraded: bool,
    version_token: str | None,
    component_key: str,
) -> InteractiveBoardEvent | None:
    """Renders either the static HTML board or the bidirectional interactive board component."""
    if component_mode is None:
        _render_visual_master_board_html(
            block_res,
            week_filter=week_filter,
            highlight_driver=highlight_driver,
            week_offset=week_offset,
            today=today,
            is_manager=is_manager,
            verified_driver_name=verified_driver_name,
        )
        return None

    fallback_html = _build_visual_master_board_html(
        block_res,
        week_filter=week_filter,
        highlight_driver=highlight_driver,
        week_offset=week_offset,
        today=today,
        is_manager=is_manager,
        verified_driver_name=verified_driver_name,
    )
    payload = build_board_payload(
        block_res,
        auth_context=auth_ctx,
        board_mode=component_mode,
        edit_target=edit_target,
        allow_quick_log_attendance=allow_quick_log_attendance,
        week_filter=week_filter,
        week_offset=week_offset,
        highlight_driver=highlight_driver,
        block_label=block_label,
        is_primary=is_primary,
        today=today,
        all_blocks=all_blocks,
        db_read_error=db_degraded,
        version_token=version_token,
    )
    return render_interactive_board(
        payload,
        key=component_key,
        fallback_html=fallback_html,
    )


def _dispatch_board_events_and_dialogs(
    rendered_blocks: Sequence[_RenderedBoardBlock],
    *,
    master_mode: MasterBoardMode,
    is_manager: bool,
    verified_driver_name: str | None,
    all_blocks: list[tuple[str, str, ScheduleResult, bool]],
    db_degraded: bool,
    version_token: str | None,
    flash_notice_target: str,
    on_draft_save_event: Callable[[InteractiveBoardSaveEvent], None] | None,
) -> None:
    """
    Processes fresh component events across all rendered blocks BEFORE considering any
    pending modal, enforcing at most one `@st.dialog` invocation per Streamlit rerun and
    preventing stuck `PENDING_*` reopen loops after `×`/Escape dismissal (`High #3`).
    """
    if db_degraded or not rendered_blocks:
        return

    if master_mode == "manager_draft_edit":
        if is_manager and on_draft_save_event is not None:
            for blk in rendered_blocks:
                if isinstance(blk.event, InteractiveBoardSaveEvent):
                    on_draft_save_event(blk.event)
        return

    if master_mode == "driver_pickup":
        fresh_pickup: tuple[_RenderedBoardBlock, InteractiveBoardPickupEvent] | None = (
            None
        )
        for blk in rendered_blocks:
            if isinstance(blk.event, InteractiveBoardPickupEvent):
                fresh_pickup = (blk, blk.event)

        if fresh_pickup is not None:
            blk, pickup_ev = fresh_pickup
            st.session_state.pop(PENDING_LIVE_EDIT_KEY, None)
            st.session_state.pop(_pickup_conflict_key(blk.dialog_key_prefix), None)
            # Only retain pending pickup state across full reruns while an unverified Driver
            # is inside `_render_driver_pin_gate` (which calls `st.rerun()` after PIN unlock).
            if not is_manager and not verified_driver_name:
                st.session_state[PENDING_PICKUP_EVENT_KEY] = {
                    "block_id": blk.block_id,
                    "slot": pickup_ev.slot,
                    "flash_notice_target": flash_notice_target,
                    "awaiting_pin": True,
                }
            else:
                st.session_state.pop(PENDING_PICKUP_EVENT_KEY, None)
            open_shift_pickup_dialog(
                blk.block_res,
                pickup_ev.slot,
                published_blocks=all_blocks,
                key_prefix=blk.dialog_key_prefix,
                flash_notice_target=flash_notice_target,
            )
            return

        pending_pickup = st.session_state.pop(PENDING_PICKUP_EVENT_KEY, None)
        if (
            isinstance(pending_pickup, dict)
            and pending_pickup.get("slot") is not None
            and (bool(verified_driver_name) or is_manager)
        ):
            target_block_id = pending_pickup.get("block_id")
            for blk in rendered_blocks:
                if blk.block_id == target_block_id:
                    open_shift_pickup_dialog(
                        blk.block_res,
                        pending_pickup["slot"],
                        published_blocks=all_blocks,
                        key_prefix=blk.dialog_key_prefix,
                        flash_notice_target=str(
                            pending_pickup.get("flash_notice_target")
                            or flash_notice_target
                        ),
                    )
                    return
        return

    if master_mode == "manager_live_edit" and is_manager:
        fresh_save: tuple[_RenderedBoardBlock, InteractiveBoardSaveEvent] | None = None
        fresh_attendance: (
            tuple[_RenderedBoardBlock, InteractiveBoardAttendanceEvent] | None
        ) = None
        for blk in rendered_blocks:
            if isinstance(blk.event, InteractiveBoardSaveEvent):
                fresh_save = (blk, blk.event)
            elif isinstance(blk.event, InteractiveBoardAttendanceEvent):
                fresh_attendance = (blk, blk.event)

        if fresh_save is not None:
            blk, save_ev = fresh_save
            st.session_state.pop(PENDING_LIVE_EDIT_KEY, None)
            st.session_state.pop(PENDING_PICKUP_EVENT_KEY, None)
            st.session_state.pop(PENDING_ATTENDANCE_EVENT_KEY, None)
            st.session_state.pop(_live_edit_conflict_key(blk.dialog_key_prefix), None)
            live_edit_review_dialog(
                blk.block_res,
                save_ev.edits,
                block_id=blk.block_id,
                expected_version_token=save_ev.version_token or version_token,
                published_blocks=all_blocks,
                key_prefix=blk.dialog_key_prefix,
                flash_notice_target=flash_notice_target,
            )
            return

        if fresh_attendance is not None:
            blk, att_ev = fresh_attendance
            st.session_state.pop(PENDING_LIVE_EDIT_KEY, None)
            st.session_state.pop(PENDING_PICKUP_EVENT_KEY, None)
            st.session_state.pop(PENDING_ATTENDANCE_EVENT_KEY, None)
            attendance_quick_log_dialog(
                blk.block_res,
                att_ev,
                published_blocks=all_blocks,
                key_prefix=blk.dialog_key_prefix,
                flash_notice_target=flash_notice_target,
            )
            return

        # Consume any stale pending live-edit or attendance state without reopening dismissed modals.
        st.session_state.pop(PENDING_LIVE_EDIT_KEY, None)
        st.session_state.pop(PENDING_ATTENDANCE_EVENT_KEY, None)


def _render_master_schedule_section(
    res: ScheduleResult | None = None,
    cd: CycleDateConfig | None = None,
    key_prefix: str = "master",
    additional_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    published_blocks: list[tuple[str, str, ScheduleResult, bool]] | None = None,
    today: date | None = None,
    *,
    is_manager: bool | None = None,
    verified_driver_name: str | None = None,
    board_mode: MasterBoardMode = "read_only",
    version_token: str | None = None,
    on_draft_save_event: Callable[[InteractiveBoardSaveEvent], None] | None = None,
) -> None:
    """Renders the 7-Vehicle Master Schedule with single-block or multi-block stacked support."""
    auth_ctx = get_current_auth_context()
    if not auth_ctx.has_app_access:
        st.warning(
            "Shared app access passcode verification is required to view schedules."
        )
        return

    flash_notice = st.session_state.pop(board_flash_notice_key(key_prefix), None)
    if isinstance(flash_notice, str) and flash_notice.strip():
        st.success(flash_notice)

    # Defense-in-depth: never allow a non-Manager session to escalate to Manager attribution or edit mode.
    requested_manager = (
        auth_ctx.is_manager
        if is_manager is None
        else (bool(is_manager) and auth_ctx.is_manager)
    )
    eff_is_manager, eff_verified_driver = _resolve_master_board_viewer_context(
        is_manager=requested_manager,
        verified_driver_name=verified_driver_name if auth_ctx.is_manager else None,
    )
    eff_board_mode: MasterBoardMode = board_mode
    if (
        eff_board_mode in ("manager_live_edit", "manager_draft_edit")
        and not eff_is_manager
    ):
        eff_board_mode = "read_only"

    db_degraded = bool(st.session_state.get("db_read_error", False))
    res = res if res is not None else st.session_state.schedule_result
    cd = cd if cd is not None else res.cycle_dates
    active_today = today or get_hub_today()
    blocks_arg = (
        additional_blocks if additional_blocks is not None else published_blocks
    )
    blocks_list: list[tuple[str, str, ScheduleResult, bool]] = (
        blocks_arg
        if blocks_arg and len(blocks_arg) > 1
        else [(cd.week1_start.isoformat(), f"Cycle: {cd.window_summary}", res, True)]
    )
    coverage_summary = analyze_published_block_coverage(blocks_list)
    if eff_is_manager:
        if coverage_summary.warning_message:
            st.warning(f"⚠️ {coverage_summary.warning_message}")
    elif coverage_summary.driver_notice:
        st.warning(f"⚠️ {coverage_summary.driver_notice}")

    if len(blocks_list) == 1:
        w1_lbl = f"Week 1 ({cd.week1_start.strftime('%b %d')} – {cd.week1_end.strftime('%b %d')})"
        w2_lbl = f"Week 2 ({cd.week2_start.strftime('%b %d')} – {cd.week2_end.strftime('%b %d')})"
        window_opts = ["Full 2-Week Schedule", w1_lbl, w2_lbl]
    else:
        if coverage_summary.is_contiguous:
            all_blocks_opt = (
                f"All Published Weeks ({coverage_summary.coverage_label} Stacked)"
            )
        else:
            all_blocks_opt = (
                f"All Published Blocks ({coverage_summary.coverage_label}"
                f"{coverage_summary.short_status_suffix})"
            )
        window_opts = [all_blocks_opt]
        for idx, (_, _, b_res, _) in enumerate(blocks_list, start=1):
            window_opts.append(f"Block {idx} ({b_res.cycle_dates.window_summary})")

    ctrl_col1, ctrl_col2, ctrl_col3 = st.columns([1.45, 1.05, 0.95])
    with ctrl_col1:
        view_mode = st.radio(
            "Cycle Window",
            window_opts,
            horizontal=True,
            key=f"{key_prefix}_master_week_radio",
        )
    with ctrl_col2:
        if eff_is_manager:
            # Manager Mode may highlight active drivers plus any preserved former drivers on the board.
            hl_driver_names: dict[str, str] = {
                d.name.strip().lower(): d.name for d in res.driver_profiles
            }
            for _, _, b_res, _ in blocks_list:
                for b_drv in b_res.driver_profiles:
                    hl_driver_names.setdefault(b_drv.name.strip().lower(), b_drv.name)
                for g_drv in _collect_grid_driver_shift_votes(b_res.grid_lookup):
                    hl_driver_names.setdefault(g_drv.strip().lower(), g_drv)
            driver_opts = ["ALL"] + sorted(hl_driver_names.values())
        else:
            # Driver View dropdown is strictly limited to active roster drivers (zero removed/called-out leaks).
            session_roster = list(st.session_state.get("drivers") or [])
            active_roster = (
                [
                    d
                    for d in session_roster
                    if str(d.status).strip().lower() != "inactive"
                ]
                if session_roster
                else [
                    d
                    for d in res.driver_profiles
                    if str(d.status).strip().lower() != "inactive"
                ]
            )
            driver_opts = ["ALL"] + sorted({d.name for d in active_roster})
        hl_driver_raw = st.selectbox(
            "🔍 Highlight Driver Across All Vans",
            options=driver_opts,
            format_func=lambda x: (
                "All Drivers (Standard View)" if x == "ALL" else f"🎯 Highlight {x}"
            ),
            key=f"{key_prefix}_master_hl_driver",
        )
        hl_driver = str(hl_driver_raw or "ALL")
    with ctrl_col3:
        display_style = st.radio(
            "Display Format",
            ["🎨 Visual Dispatch Board", "📊 Color-Coded Grid"],
            horizontal=True,
            key=f"{key_prefix}_master_display_mode",
        )

    if eff_is_manager and hl_driver != "ALL":
        canonical_key = resolve_scheduler_scorecard_driver_key(hl_driver)
        shortcut_key_suffix = canonical_key if canonical_key is not None else "invalid"
        render_manager_scorecard_shortcut_button(
            hl_driver,
            source="Master Schedule Board",
            button_key=f"perf_master_open_scorecard_{key_prefix}_{shortcut_key_suffix}",
            auth_context=auth_ctx,
            db_degraded=db_degraded,
        )

    component_mode: BoardMode | None = None
    active_edit_target: BoardEditTarget | None = None
    allow_quick_log_attendance: bool = False
    active_version_token = version_token

    if eff_board_mode == "driver_pickup":
        component_mode = "driver_pickup"
        if db_degraded:
            st.caption(
                "⚠️ Open-shift tap-to-pick-up is disabled while PostgreSQL is in read-only mode."
            )
    elif eff_board_mode == "manager_live_edit" and eff_is_manager:
        live_sync_notice_key = f"{key_prefix}_live_edit_sync_notice"
        live_sync_notice = st.session_state.pop(live_sync_notice_key, None)
        if isinstance(live_sync_notice, str) and live_sync_notice.strip():
            st.info(live_sync_notice)

        prev_toggle_key = f"{key_prefix}_live_edit_was_enabled"
        was_live_edit_enabled = bool(st.session_state.get(prev_toggle_key, False))
        live_edit_enabled = st.toggle(
            "✏️ Edit Live Schedule",
            value=False,
            disabled=db_degraded,
            key=f"{key_prefix}_live_edit_toggle",
        )
        if not live_edit_enabled or db_degraded:
            st.session_state[prev_toggle_key] = False
            if not db_degraded:
                component_mode = "read_only"
                active_edit_target = "live"
                allow_quick_log_attendance = True
        else:
            if active_version_token is None:
                raw_sync_token = st.session_state.get("_published_schedule_sync_token")
                cached_token = (
                    raw_sync_token.strip()
                    if isinstance(raw_sync_token, str) and raw_sync_token.strip()
                    else None
                )
                if not was_live_edit_enabled or cached_token is None:
                    # On toggle-ON (or missing snapshot token), probe DB freshness once and
                    # auto-sync stale sessions with a notice before enabling edits.
                    try:
                        latest_token = run_async(
                            get_live_schedule_version_token(auth_context=auth_ctx)
                        )
                    except AuthorizationError:
                        raise
                    except (
                        SQLAlchemyError,
                        DatabaseConfigurationError,
                        OSError,
                        TimeoutError,
                        RuntimeError,
                    ):
                        logger.exception("Failed to read live schedule version token.")
                        st.warning(
                            "Unable to verify live schedule revision right now; showing read-only board."
                        )
                        st.session_state[prev_toggle_key] = False
                        live_edit_enabled = False
                    else:
                        if latest_token is None:
                            st.warning(
                                "Live schedule revision could not be confirmed; showing read-only board."
                            )
                            st.session_state[prev_toggle_key] = False
                            live_edit_enabled = False
                        elif latest_token != cached_token:
                            try:
                                _refresh_session_cache_from_db(
                                    auth_context=auth_ctx,
                                    published_version_token=latest_token,
                                    raise_on_primary_error=True,
                                )
                            except AuthorizationError:
                                raise
                            except (
                                SQLAlchemyError,
                                DatabaseConfigurationError,
                                OSError,
                                TimeoutError,
                                RuntimeError,
                            ):
                                logger.exception(
                                    "Failed to auto-sync stale live schedule before enabling edit mode."
                                )
                                st.warning(
                                    "Live schedule changed in another session and could not be reloaded right now; showing read-only board."
                                )
                                st.session_state[prev_toggle_key] = False
                                live_edit_enabled = False
                            else:
                                st.session_state[prev_toggle_key] = True
                                st.session_state[live_sync_notice_key] = (
                                    "🔄 Live schedule was updated in another session and has been "
                                    "synced to the latest published version before enabling edit mode."
                                )
                                st.rerun()
                                return
                        else:
                            active_version_token = cached_token
                else:
                    # Already in live-edit mode: keep the hydrated snapshot token paired with `block_res`
                    # so concurrent DB updates fail closed with `BoardConflictError`.
                    active_version_token = cached_token

            if live_edit_enabled:
                st.session_state[prev_toggle_key] = True
                component_mode = "manager_edit"
                active_edit_target = "live"
                allow_quick_log_attendance = True
                st.caption(
                    "Drag drivers between slots or from the roster rail (or tap source → target on mobile). "
                    "Drop onto a `CALLED OUT` cell to backfill while preserving the persistent call-out ledger."
                )
    elif eff_board_mode == "manager_draft_edit" and eff_is_manager:
        component_mode = "read_only" if db_degraded else "manager_edit"
        active_edit_target = "draft" if component_mode == "manager_edit" else None
        if db_degraded:
            st.caption(
                "⚠️ Draft drag-and-drop editing is disabled while PostgreSQL is in read-only mode."
            )

    if len(blocks_list) == 1:
        b_id, b_lbl, b_res, is_prim = blocks_list[0]
        wf = 0 if "Full" in view_mode else (1 if "Week 1" in view_mode else 2)
        if "Visual" in display_style:
            block_event = _render_visual_board_for_block(
                b_res,
                auth_ctx=auth_ctx,
                component_mode=component_mode,
                edit_target=active_edit_target,
                allow_quick_log_attendance=allow_quick_log_attendance,
                block_label=b_lbl,
                is_primary=is_prim,
                week_filter=wf,
                week_offset=0,
                highlight_driver=hl_driver,
                today=active_today,
                is_manager=eff_is_manager,
                verified_driver_name=eff_verified_driver,
                all_blocks=blocks_list,
                db_degraded=db_degraded,
                version_token=active_version_token,
                component_key=f"{key_prefix}_iboard_0_{b_id}",
            )
            _dispatch_board_events_and_dialogs(
                [
                    _RenderedBoardBlock(
                        block_id=b_id,
                        block_res=b_res,
                        dialog_key_prefix=f"{key_prefix}_dlg_0",
                        event=block_event,
                    )
                ],
                master_mode=eff_board_mode,
                is_manager=eff_is_manager,
                verified_driver_name=eff_verified_driver,
                all_blocks=blocks_list,
                db_degraded=db_degraded,
                version_token=active_version_token,
                flash_notice_target=key_prefix,
                on_draft_save_event=on_draft_save_event,
            )
        else:
            master_df = _build_master_dataframe(
                res,
                week_filter=wf,
                today=active_today,
                is_manager=eff_is_manager,
                verified_driver_name=eff_verified_driver,
            )
            st.dataframe(
                _style_master_dataframe(
                    master_df, highlight_driver=hl_driver, today=active_today
                ),
                width="stretch",
                hide_index=True,
                height=600,
            )
    else:
        selected_blocks: list[tuple[int, str, str, ScheduleResult, bool]] = []
        for idx, (b_id, b_lbl, b_res, is_prim) in enumerate(blocks_list):
            if view_mode.startswith(f"Block {idx + 1} "):
                selected_blocks = [(idx, b_id, b_lbl, b_res, is_prim)]
                break
        if not selected_blocks:
            selected_blocks = [
                (idx, b_id, b_lbl, b_res, is_prim)
                for idx, (b_id, b_lbl, b_res, is_prim) in enumerate(blocks_list)
            ]

        if "Visual" in display_style:
            rendered_blocks: list[_RenderedBoardBlock] = []
            for idx, b_id, b_lbl, b_res, is_prim in selected_blocks:
                wk_offset = idx * 2
                cls_extra = "" if is_prim else "stacked"
                role_tag = classify_block_role_badge(
                    b_res.cycle_dates,
                    is_primary=is_prim,
                    today=active_today,
                )
                st.markdown(
                    f"""
                    <div class="block-banner-card {cls_extra}">
                        <div>
                            <div class="block-banner-title">📅 Block {idx + 1}: {html.escape(b_res.cycle_dates.window_summary)} (Weeks {wk_offset + 1}–{wk_offset + 2})</div>
                            <div class="block-banner-sub">{html.escape(b_lbl)}</div>
                        </div>
                        <span class="hub-pill {"hub-pill-cycle" if is_prim else "hub-pill-multiblock"}">{role_tag}</span>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
                block_event = _render_visual_board_for_block(
                    b_res,
                    auth_ctx=auth_ctx,
                    component_mode=component_mode,
                    edit_target=active_edit_target,
                    allow_quick_log_attendance=allow_quick_log_attendance,
                    block_label=b_lbl,
                    is_primary=is_prim,
                    week_filter=0,
                    week_offset=wk_offset,
                    highlight_driver=hl_driver,
                    today=active_today,
                    is_manager=eff_is_manager,
                    verified_driver_name=eff_verified_driver,
                    all_blocks=blocks_list,
                    db_degraded=db_degraded,
                    version_token=active_version_token,
                    component_key=f"{key_prefix}_iboard_{idx}_{b_id}",
                )
                rendered_blocks.append(
                    _RenderedBoardBlock(
                        block_id=b_id,
                        block_res=b_res,
                        dialog_key_prefix=f"{key_prefix}_dlg_{idx}",
                        event=block_event,
                    )
                )
            _dispatch_board_events_and_dialogs(
                rendered_blocks,
                master_mode=eff_board_mode,
                is_manager=eff_is_manager,
                verified_driver_name=eff_verified_driver,
                all_blocks=blocks_list,
                db_degraded=db_degraded,
                version_token=active_version_token,
                flash_notice_target=key_prefix,
                on_draft_save_event=on_draft_save_event,
            )
        else:
            dfs = [
                _build_master_dataframe(
                    b_res,
                    week_filter=0,
                    week_offset=idx * 2,
                    block_tag=f"B{idx + 1}: {b_res.cycle_dates.window_summary}",
                    today=active_today,
                    is_manager=eff_is_manager,
                    verified_driver_name=eff_verified_driver,
                )
                for idx, _, _, b_res, _ in selected_blocks
            ]
            combined_df = pd.concat(dfs, ignore_index=True)
            st.dataframe(
                _style_master_dataframe(
                    combined_df, highlight_driver=hl_driver, today=active_today
                ),
                width="stretch",
                hide_index=True,
                height=650,
            )
