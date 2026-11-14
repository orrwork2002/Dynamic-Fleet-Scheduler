from __future__ import annotations
import html
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd
from pandas.io.formats.style import Styler
import streamlit as st
from src.models import (
    SEAT_1_SUFFIX,
    SEAT_2_SUFFIX,
    CycleDateConfig,
    ScheduleResult,
    _extract_called_out_driver,
    _get_vehicle_crew_size,
    _is_called_out_cell,
    _is_open_or_unassigned_cell,
    _parse_shift_and_seat,
    _shift_key_for_seat,
)
from src.excel_exporter import _export_schedule_to_excel_crew_aware
from src.schedule_manager import _get_published_schedule_blocks


def _build_master_dataframe(
    result: ScheduleResult,
    week_filter: int = 0,
    week_offset: int = 0,
    block_tag: str = "",
) -> pd.DataFrame:
    """
    Builds the 7-Vehicle Master Schedule grid with support for Solo (`Crew Size = 1`),
    2-Person Crew (`Crew Size = 2`, displaying `👥 Driver 1 + Driver 2`), and `🚨 CALLED OUT` badges.
    """
    rows = []
    freeze_cutoff = max(0, int(result.config.freeze_before_day_idx))
    for day_idx, week_num, day_label, iso_date in result.cycle_dates.day_labels:
        if week_filter in (1, 2) and week_num != week_filter:
            continue
        is_locked_day = day_idx < freeze_cutoff
        disp_week_num = week_num + week_offset
        for shift in ["Morning", "Afternoon"]:
            row_dict: Dict[str, Any] = {}
            if block_tag:
                row_dict["Schedule Block"] = block_tag
            row_dict.update(
                {
                    "Week": f"W{disp_week_num}",
                    "Day": f"🔒 {day_label}" if is_locked_day else day_label,
                    "Date": iso_date,
                    "Shift Window": "☀️ Morning" if shift == "Morning" else "🌇 Afternoon",
                }
            )
            for v_spec in result.fleet:
                v_id = v_spec.vehicle_id
                c_size = _get_vehicle_crew_size(v_spec, result=result)
                col_name = f"👥 Van {v_id} (2-Crew)" if c_size == 2 else f"Van {v_id}"
                drv1 = str(result.grid_lookup.get((day_idx, v_id, shift), "UNASSIGNED")).strip()
                if c_size == 2:
                    drv2 = str(
                        result.grid_lookup.get((day_idx, v_id, f"{shift}{SEAT_2_SUFFIX}"), "UNASSIGNED")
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
                            f"🚨 CALLED OUT ({_extract_called_out_driver(drv1)})"
                            if _is_called_out_cell(drv1)
                            else ("★ OPEN SEAT" if s1_open else drv1)
                        )
                        p2_lbl = (
                            f"🚨 CALLED OUT ({_extract_called_out_driver(drv2)})"
                            if _is_called_out_cell(drv2)
                            else ("★ OPEN SEAT" if s2_open else drv2)
                        )
                        row_dict[col_name] = f"👥 {p1_lbl} + {p2_lbl}"
                else:
                    if drv1 == "GROUNDED" or (not v_spec.is_active_on_day(day_idx) and not is_locked_day):
                        row_dict[col_name] = "— Grounded"
                    elif _is_called_out_cell(drv1):
                        row_dict[col_name] = f"🚨 CALLED OUT ({_extract_called_out_driver(drv1)})"
                    elif drv1.upper().startswith("OPEN") or drv1.upper().startswith("UNASSIGNED"):
                        row_dict[col_name] = "★ OPEN SHIFT"
                    else:
                        row_dict[col_name] = drv1
            rows.append(row_dict)
    return pd.DataFrame(rows)


def _style_master_dataframe(df: pd.DataFrame, highlight_driver: str = "ALL") -> Styler:
    """Applies semantic background colors to the 7-Vehicle Master Schedule table."""
    hl = highlight_driver.strip().lower() if highlight_driver and highlight_driver != "ALL" else ""
    van_cols = [c for c in df.columns if c.startswith("Van ") or c.startswith("👥 Van ")]

    def _cell_matches_driver(cell_str: str, target_hl: str) -> bool:
        if not target_hl:
            return False
        cleaned = cell_str.replace("👥", "").strip()
        parts = [p.strip().lower() for p in cleaned.split("+")]
        return target_hl in parts or cleaned.lower() == target_hl or target_hl in cleaned.lower()

    def _style_row(row: pd.Series) -> List[str]:
        is_am = "Morning" in str(row.get("Shift Window", ""))
        styles: List[str] = []
        for col in df.columns:
            val = str(row[col])
            if col == "Shift Window":
                if is_am:
                    styles.append("background-color: rgba(14, 165, 233, 0.18); color: #7dd3fc; font-weight: 700;")
                else:
                    styles.append("background-color: rgba(245, 158, 11, 0.18); color: #fcd34d; font-weight: 700;")
            elif col in van_cols:
                if "Grounded" in val:
                    styles.append("background-color: rgba(15, 23, 42, 0.45); color: #475569; font-style: italic;")
                elif "CALLED OUT" in val.upper():
                    styles.append("background-color: rgba(244, 63, 94, 0.28); color: #fda4af; font-weight: 800;")
                elif hl and _cell_matches_driver(val, hl):
                    styles.append("background-color: rgba(56, 189, 248, 0.40); color: #ffffff; font-weight: 800;")
                elif "OPEN" in val.upper():
                    styles.append("background-color: rgba(16, 185, 129, 0.22); color: #6ee7b7; font-weight: 800;")
                elif hl and not _cell_matches_driver(val, hl):
                    styles.append("background-color: rgba(15, 23, 42, 0.35); color: #475569;")
                else:
                    if is_am:
                        styles.append("background-color: rgba(14, 165, 233, 0.12); color: #e0f2fe; font-weight: 600;")
                    else:
                        styles.append("background-color: rgba(245, 158, 11, 0.12); color: #fef3c7; font-weight: 600;")
            else:
                styles.append("color: #cbd5e1; font-weight: 500;")
        return styles

    return df.style.apply(_style_row, axis=1)


def _render_visual_master_board_html(
    result: ScheduleResult,
    week_filter: int = 0,
    highlight_driver: str = "ALL",
    week_offset: int = 0,
) -> None:
    """Renders a high-contrast HTML dispatch matrix with pill badges for every vehicle & shift."""
    hl = highlight_driver.strip().lower() if highlight_driver and highlight_driver != "ALL" else ""
    freeze_cutoff = max(0, int(result.config.freeze_before_day_idx))

    header_cells = ["<th>Week</th>", "<th>Day / Date</th>", "<th>Shift</th>"]
    for v_spec in result.fleet:
        status_dot = "🟢" if v_spec.is_active else "🔴"
        c_size = _get_vehicle_crew_size(v_spec, result=result)
        if c_size == 2:
            header_cells.append(
                f"<th>{status_dot} 👥 Van {html.escape(v_spec.vehicle_id)} (2-Crew)</th>"
            )
        else:
            header_cells.append(f"<th>{status_dot} Van {html.escape(v_spec.vehicle_id)}</th>")

    body_rows: List[str] = []
    for day_idx, week_num, day_label, iso_date in result.cycle_dates.day_labels:
        if week_filter in (1, 2) and week_num != week_filter:
            continue
        is_locked_day = day_idx < freeze_cutoff
        lock_icon = "🔒 " if is_locked_day else ""
        disp_wk = week_num + week_offset

        for s_idx, shift in enumerate(["Morning", "Afternoon"]):
            row_class = "day-separator" if s_idx == 1 else ""
            shift_badge = (
                "<span class='pill-am' style='padding:3px 8px;border-radius:5px;font-size:0.74rem;font-weight:700;'>☀️ AM</span>"
                if shift == "Morning"
                else "<span class='pill-pm' style='padding:3px 8px;border-radius:5px;font-size:0.74rem;font-weight:700;'>🌇 PM</span>"
            )
            cells = [
                f"<td style='color:#94a3b8;font-weight:700;'>W{disp_wk}</td>",
                f"<td><strong style='color:#f8fafc;'>{lock_icon}{html.escape(day_label)}</strong> "
                f"<span style='color:#64748b;font-size:0.74rem;'>({html.escape(iso_date[5:])})</span></td>",
                f"<td>{shift_badge}</td>",
            ]

            for v_spec in result.fleet:
                v_id = v_spec.vehicle_id
                c_size = _get_vehicle_crew_size(v_spec, result=result)
                drv1 = str(result.grid_lookup.get((day_idx, v_id, shift), "UNASSIGNED")).strip()
                if c_size == 2:
                    drv2 = str(
                        result.grid_lookup.get((day_idx, v_id, f"{shift}{SEAT_2_SUFFIX}"), "UNASSIGNED")
                    ).strip()
                    if (
                        drv1 == "GROUNDED"
                        or drv2 == "GROUNDED"
                        or (not v_spec.is_active_on_day(day_idx) and not is_locked_day)
                    ):
                        chip_html = "<div class='disp-chip disp-chip-grounded'>— Grounded</div>"
                    else:
                        s1_co = _is_called_out_cell(drv1)
                        s2_co = _is_called_out_cell(drv2)
                        s1_open = _is_open_or_unassigned_cell(drv1)
                        s2_open = _is_open_or_unassigned_cell(drv2)
                        p1_lbl = (
                            f"🚨 CALLED OUT ({_extract_called_out_driver(drv1)})"
                            if s1_co
                            else ("★ OPEN SEAT" if s1_open else drv1)
                        )
                        p2_lbl = (
                            f"🚨 CALLED OUT ({_extract_called_out_driver(drv2)})"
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
                                base_cls = "disp-chip-am" if shift == "Morning" else "disp-chip-pm"
                            if hl:
                                matches_pair = (not s1_open and drv1.lower() == hl) or (
                                    not s2_open and drv2.lower() == hl
                                )
                                extra_cls = "disp-chip-highlight" if matches_pair else "disp-chip-dim"
                            else:
                                extra_cls = ""
                            chip_html = f"<div class='disp-chip {base_cls} {extra_cls}'>{pair_text}</div>"
                else:
                    if drv1 == "GROUNDED" or (not v_spec.is_active_on_day(day_idx) and not is_locked_day):
                        chip_html = "<div class='disp-chip disp-chip-grounded'>— Grounded</div>"
                    elif _is_called_out_cell(drv1):
                        co_name = _extract_called_out_driver(drv1)
                        chip_html = (
                            "<div class='disp-chip' style='background:rgba(244,63,94,0.25);border:1px solid rgba(244,63,94,0.55);color:#fda4af;font-weight:800;'>"
                            f"🚨 CALLED OUT: {html.escape(co_name)}</div>"
                        )
                    elif drv1.upper().startswith("OPEN") or drv1.upper().startswith("UNASSIGNED"):
                        chip_html = "<div class='disp-chip disp-chip-open'>★ OPEN SHIFT</div>"
                    else:
                        base_cls = "disp-chip-am" if shift == "Morning" else "disp-chip-pm"
                        if hl:
                            extra_cls = "disp-chip-highlight" if drv1.lower() == hl else "disp-chip-dim"
                        else:
                            extra_cls = ""
                        chip_html = (
                            f"<div class='disp-chip {base_cls} {extra_cls}'>"
                            f"👤 {html.escape(drv1)}</div>"
                        )
                cells.append(f"<td>{chip_html}</td>")

            body_rows.append(f"<tr class='{row_class}'>{''.join(cells)}</tr>")

    table_html = (
        "<div class='master-board-wrap'>"
        "<table class='master-dispatch-table'>"
        f"<thead><tr>{''.join(header_cells)}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table></div>"
    )
    st.markdown(table_html, unsafe_allow_html=True)


def _render_master_schedule_section(
    res: Optional[ScheduleResult] = None,
    cd: Optional[CycleDateConfig] = None,
    key_prefix: str = "master",
    additional_blocks: Optional[List[Tuple[str, str, ScheduleResult, bool]]] = None,
    published_blocks: Optional[List[Tuple[str, str, ScheduleResult, bool]]] = None,
) -> None:
    """Renders the 7-Vehicle Master Schedule with single-block or multi-block stacked support."""
    res = res if res is not None else st.session_state.schedule_result
    cd = cd if cd is not None else res.cycle_dates
    blocks_arg = additional_blocks if additional_blocks is not None else published_blocks
    blocks_list: List[Tuple[str, str, ScheduleResult, bool]] = (
        blocks_arg
        if blocks_arg and len(blocks_arg) > 1
        else [(cd.week1_start.isoformat(), f"Cycle: {cd.window_summary}", res, True)]
    )

    if len(blocks_list) == 1:
        w1_lbl = f"Week 1 ({cd.week1_start.strftime('%b %d')} – {cd.week1_end.strftime('%b %d')})"
        w2_lbl = f"Week 2 ({cd.week2_start.strftime('%b %d')} – {cd.week2_end.strftime('%b %d')})"
        window_opts = ["Full 2-Week Schedule", w1_lbl, w2_lbl]
    else:
        total_wks = len(blocks_list) * 2
        window_opts = [f"All Published Weeks ({total_wks} Weeks Stacked)"]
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
        driver_opts = ["ALL"] + sorted([d.name for d in res.driver_profiles])
        hl_driver = st.selectbox(
            "🔍 Highlight Driver Across All Vans",
            options=driver_opts,
            format_func=lambda x: "All Drivers (Standard View)" if x == "ALL" else f"🎯 Highlight {x}",
            key=f"{key_prefix}_master_hl_driver",
        )
    with ctrl_col3:
        display_style = st.radio(
            "Display Format",
            ["🎨 Visual Dispatch Board", "📊 Color-Coded Grid"],
            horizontal=True,
            key=f"{key_prefix}_master_display_mode",
        )

    if len(blocks_list) == 1:
        wf = 0 if "Full" in view_mode else (1 if "Week 1" in view_mode else 2)
        if "Visual" in display_style:
            _render_visual_master_board_html(res, week_filter=wf, highlight_driver=hl_driver)
        else:
            master_df = _build_master_dataframe(res, week_filter=wf)
            st.dataframe(
                _style_master_dataframe(master_df, highlight_driver=hl_driver),
                use_container_width=True,
                hide_index=True,
                height=600,
            )
    else:
        selected_blocks: List[Tuple[int, str, str, ScheduleResult, bool]] = []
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
            for idx, _, b_lbl, b_res, is_prim in selected_blocks:
                wk_offset = idx * 2
                cls_extra = "" if is_prim else "stacked"
                role_tag = "Primary Active Block" if is_prim else "Stacked Block"
                st.markdown(
                    f"""
                    <div class="block-banner-card {cls_extra}">
                        <div>
                            <div class="block-banner-title">📅 Block {idx + 1}: {html.escape(b_res.cycle_dates.window_summary)} (Weeks {wk_offset + 1}–{wk_offset + 2})</div>
                            <div class="block-banner-sub">{html.escape(b_lbl)}</div>
                        </div>
                        <span class="hub-pill {'hub-pill-cycle' if is_prim else 'hub-pill-multiblock'}">{role_tag}</span>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
                _render_visual_master_board_html(
                    b_res,
                    week_filter=0,
                    highlight_driver=hl_driver,
                    week_offset=wk_offset,
                )
        else:
            dfs = [
                _build_master_dataframe(
                    b_res,
                    week_filter=0,
                    week_offset=idx * 2,
                    block_tag=f"B{idx + 1}: {b_res.cycle_dates.window_summary}",
                )
                for idx, _, _, b_res, _ in selected_blocks
            ]
            combined_df = pd.concat(dfs, ignore_index=True)
            st.dataframe(
                _style_master_dataframe(combined_df, highlight_driver=hl_driver),
                use_container_width=True,
                hide_index=True,
                height=650,
            )