"""Pure published-block window, coverage, and temporal badge contract."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from src.models import CycleDateConfig, ScheduleResult, get_hub_today

_DEFAULT_CYCLE_LENGTH_DAYS: int = 14


@dataclass(frozen=True)
class BlockOverlapPair:
    """Describes an overlapping date span between two published schedule blocks."""

    first_summary: str
    second_summary: str
    overlap_start: date
    overlap_end: date
    overlap_days: int


@dataclass(frozen=True)
class BlockCoverageSummary:
    """Aggregate coverage, overlap, and gap analysis across published schedule blocks."""

    block_count: int
    distinct_days: int
    overlap_days: int
    overlapping_pairs: tuple[BlockOverlapPair, ...]
    gap_days: int
    gap_ranges: tuple[tuple[date, date], ...]
    is_contiguous: bool
    coverage_label: str
    short_status_suffix: str
    warning_message: str | None
    driver_notice: str | None


def _parse_iso_date(raw: Any) -> date | None:
    """Parses a `date`, `datetime`, or ISO-8601 date string; returns `None` if invalid."""
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip()
        if len(cleaned) >= 10:
            try:
                return date.fromisoformat(cleaned[:10])
            except ValueError:
                return None
    return None


def _parse_cycle_length(raw: Any, default: int = _DEFAULT_CYCLE_LENGTH_DAYS) -> int:
    """Parses a positive integer cycle length, falling back to `default`."""
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _extract_from_day_labels(raw_labels: Any) -> CycleDateConfig | None:
    """Extracts a `CycleDateConfig` from a serialized `day_labels` sequence if valid."""
    if (
        not isinstance(raw_labels, Sequence)
        or isinstance(raw_labels, (str, bytes))
        or len(raw_labels) == 0
    ):
        return None
    first = raw_labels[0]
    if (
        not isinstance(first, Sequence)
        or isinstance(first, (str, bytes))
        or len(first) < 4
    ):
        return None
    start = _parse_iso_date(first[3])
    if start is None:
        return None
    return CycleDateConfig(week1_start=start, cycle_length_days=len(raw_labels))


def _extract_cycle_dates_from_raw_block(raw_block: Any) -> CycleDateConfig | None:
    """Extracts a single `CycleDateConfig` from a raw stacked-block payload dict."""
    if not isinstance(raw_block, Mapping):
        return None

    cd_raw = raw_block.get("cycle_dates")
    if isinstance(cd_raw, CycleDateConfig):
        return cd_raw

    if isinstance(cd_raw, Mapping):
        start = _parse_iso_date(cd_raw.get("week1_start"))
        if start is not None:
            length = _parse_cycle_length(cd_raw.get("cycle_length_days"))
            return CycleDateConfig(week1_start=start, cycle_length_days=length)
        from_nested_labels = _extract_from_day_labels(cd_raw.get("day_labels"))
        if from_nested_labels is not None:
            return from_nested_labels

    top_start = _parse_iso_date(raw_block.get("week1_start"))
    if top_start is not None:
        length = _parse_cycle_length(raw_block.get("cycle_length_days"))
        return CycleDateConfig(week1_start=top_start, cycle_length_days=length)

    block_id_start = _parse_iso_date(raw_block.get("block_id"))
    if block_id_start is not None:
        length = _parse_cycle_length(raw_block.get("cycle_length_days"))
        return CycleDateConfig(week1_start=block_id_start, cycle_length_days=length)

    return _extract_from_day_labels(raw_block.get("day_labels"))


def _format_date_range(start: date, end: date) -> str:
    """Formats an inclusive calendar date span for human-readable diagnostics."""
    if start == end:
        return start.strftime("%b %d, %Y")
    return f"{start.strftime('%b %d, %Y')} – {end.strftime('%b %d, %Y')}"


def find_overlapping_block_windows(
    candidate: CycleDateConfig,
    existing: Sequence[CycleDateConfig],
    *,
    allow_exact_start: date | None = None,
) -> list[CycleDateConfig]:
    """
    Returns existing windows whose inclusive span `[week1_start, week2_end]`
    intersects `candidate`, skipping any window whose `week1_start` matches
    `allow_exact_start` when provided.
    """
    cand_start = candidate.week1_start
    cand_end = candidate.week2_end
    conflicts: list[CycleDateConfig] = []
    for window in existing:
        if allow_exact_start is not None and window.week1_start == allow_exact_start:
            continue
        if cand_start <= window.week2_end and cand_end >= window.week1_start:
            conflicts.append(window)
    conflicts.sort(key=lambda cd: (cd.week1_start, cd.week2_end))
    return conflicts


def extract_cycle_dates_from_raw_stacked_blocks(
    raw_blocks: Sequence[Mapping[str, Any]],
) -> list[CycleDateConfig]:
    """
    Extracts valid `CycleDateConfig` windows from persisted stacked-block dicts
    (`ActiveScheduleMetadataORM(id=3)`), skipping malformed entries cleanly.
    """
    extracted: list[CycleDateConfig] = []
    for raw_block in raw_blocks:
        parsed = _extract_cycle_dates_from_raw_block(raw_block)
        if parsed is not None:
            extracted.append(parsed)
    extracted.sort(key=lambda cd: (cd.week1_start, cd.week2_end))
    return extracted


def format_primary_overlap_error(
    candidate: CycleDateConfig,
    conflicting: Sequence[CycleDateConfig],
    *,
    action_label: str,
) -> str:
    """Formats a clear manager-facing error when a Primary window overlaps stacked blocks."""
    ordered = sorted(conflicting, key=lambda cd: (cd.week1_start, cd.week2_end))
    if not ordered:
        return (
            f"Cannot {action_label} for {candidate.window_summary} because it "
            "conflicts with an existing published stacked schedule block. "
            "Unpublish the conflicting stacked block first or choose a non-overlapping cycle start date."
        )

    conflict_parts: list[str] = []
    for blk in ordered:
        ov_start = max(candidate.week1_start, blk.week1_start)
        ov_end = min(candidate.week2_end, blk.week2_end)
        if ov_start <= ov_end:
            ov_days = (ov_end - ov_start).days + 1
            day_word = "day" if ov_days == 1 else "days"
            conflict_parts.append(
                f"{blk.window_summary} (overlaps {_format_date_range(ov_start, ov_end)}, {ov_days} {day_word})"
            )
        else:
            conflict_parts.append(blk.window_summary)

    joined = "; ".join(conflict_parts)
    plural = "block" if len(ordered) == 1 else "blocks"
    return (
        f"Cannot {action_label} for {candidate.window_summary} because it overlaps "
        f"published stacked {plural}: {joined}. "
        "Unpublish the conflicting stacked block(s) first or choose a non-overlapping cycle start date."
    )


def analyze_published_block_coverage(
    blocks: Sequence[tuple[str, str, ScheduleResult, bool]],
) -> BlockCoverageSummary:
    """
    Computes distinct day coverage, overlapping block pairs, uncovered gap ranges,
    and manager/driver notices for the currently published schedule blocks.
    """
    block_count = len(blocks)
    if block_count == 0:
        return BlockCoverageSummary(
            block_count=0,
            distinct_days=0,
            overlap_days=0,
            overlapping_pairs=(),
            gap_days=0,
            gap_ranges=(),
            is_contiguous=True,
            coverage_label="0 Weeks",
            short_status_suffix="",
            warning_message=None,
            driver_notice=None,
        )

    ordered_cds = sorted(
        (blk[2].cycle_dates for blk in blocks),
        key=lambda cd: (cd.week1_start, cd.week2_end),
    )

    date_counts: dict[date, int] = {}
    for cd in ordered_cds:
        day_count = max(1, int(cd.cycle_length_days))
        for offset in range(day_count):
            cur_day = cd.week1_start + timedelta(days=offset)
            date_counts[cur_day] = date_counts.get(cur_day, 0) + 1

    distinct_days = len(date_counts)
    overlap_days = sum(1 for cnt in date_counts.values() if cnt > 1)

    overlapping_pairs_list: list[BlockOverlapPair] = []
    for idx_a, cd_a in enumerate(ordered_cds):
        for cd_b in ordered_cds[idx_a + 1 :]:
            ov_start = max(cd_a.week1_start, cd_b.week1_start)
            ov_end = min(cd_a.week2_end, cd_b.week2_end)
            if ov_start <= ov_end:
                overlapping_pairs_list.append(
                    BlockOverlapPair(
                        first_summary=cd_a.window_summary,
                        second_summary=cd_b.window_summary,
                        overlap_start=ov_start,
                        overlap_end=ov_end,
                        overlap_days=(ov_end - ov_start).days + 1,
                    )
                )
    overlapping_pairs = tuple(overlapping_pairs_list)

    # Merge contiguous/overlapping intervals to compute uncovered calendar gaps in O(N log N).
    merged: list[tuple[date, date]] = []
    for cd in ordered_cds:
        start, end = cd.week1_start, cd.week2_end
        if not merged or start > merged[-1][1] + timedelta(days=1):
            merged.append((start, end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))

    gap_ranges_list: list[tuple[date, date]] = []
    for idx in range(len(merged) - 1):
        g_start = merged[idx][1] + timedelta(days=1)
        g_end = merged[idx + 1][0] - timedelta(days=1)
        if g_start <= g_end:
            gap_ranges_list.append((g_start, g_end))
    gap_ranges = tuple(gap_ranges_list)
    gap_days = sum((g_end - g_start).days + 1 for g_start, g_end in gap_ranges)

    is_contiguous = overlap_days == 0 and gap_days == 0
    if is_contiguous and distinct_days == block_count * _DEFAULT_CYCLE_LENGTH_DAYS:
        coverage_label = f"{block_count * 2} Weeks"
    else:
        coverage_label = (
            f"{distinct_days} Distinct {'Day' if distinct_days == 1 else 'Days'}"
        )

    if is_contiguous:
        short_status_suffix = ""
    elif overlap_days > 0 and gap_days > 0:
        gap_unit = "Day" if gap_days == 1 else "Days"
        short_status_suffix = f" · {overlap_days} Overlap, {gap_days} Gap {gap_unit}"
    elif overlap_days > 0:
        ov_unit = "Day" if overlap_days == 1 else "Days"
        short_status_suffix = f" · {overlap_days} Overlap {ov_unit}"
    else:
        gap_unit = "Day" if gap_days == 1 else "Days"
        short_status_suffix = f" · {gap_days} Gap {gap_unit}"

    warning_message: str | None = None
    if not is_contiguous:
        detail_parts: list[str] = []
        if overlap_days > 0:
            pair_descs = [
                f"{p.first_summary} & {p.second_summary} "
                f"({_format_date_range(p.overlap_start, p.overlap_end)}, "
                f"{p.overlap_days} {'day' if p.overlap_days == 1 else 'days'})"
                for p in overlapping_pairs
            ]
            ov_word = "day" if overlap_days == 1 else "days"
            detail_parts.append(
                f"{overlap_days} overlapping {ov_word} across: {'; '.join(pair_descs)}"
            )
        if gap_days > 0:
            gap_descs = [
                f"{_format_date_range(g_start, g_end)} "
                f"({(g_end - g_start).days + 1} "
                f"{'day' if (g_end - g_start).days + 1 == 1 else 'days'})"
                for g_start, g_end in gap_ranges
            ]
            gap_word = "day" if gap_days == 1 else "days"
            detail_parts.append(
                f"{gap_days} uncovered gap {gap_word}: {'; '.join(gap_descs)}"
            )
        warning_message = (
            f"Published blocks cover {coverage_label} non-contiguously — "
            f"{' and '.join(detail_parts)}."
        )

    driver_notice: str | None = (
        "Some published schedule blocks currently overlap on shared dates; "
        "please check both blocks for those dates or confirm with Dispatch."
        if overlap_days > 0
        else None
    )

    return BlockCoverageSummary(
        block_count=block_count,
        distinct_days=distinct_days,
        overlap_days=overlap_days,
        overlapping_pairs=overlapping_pairs,
        gap_days=gap_days,
        gap_ranges=gap_ranges,
        is_contiguous=is_contiguous,
        coverage_label=coverage_label,
        short_status_suffix=short_status_suffix,
        warning_message=warning_message,
        driver_notice=driver_notice,
    )


def classify_block_role_badge(
    cycle_dates: CycleDateConfig,
    *,
    is_primary: bool,
    today: date | None = None,
) -> str:
    """
    Classifies a published schedule block's display role badge by combining
    Primary/Stacked status with its temporal state relative to `today`
    (defaulting to `get_hub_today()`).
    """
    ref_today = today if today is not None else get_hub_today()
    if cycle_dates.week2_end < ref_today:
        temporal = "Past"
    elif cycle_dates.week1_start > ref_today:
        temporal = "Upcoming"
    else:
        temporal = "Active"
    role = "Primary" if is_primary else "Stacked"
    return f"{role} {temporal} Cycle"
