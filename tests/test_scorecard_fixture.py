"""Independent stdlib-only verification oracle for the 104-shift scorecard fixture (Task 2).

ZERO `src.*` imports: independently parses `tests/fixtures/scorecards/{drivers,shifts,hub}.csv`
and `expected.json` using only the Python standard library to lock every expected value and
falsify faulty aggregation formulas before production scorecard code exists.
"""

from __future__ import annotations

import ast
import csv
import json
from collections import Counter, defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "scorecards"
DRIVERS_CSV = FIXTURE_DIR / "drivers.csv"
SHIFTS_CSV = FIXTURE_DIR / "shifts.csv"
HUB_CSV = FIXTURE_DIR / "hub.csv"
EXPECTED_JSON = FIXTURE_DIR / "expected.json"


def _parse_hm_to_seconds(value: str) -> int:
    """Parses `HH:MM` (including totals > 24h) into exact integer seconds."""
    text = value.strip()
    hours_str, mins_str = text.split(":", maxsplit=1)
    hours = int(hours_str)
    mins = int(mins_str)
    assert hours >= 0 and 0 <= mins < 60, f"Invalid HH:MM duration: {value!r}"
    return (hours * 60 + mins) * 60


def _format_seconds_hm_half_up(seconds: Decimal) -> str:
    """Rounds exact seconds to nearest minute (ROUND_HALF_UP) and formats as `HH:MM`."""
    rounded_minutes = int(
        (seconds / Decimal(60)).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    )
    hours, mins = divmod(rounded_minutes, 60)
    return f"{hours:02d}:{mins:02d}"


def _format_pct_half_up(numerator: int, denominator: int) -> str:
    """Formats `100 * numerator / denominator` to 2 decimal places (ROUND_HALF_UP)."""
    pct = (Decimal(numerator) * Decimal(100) / Decimal(denominator)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return f"{pct:.2f}%"


def _load_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _load_expected() -> dict[str, Any]:
    return dict(json.loads(EXPECTED_JSON.read_text(encoding="utf-8")))


def _recompute_oracle(
    shifts: list[dict[str, str]],
    *,
    apply_window_filter: bool = True,
    window_start: date = date(2026, 12, 9),
    window_end: date = date(2026, 12, 22),
    drop_incomplete_duty_from_drive: bool = False,
) -> dict[str, Any]:
    """Independently computes hub totals from raw CSV 2 shift rows using stdlib only."""
    accepted: list[dict[str, str]] = []
    excluded_ids: list[str] = []

    for row in shifts:
        shift_dt = date.fromisoformat(row["Shift date (PT, date shift began)"].strip())
        if apply_window_filter and not (window_start <= shift_dt <= window_end):
            excluded_ids.append(row["Shift ID"].strip())
            continue
        accepted.append(row)

    duty_complete_rows = [
        r for r in accepted if r["Total on-duty duration (HH:MM)"].strip() != ""
    ]
    duty_missing_rows = [
        r for r in accepted if r["Total on-duty duration (HH:MM)"].strip() == ""
    ]
    drive_rows = duty_complete_rows if drop_incomplete_duty_from_drive else accepted

    drive_secs_list = [
        _parse_hm_to_seconds(r["Total driving duration (HH:MM)"]) for r in drive_rows
    ]
    duty_secs_list = [
        _parse_hm_to_seconds(r["Total on-duty duration (HH:MM)"])
        for r in duty_complete_rows
    ]
    break_secs_list = [
        _parse_hm_to_seconds(r["Total break duration (HH:MM)"]) for r in accepted
    ]
    speed_secs_list = [
        _parse_hm_to_seconds(r["Total speeding duration (HH:MM)"]) for r in accepted
    ]
    tracked_secs_list = [
        _parse_hm_to_seconds(r["Speed-tracked driving duration (HH:MM)"])
        for r in accepted
    ]

    drive_seconds = sum(drive_secs_list)
    duty_seconds = sum(duty_secs_list)
    break_seconds = sum(break_secs_list)
    speed_seconds = sum(speed_secs_list)
    tracked_seconds = sum(tracked_secs_list)

    drive_n = len(drive_rows)
    duty_n = len(duty_complete_rows)
    break_n = len(accepted)

    return {
        "raw_shift_rows": len(shifts),
        "excluded_ids": sorted(excluded_ids),
        "shift_count": drive_n,
        "accepted_count": len(accepted),
        "active_driver_ids": sorted({r["Samsara driver ID"].strip() for r in accepted}),
        "drive_seconds": drive_seconds,
        "drive_total_hm": _format_seconds_hm_half_up(Decimal(drive_seconds)),
        "drive_mean_hm": _format_seconds_hm_half_up(
            Decimal(drive_seconds) / Decimal(drive_n)
        ),
        "duty_seconds": duty_seconds,
        "duty_n": duty_n,
        "duty_missing": len(duty_missing_rows),
        "duty_missing_drive_minutes": sorted(
            _parse_hm_to_seconds(r["Total driving duration (HH:MM)"]) // 60
            for r in duty_missing_rows
        ),
        "duty_mean_hm": _format_seconds_hm_half_up(
            Decimal(duty_seconds) / Decimal(duty_n)
        ),
        "break_seconds": break_seconds,
        "break_n": break_n,
        "break_mean_hm": _format_seconds_hm_half_up(
            Decimal(break_seconds) / Decimal(break_n)
        ),
        "ge360": sum(1 for s in drive_secs_list if s >= 360 * 60),
        "ge390": sum(1 for s in drive_secs_list if s >= 390 * 60),
        "ge420": sum(1 for s in drive_secs_list if s >= 420 * 60),
        "lt360": sum(1 for s in drive_secs_list if s < 360 * 60),
        "lt240": sum(1 for s in drive_secs_list if s < 240 * 60),
        "speed_seconds": speed_seconds,
        "speed_total_hm": _format_seconds_hm_half_up(Decimal(speed_seconds)),
        "tracked_seconds": tracked_seconds,
        "tracked_total_hm": _format_seconds_hm_half_up(Decimal(tracked_seconds)),
        "pooled_ratio_pct": Decimal(speed_seconds)
        * Decimal(100)
        / Decimal(tracked_seconds),
        "pooled_display": _format_pct_half_up(speed_seconds, tracked_seconds),
        "accepted_rows": accepted,
        "duty_complete_rows": duty_complete_rows,
        "duty_missing_rows": duty_missing_rows,
    }


def test_scorecard_fixture_oracle_has_zero_src_imports() -> None:
    """Enforces that this independent verification oracle imports zero `src.*` modules."""
    source = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert "src" not in imported_roots


def test_fixture_population_window_arithmetic_thresholds_and_canaries() -> None:
    """Independently recomputes every expectation in `expected.json`, `hub.csv`, and `drivers.csv`."""
    expected = _load_expected()
    drivers = _load_csv_rows(DRIVERS_CSV)
    shifts = _load_csv_rows(SHIFTS_CSV)
    hub_rows = _load_csv_rows(HUB_CSV)
    hub_by_metric = {r["Metric"].strip(): r["Value"].strip() for r in hub_rows}

    # 1. Population: 38 tagged, 14 deactivated, 18 with activity (D01-D17 active, D18 deactivated), 20 zero-shift
    assert len(drivers) == expected["tagged"] == 38
    deactivated = [d for d in drivers if d["Driver status"].strip() == "Deactivated"]
    assert len(deactivated) == expected["deactivated"] == 14
    with_activity = [d for d in drivers if int(d["Total shifts worked"].strip()) > 0]
    zero_shift = [d for d in drivers if int(d["Total shifts worked"].strip()) == 0]
    assert len(with_activity) == expected["with_activity"] == 18
    assert len(zero_shift) == 20
    assert [d["Samsara driver ID"].strip() for d in with_activity] == [
        f"D{i:02d}" for i in range(1, 19)
    ]
    assert all(d["Driver status"].strip() == "Active" for d in with_activity[:17])
    assert with_activity[17]["Samsara driver ID"].strip() == "D18"
    assert with_activity[17]["Driver status"].strip() == "Deactivated"

    # 2. Window & shift counts: 106 raw -> 104 in Dec 9-22, 2026 PT (S105 Dec 8, S106 Dec 23 excluded)
    oracle = _recompute_oracle(
        shifts,
        apply_window_filter=True,
        window_start=date.fromisoformat(expected["start"]),
        window_end=date.fromisoformat(expected["end"]),
    )
    assert oracle["raw_shift_rows"] == expected["raw_shift_rows"] == 106
    assert oracle["excluded_ids"] == expected["excluded_ids"] == ["S105", "S106"]
    excluded_dates = {
        r["Shift ID"].strip(): r["Shift date (PT, date shift began)"].strip()
        for r in shifts
        if r["Shift ID"].strip() in {"S105", "S106"}
    }
    assert excluded_dates == {"S105": "2026-12-08", "S106": "2026-12-23"}
    assert oracle["shift_count"] == expected["shift_count"] == 104
    assert oracle["active_driver_ids"] == [f"D{i:02d}" for i in range(1, 19)]

    # 3. Driving duration: 37,870 min = 2,272,200 s = 631:10, mean 06:04 (n=104), exact minute multiset
    assert oracle["drive_seconds"] == expected["drive_seconds"] == 2_272_200
    assert oracle["drive_seconds"] // 60 == 37_870
    assert oracle["drive_total_hm"] == "631:10"
    assert oracle["drive_mean_hm"] == expected["drive_mean_hm"] == "06:04"
    drive_minute_counts = Counter(
        _parse_hm_to_seconds(r["Total driving duration (HH:MM)"]) // 60
        for r in oracle["accepted_rows"]
    )
    assert drive_minute_counts == Counter(
        {210: 9, 314: 15, 370: 1, 375: 27, 380: 1, 395: 41, 420: 10}
    )

    # 4. Duty (2,548,260 s / 99 = 07:09) & Break (399,360 s / 104 = 01:04)
    assert oracle["duty_seconds"] == 2_548_260
    assert oracle["duty_n"] == expected["duty_n"] == 99
    assert oracle["duty_missing"] == expected["duty_missing"] == 5
    assert oracle["duty_mean_hm"] == expected["duty_mean_hm"] == "07:09"
    assert oracle["duty_missing_drive_minutes"] == [210, 375, 375, 380, 395]
    for r in oracle["duty_missing_rows"]:
        assert r["Off-duty time"].strip() == ""
        assert r["Total on-duty duration (HH:MM)"].strip() == ""
        assert "incomplete" in r["Data notes"].strip().lower()
    for r in oracle["duty_complete_rows"]:
        drive_min = _parse_hm_to_seconds(r["Total driving duration (HH:MM)"]) // 60
        duty_min = _parse_hm_to_seconds(r["Total on-duty duration (HH:MM)"]) // 60
        assert duty_min == drive_min + 64

    assert oracle["break_seconds"] == 399_360
    assert oracle["break_n"] == expected["break_n"] == 104
    assert oracle["break_mean_hm"] == expected["break_mean_hm"] == "01:04"

    # 5. Fixed thresholds & percentages
    assert oracle["ge360"] == expected["ge360"] == 80
    assert _format_pct_half_up(oracle["ge360"], 104) == "76.92%"
    assert oracle["ge390"] == expected["ge390"] == 51
    assert _format_pct_half_up(oracle["ge390"], 104) == "49.04%"
    assert oracle["ge420"] == expected["ge420"] == 10
    assert _format_pct_half_up(oracle["ge420"], 104) == "9.62%"
    assert oracle["lt360"] == expected["lt360"] == 24
    assert _format_pct_half_up(oracle["lt360"], 104) == "23.08%"
    assert oracle["lt240"] == expected["lt240"] == 9
    assert _format_pct_half_up(oracle["lt240"], 104) == "8.65%"

    # 6. Pooled speed: 8,880 / 2,205,660 = 0.40260058...% -> 0.40%
    assert oracle["speed_seconds"] == expected["speed_seconds"] == 8_880
    assert oracle["speed_total_hm"] == "02:28"
    assert oracle["tracked_seconds"] == expected["tracked_seconds"] == 2_205_660
    assert oracle["tracked_total_hm"] == "612:41"
    assert float(oracle["pooled_ratio_pct"]) == pytest.approx(
        0.4026005821386796, rel=0.0, abs=1e-12
    )
    assert oracle["pooled_display"] == expected["pooled_display"] == "0.40%"

    # 7. Cross-check hub.csv values against independent oracle
    assert hub_by_metric["Drivers assigned to fixture tag"] == "38"
    assert hub_by_metric["Drivers with at least one shift in window"] == "18"
    assert hub_by_metric["Total shifts (shift began Dec 9-22)"] == "104"
    assert hub_by_metric["Total drive time (HH:MM)"] == oracle["drive_total_hm"]
    assert hub_by_metric["Avg drive time per shift (HH:MM)"] == oracle["drive_mean_hm"]
    assert hub_by_metric["Avg on-duty time per shift (HH:MM)"] == oracle["duty_mean_hm"]
    assert (
        hub_by_metric["Avg total break time per shift (HH:MM)"]
        == oracle["break_mean_hm"]
    )
    assert hub_by_metric["Shifts with >=6:00 driving"] == str(oracle["ge360"])
    assert hub_by_metric["Shifts with >=6:30 driving"] == str(oracle["ge390"])
    assert hub_by_metric["Shifts with >=7:00 driving"] == str(oracle["ge420"])
    assert hub_by_metric["Shifts with <6:00 driving"] == str(oracle["lt360"])
    assert hub_by_metric["Shifts with <4:00 driving"] == str(oracle["lt240"])
    assert hub_by_metric["Total speeding duration (HH:MM)"] == oracle["speed_total_hm"]
    assert (
        hub_by_metric["Speed-tracked driving duration (HH:MM)"]
        == oracle["tracked_total_hm"]
    )
    assert hub_by_metric["Avg speeding percentage (pooled)"] == oracle["pooled_display"]

    # 8. Cross-check drivers.csv per-driver summaries against grouped windowed shifts
    shifts_by_driver: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in oracle["accepted_rows"]:
        shifts_by_driver[row["Samsara driver ID"].strip()].append(row)

    for drv in with_activity:
        drv_id = drv["Samsara driver ID"].strip()
        drv_shifts = shifts_by_driver[drv_id]
        drv_oracle = _recompute_oracle(drv_shifts, apply_window_filter=False)
        assert int(drv["Total shifts worked"]) == drv_oracle["shift_count"]
        assert drv["Total drive time (HH:MM)"].strip() == drv_oracle["drive_total_hm"]
        assert (
            drv["Avg drive time per shift (HH:MM)"].strip()
            == drv_oracle["drive_mean_hm"]
        )
        assert (
            drv["Avg on-duty time per shift (HH:MM)"].strip()
            == drv_oracle["duty_mean_hm"]
        )
        assert (
            drv["Avg total break time per shift (HH:MM)"].strip()
            == drv_oracle["break_mean_hm"]
        )
        assert (
            drv["Total speeding duration (HH:MM)"].strip()
            == drv_oracle["speed_total_hm"]
        )
        assert (
            drv["Avg speeding percentage (pooled)"].strip()
            == drv_oracle["pooled_display"]
        )
        assert int(drv["Shifts with >=6:00 driving"]) == drv_oracle["ge360"]
        assert drv["% shifts meeting 6:30 target"].strip() == _format_pct_half_up(
            drv_oracle["ge390"], drv_oracle["shift_count"]
        )
        assert int(drv["Shifts with <6:00 driving"]) == drv_oracle["lt360"]
        assert int(drv["Shifts with <4:00 driving"]) == drv_oracle["lt240"]
        assert drv["Data notes"].strip() == f"Duty n={drv_oracle['duty_n']}"

    # 9. Address privacy canaries present in raw shifts.csv address columns
    assert all(
        r["First trip departed from (address)"].strip() == "DROP_ORIGIN_CANARY"
        for r in shifts
    )
    assert all(
        r["Last trip arrived at (address)"].strip() == "DROP_DESTINATION_CANARY"
        for r in shifts
    )


def test_falsification_faulty_formulas_fail_oracle() -> None:
    """Explicitly falsifies four common scorecard bugs against the independent oracle."""
    expected = _load_expected()
    shifts = _load_csv_rows(SHIFTS_CSV)
    oracle = _recompute_oracle(shifts, apply_window_filter=True)

    # (a) Removing the window boundary filter includes S105 (Dec 8) and S106 (Dec 23)
    unfiltered = _recompute_oracle(shifts, apply_window_filter=False)
    assert unfiltered["shift_count"] == 106
    assert unfiltered["shift_count"] != expected["shift_count"]
    assert unfiltered["drive_seconds"] != expected["drive_seconds"]

    # (b) Averaging displayed per-shift speeding percentages yields 0.41% instead of pooled 0.40%
    displayed_pcts = [
        Decimal(r["Speeding percentage"].strip().rstrip("%"))
        for r in oracle["accepted_rows"]
    ]
    mean_of_shift_pcts = (sum(displayed_pcts) / Decimal(len(displayed_pcts))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    assert f"{mean_of_shift_pcts:.2f}%" == "0.41%"
    assert f"{mean_of_shift_pcts:.2f}%" != expected["pooled_display"]

    # (c) Dividing speeding seconds by total drive seconds yields 0.39% instead of pooled 0.40%
    wrong_denom_pct = _format_pct_half_up(
        oracle["speed_seconds"], oracle["drive_seconds"]
    )
    assert wrong_denom_pct == "0.39%"
    assert wrong_denom_pct != expected["pooled_display"]

    # (d) Dropping the 5 incomplete-duty rows from drive time corrupts drive n and total seconds
    dropped_duty_drive = _recompute_oracle(
        shifts, apply_window_filter=True, drop_incomplete_duty_from_drive=True
    )
    assert dropped_duty_drive["shift_count"] == 99
    assert dropped_duty_drive["shift_count"] != expected["shift_count"]
    assert dropped_duty_drive["drive_seconds"] == 2_272_200 - (
        (210 + 375 + 375 + 380 + 395) * 60
    )
    assert dropped_duty_drive["drive_seconds"] != expected["drive_seconds"]
    assert dropped_duty_drive["ge360"] != expected["ge360"]
