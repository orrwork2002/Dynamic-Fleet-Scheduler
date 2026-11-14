from __future__ import annotations
import streamlit as st

def _inject_custom_ui_styles() -> None:
    """Injects custom CSS for the calendar grids, shift badges, draft banners, and trade cards."""
    st.markdown(
        """
        <style>
        /* Layout & Typography Polish */
        .block-container {
            padding-top: 3.8rem !important;
            padding-bottom: 2.5rem !important;
        }
        div[data-testid="stTabs"] button[data-baseweb="tab"] {
            font-weight: 600 !important;
            font-size: 0.92rem !important;
            padding: 0.6rem 1.0rem !important;
        }

        /* Top Banner Header */
        .hub-header-banner {
            display: flex;
            flex-wrap: wrap;
            justify-content: space-between;
            align-items: center;
            background: linear-gradient(135deg, #111827 0%, #1e293b 100%);
            border: 1px solid #334155;
            border-radius: 12px;
            padding: 16px 22px;
            margin-bottom: 18px;
            gap: 12px;
        }
        .hub-title-main {
            font-size: 1.45rem;
            font-weight: 800;
            color: #f8fafc;
            letter-spacing: -0.02em;
            margin: 0;
        }
        .hub-subtitle {
            font-size: 0.85rem;
            color: #94a3b8;
            margin-top: 4px;
        }
        .hub-badge-group {
            display: flex;
            gap: 10px;
            align-items: center;
            flex-wrap: wrap;
        }
        .hub-pill {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 6px 13px;
            border-radius: 9999px;
            font-size: 0.8rem;
            font-weight: 700;
            letter-spacing: 0.02em;
        }
        .hub-pill-cycle {
            background: rgba(56, 189, 248, 0.12);
            color: #38bdf8;
            border: 1px solid rgba(56, 189, 248, 0.3);
        }
        .hub-pill-multiblock {
            background: rgba(168, 85, 247, 0.15);
            color: #c084fc;
            border: 1px solid rgba(168, 85, 247, 0.4);
        }
        .hub-pill-draft {
            background: rgba(245, 158, 11, 0.16);
            color: #fbbf24;
            border: 1px solid rgba(245, 158, 11, 0.4);
        }
        .hub-pill-driver {
            background: rgba(148, 163, 184, 0.14);
            color: #e2e8f0;
            border: 1px solid rgba(148, 163, 184, 0.3);
        }
        .hub-pill-manager {
            background: rgba(16, 185, 129, 0.15);
            color: #34d399;
            border: 1px solid rgba(16, 185, 129, 0.4);
        }

        /* Multi-Block & Draft Section Banners */
        .block-banner-card {
            background: linear-gradient(135deg, rgba(30, 41, 59, 0.9) 0%, rgba(15, 23, 42, 0.95) 100%);
            border: 1px solid #334155;
            border-left: 4px solid #38bdf8;
            border-radius: 10px;
            padding: 12px 16px;
            margin: 12px 0 10px 0;
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 8px;
        }
        .block-banner-card.stacked {
            border-left-color: #a855f7;
        }
        .block-banner-card.draft {
            border-left-color: #f59e0b;
            background: linear-gradient(135deg, rgba(69, 26, 3, 0.35) 0%, rgba(15, 23, 42, 0.95) 100%);
        }
        .block-banner-title {
            font-size: 0.96rem;
            font-weight: 800;
            color: #f8fafc;
        }
        .block-banner-sub {
            font-size: 0.78rem;
            color: #94a3b8;
        }

        /* Driver Profile KPI Ribbon */
        .driver-kpi-ribbon {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
            gap: 12px;
            margin-bottom: 16px;
        }
        .driver-kpi-card {
            background: #161f30;
            border: 1px solid #283548;
            border-radius: 10px;
            padding: 12px 16px;
        }
        .driver-kpi-label {
            font-size: 0.72rem;
            text-transform: uppercase;
            letter-spacing: 0.06em;
            color: #94a3b8;
            font-weight: 600;
        }
        .driver-kpi-value {
            font-size: 1.18rem;
            font-weight: 800;
            color: #f8fafc;
            margin-top: 3px;
        }
        .driver-kpi-sub {
            font-size: 0.76rem;
            color: #64748b;
            margin-top: 2px;
        }

        /* 7-Column 2-Week Visual Calendar Grid */
        .cal-week-title {
            font-size: 0.85rem;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.06em;
            color: #94a3b8;
            margin: 14px 0 8px 0;
            display: flex;
            align-items: center;
            gap: 8px;
        }
        .cal-grid-7 {
            display: grid;
            grid-template-columns: repeat(7, minmax(120px, 1fr));
            gap: 10px;
            margin-bottom: 12px;
        }
        @media (max-width: 1100px) {
            .cal-grid-7 {
                grid-template-columns: repeat(auto-fill, minmax(135px, 1fr));
            }
        }
        .cal-day-card {
            border-radius: 10px;
            padding: 12px;
            min-height: 118px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            transition: transform 0.12s ease, box-shadow 0.12s ease;
            position: relative;
        }
        .cal-day-card:hover {
            transform: translateY(-2px);
            box-shadow: 0 6px 16px rgba(0, 0, 0, 0.35);
        }
        .cal-card-morning {
            background: linear-gradient(155deg, rgba(14, 116, 144, 0.38) 0%, rgba(15, 23, 42, 0.92) 100%);
            border: 1.5px solid #0ea5e9;
            box-shadow: inset 0 0 12px rgba(14, 165, 233, 0.12);
        }
        .cal-card-afternoon {
            background: linear-gradient(155deg, rgba(180, 83, 9, 0.38) 0%, rgba(15, 23, 42, 0.92) 100%);
            border: 1.5px solid #f59e0b;
            box-shadow: inset 0 0 12px rgba(245, 158, 11, 0.12);
        }
        .cal-card-off {
            background: rgba(15, 23, 42, 0.45);
            border: 1px solid #1e293b;
            opacity: 0.72;
        }
        .cal-card-unavail {
            background: repeating-linear-gradient(
                -45deg,
                rgba(30, 41, 59, 0.35),
                rgba(30, 41, 59, 0.35) 8px,
                rgba(15, 23, 42, 0.55) 8px,
                rgba(15, 23, 42, 0.55) 16px
            );
            border: 1px dashed #475569;
            opacity: 0.62;
        }
        .cal-day-top {
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
        }
        .cal-day-name {
            font-weight: 700;
            font-size: 0.88rem;
            color: #f1f5f9;
        }
        .cal-day-iso {
            font-size: 0.72rem;
            color: #94a3b8;
        }
        .cal-shift-pill {
            display: inline-block;
            padding: 3px 8px;
            border-radius: 6px;
            font-size: 0.72rem;
            font-weight: 800;
            text-transform: uppercase;
            letter-spacing: 0.04em;
            margin-top: 8px;
        }
        .pill-am {
            background: rgba(56, 189, 248, 0.2);
            color: #7dd3fc;
            border: 1px solid rgba(56, 189, 248, 0.45);
        }
        .pill-pm {
            background: rgba(251, 191, 36, 0.2);
            color: #fcd34d;
            border: 1px solid rgba(251, 191, 36, 0.45);
        }
        .pill-off {
            background: rgba(100, 116, 139, 0.16);
            color: #94a3b8;
        }
        .pill-unavail {
            background: rgba(244, 63, 94, 0.14);
            color: #fda4af;
        }
        .cal-van-badge {
            margin-top: 8px;
            font-size: 0.98rem;
            font-weight: 800;
            color: #ffffff;
            display: flex;
            align-items: center;
            gap: 5px;
        }

        /* Swap Trade Preview Cards */
        .swap-preview-box {
            display: grid;
            grid-template-columns: 1fr auto 1fr;
            gap: 14px;
            align-items: center;
            background: #0f172a;
            border: 1px solid #283548;
            border-radius: 12px;
            padding: 14px 18px;
            margin: 10px 0 14px 0;
        }
        .swap-slot-card {
            background: #162032;
            border-radius: 9px;
            padding: 12px 15px;
            border-left: 4px solid #38bdf8;
        }
        .swap-slot-card.target {
            border-left-color: #10b981;
        }
        .swap-slot-title {
            font-size: 0.72rem;
            text-transform: uppercase;
            letter-spacing: 0.06em;
            color: #94a3b8;
            font-weight: 700;
        }
        .swap-slot-main {
            font-size: 0.96rem;
            font-weight: 700;
            color: #f8fafc;
            margin-top: 3px;
        }
        .swap-slot-sub {
            font-size: 0.8rem;
            color: #cbd5e1;
            margin-top: 2px;
        }
        .swap-arrow-icon {
            font-size: 1.5rem;
            color: #38bdf8;
            font-weight: 800;
            padding: 0 6px;
        }

        /* Visual Master Matrix Table */
        .master-board-wrap {
            overflow-x: auto;
            border: 1px solid #283548;
            border-radius: 10px;
            background: #0f172a;
        }
        table.master-dispatch-table {
            width: 100%;
            border-collapse: collapse;
            font-size: 0.82rem;
        }
        table.master-dispatch-table th {
            background: #162032;
            color: #cbd5e1;
            font-weight: 700;
            text-align: left;
            padding: 10px 12px;
            border-bottom: 2px solid #283548;
            white-space: nowrap;
        }
        table.master-dispatch-table td {
            padding: 7px 10px;
            border-bottom: 1px solid #1e293b;
            vertical-align: middle;
            white-space: nowrap;
        }
        table.master-dispatch-table tr.day-separator td {
            border-bottom: 2px solid #334155;
        }
        .disp-chip {
            display: inline-flex;
            align-items: center;
            padding: 4px 9px;
            border-radius: 6px;
            font-weight: 700;
            font-size: 0.78rem;
            width: 100%;
            box-sizing: border-box;
        }
        .disp-chip-am {
            background: rgba(14, 165, 233, 0.16);
            color: #7dd3fc;
            border-left: 3px solid #0ea5e9;
        }
        .disp-chip-pm {
            background: rgba(245, 158, 11, 0.16);
            color: #fcd34d;
            border-left: 3px solid #f59e0b;
        }
        .disp-chip-open {
            background: rgba(16, 185, 129, 0.18);
            color: #6ee7b7;
            border: 1px dashed #10b981;
        }
        .disp-chip-grounded {
            background: rgba(30, 41, 59, 0.45);
            color: #64748b;
            font-weight: 500;
        }
        .disp-chip-highlight {
            background: rgba(56, 189, 248, 0.35) !important;
            color: #ffffff !important;
            border: 1.5px solid #38bdf8 !important;
            box-shadow: 0 0 10px rgba(56, 189, 248, 0.45);
        }
        .disp-chip-dim {
            opacity: 0.30;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _render_top_hub_banner() -> None:
    """Renders the top Seattle Hub header banner with active cycle, multi-block, draft, and role pills."""
    import html
    from src.auth import _is_manager_authenticated
    from src.schedule_manager import _get_published_schedule_blocks

    is_mgr = _is_manager_authenticated()
    res = st.session_state.get("schedule_result")
    cd = st.session_state.get("cycle_dates") or (res.cycle_dates if res else None)
    published_blocks = _get_published_schedule_blocks() if res else []
    has_draft = st.session_state.get("draft_payload") is not None

    cyc_str = html.escape(cd.window_summary) if cd else "Active Cycle"
    num_blocks = len(published_blocks) if published_blocks else 1
    active_vans = len(res.active_vehicle_ids) if res else 7
    total_vans = len(res.fleet) if res else 7
    total_drivers = len(res.driver_profiles) if res else 18

    badges_html = f'<span class="hub-pill hub-pill-cycle">📅 Active Cycle: {cyc_str}</span>'
    if num_blocks > 1:
        badges_html += f'<span class="hub-pill hub-pill-multiblock">📚 {num_blocks} Published Blocks ({num_blocks * 2} Weeks Live)</span>'
    if is_mgr and has_draft:
        badges_html += '<span class="hub-pill hub-pill-draft">🧪 Draft Sandbox Active</span>'
    if is_mgr:
        badges_html += '<span class="hub-pill hub-pill-manager">🔓 Manager Mode (Full Control)</span>'
    else:
        badges_html += '<span class="hub-pill hub-pill-driver">👤 Driver View</span>'

    st.markdown(
        f"""
        <div class="hub-header-banner">
            <div>
                <div class="hub-title-main">🚐 Seattle Hub — {total_vans}-Vehicle, {total_drivers}-Driver Scheduling System</div>
                <div class="hub-subtitle">{active_vans}/{total_vans} Active Vehicles • OR-Tools CP-SAT Optimization Engine • Neon Serverless PostgreSQL</div>
            </div>
            <div class="hub-badge-group">
                {badges_html}
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )