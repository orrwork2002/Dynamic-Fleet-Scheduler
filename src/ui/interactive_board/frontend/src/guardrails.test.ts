import { describe, expect, it } from "vitest";
import {
  applyStagedEditsToRows,
  boardStagingReducer,
  computeMaxConsecutiveStreak,
  computeRosterShiftCounts,
  computeScheduledShiftCounts,
  type DragSource,
  evaluateDropTarget,
  INITIAL_STAGING_STATE,
} from "./guardrails";
import { BOARD_MODES, type BoardPayload, EDIT_TARGETS, isBoardPayload } from "./types";

function makeSamplePayload(overrides?: Partial<BoardPayload>): BoardPayload {
  const base: BoardPayload = {
    boardMode: "manager_edit",
    blockId: "2026-10-25",
    blockLabel: "Cycle: Oct 25 – Nov 07",
    isPrimary: true,
    weekFilter: 0,
    weekOffset: 0,
    highlightDriver: "ALL",
    todayIso: "2026-10-27",
    freezeBeforeDayIdx: 1,
    maxConsecutiveDaysLimit: 6,
    dbReadError: false,
    versionToken: "v1-token",
    vehicles: [
      {
        vehicleId: "101",
        status: "Active",
        isActive: true,
        crewSize: 1,
        groundedFromDayIdx: null,
      },
      {
        vehicleId: "102",
        status: "Active",
        isActive: true,
        crewSize: 2,
        groundedFromDayIdx: null,
      },
      {
        vehicleId: "106",
        status: "Grounded",
        isActive: false,
        crewSize: 1,
        groundedFromDayIdx: 2,
      },
    ],
    rows: [
      {
        dayIdx: 0,
        weekNum: 1,
        displayWeekNum: 1,
        dayLabel: "Sun Oct 25",
        isoDate: "2026-10-25",
        weekdayIdx: 6,
        shift: "Morning",
        isToday: false,
        isFrozen: true,
        cells: [
          {
            vehicleId: "101",
            crewSize: 1,
            isGrounded: false,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Morning",
                status: "assigned",
                driver: "Alex",
                calledOutDriver: null,
                displayLabel: "Alex",
                isTappable: false,
                isDraggable: false,
                isDropTarget: false,
                isHighlighted: false,
              },
            ],
          },
          {
            vehicleId: "102",
            crewSize: 2,
            isGrounded: false,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Morning",
                status: "open",
                driver: null,
                calledOutDriver: null,
                displayLabel: "★ OPEN SEAT",
                isTappable: false,
                isDraggable: false,
                isDropTarget: false,
                isHighlighted: false,
              },
              {
                seatIdx: 2,
                shiftKey: "Morning__S2",
                status: "open",
                driver: null,
                calledOutDriver: null,
                displayLabel: "★ OPEN SEAT",
                isTappable: false,
                isDraggable: false,
                isDropTarget: false,
                isHighlighted: false,
              },
            ],
          },
          {
            vehicleId: "106",
            crewSize: 1,
            isGrounded: false,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Morning",
                status: "open",
                driver: null,
                calledOutDriver: null,
                displayLabel: "★ OPEN SHIFT",
                isTappable: false,
                isDraggable: false,
                isDropTarget: false,
                isHighlighted: false,
              },
            ],
          },
        ],
      },
      {
        dayIdx: 1,
        weekNum: 1,
        displayWeekNum: 1,
        dayLabel: "Mon Oct 26",
        isoDate: "2026-10-26",
        weekdayIdx: 0,
        shift: "Morning",
        isToday: false,
        isFrozen: false,
        cells: [
          {
            vehicleId: "101",
            crewSize: 1,
            isGrounded: false,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Morning",
                status: "assigned",
                driver: "Alex",
                calledOutDriver: null,
                displayLabel: "Alex",
                isTappable: false,
                isDraggable: true,
                isDropTarget: true,
                isHighlighted: false,
              },
            ],
          },
          {
            vehicleId: "102",
            crewSize: 2,
            isGrounded: false,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Morning",
                status: "assigned",
                driver: "Taylor",
                calledOutDriver: null,
                displayLabel: "Taylor",
                isTappable: false,
                isDraggable: true,
                isDropTarget: true,
                isHighlighted: false,
              },
              {
                seatIdx: 2,
                shiftKey: "Morning__S2",
                status: "open",
                driver: null,
                calledOutDriver: null,
                displayLabel: "★ OPEN SEAT",
                isTappable: false,
                isDraggable: false,
                isDropTarget: true,
                isHighlighted: false,
              },
            ],
          },
          {
            vehicleId: "106",
            crewSize: 1,
            isGrounded: false,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Morning",
                status: "called_out",
                driver: null,
                calledOutDriver: "Jordan",
                displayLabel: "🚨 CALLED OUT: Jordan",
                isTappable: false,
                isDraggable: false,
                isDropTarget: true,
                isHighlighted: false,
              },
            ],
          },
        ],
      },
      {
        dayIdx: 2,
        weekNum: 1,
        displayWeekNum: 1,
        dayLabel: "Tue Oct 27",
        isoDate: "2026-10-27",
        weekdayIdx: 1,
        shift: "Afternoon",
        isToday: true,
        isFrozen: false,
        cells: [
          {
            vehicleId: "101",
            crewSize: 1,
            isGrounded: false,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Afternoon",
                status: "assigned",
                driver: "Alex",
                calledOutDriver: null,
                displayLabel: "Alex",
                isTappable: false,
                isDraggable: true,
                isDropTarget: true,
                isHighlighted: false,
              },
            ],
          },
          {
            vehicleId: "102",
            crewSize: 2,
            isGrounded: false,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Afternoon",
                status: "open",
                driver: null,
                calledOutDriver: null,
                displayLabel: "★ OPEN SEAT",
                isTappable: false,
                isDraggable: false,
                isDropTarget: true,
                isHighlighted: false,
              },
              {
                seatIdx: 2,
                shiftKey: "Afternoon__S2",
                status: "open",
                driver: null,
                calledOutDriver: null,
                displayLabel: "★ OPEN SEAT",
                isTappable: false,
                isDraggable: false,
                isDropTarget: true,
                isHighlighted: false,
              },
            ],
          },
          {
            vehicleId: "106",
            crewSize: 1,
            isGrounded: true,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Afternoon",
                status: "grounded",
                driver: null,
                calledOutDriver: null,
                displayLabel: "— Grounded",
                isTappable: false,
                isDraggable: false,
                isDropTarget: false,
                isHighlighted: false,
              },
            ],
          },
        ],
      },
    ],
    drivers: [
      {
        name: "Alex",
        shiftType: "Morning",
        isActive: true,
        twoPersonQualified: true,
        isFillIn: false,
        availableWeekdays: [0, 1, 2, 3, 4, 6],
        unavailableDays: [],
        workedDates: [
          "2026-10-21",
          "2026-10-22",
          "2026-10-23",
          "2026-10-24",
          "2026-10-25",
          "2026-10-26",
          "2026-10-27",
        ],
      },
      {
        name: "Taylor",
        shiftType: "Morning",
        isActive: true,
        twoPersonQualified: false,
        isFillIn: false,
        availableWeekdays: [0, 1, 2, 3, 4],
        unavailableDays: [2],
        workedDates: ["2026-10-26"],
      },
      {
        name: "Morgan",
        shiftType: "Afternoon",
        isActive: true,
        twoPersonQualified: true,
        isFillIn: true,
        availableWeekdays: [0, 1, 2, 3, 4],
        unavailableDays: [],
        workedDates: ["2026-10-21", "2026-10-22", "2026-10-23", "2026-10-24"],
      },
      {
        name: "FormerPat",
        shiftType: "Morning",
        isActive: false,
        twoPersonQualified: false,
        isFillIn: false,
        availableWeekdays: [0],
        unavailableDays: [],
        workedDates: [],
      },
    ],
    ...overrides,
  };
  return base;
}

describe("types contract guards", () => {
  it("exports BOARD_MODES and EDIT_TARGETS and accepts valid manager and redacted driver payloads", () => {
    expect(BOARD_MODES).toEqual(["read_only", "driver_pickup", "manager_edit"]);
    expect(EDIT_TARGETS).toEqual(["live", "draft"]);

    const mgrPayload = makeSamplePayload({ editTarget: "live" });
    expect(isBoardPayload(mgrPayload)).toBe(true);
    expect(isBoardPayload(makeSamplePayload({ editTarget: "draft" }))).toBe(true);
    expect(isBoardPayload(makeSamplePayload({ editTarget: null }))).toBe(true);

    const driverPayload = makeSamplePayload({
      boardMode: "driver_pickup",
      drivers: [
        {
          name: "Alex",
          shiftType: "Morning",
          isActive: true,
          twoPersonQualified: true,
          isFillIn: false,
        },
      ],
    });
    expect(isBoardPayload(driverPayload)).toBe(true);
  });

  it("rejects malformed or missing-field payloads", () => {
    expect(isBoardPayload(null)).toBe(false);
    expect(isBoardPayload({ boardMode: "invalid" })).toBe(false);
    expect(
      isBoardPayload({
        ...makeSamplePayload(),
        editTarget: "bogus",
      }),
    ).toBe(false);
    const badRowPayload = makeSamplePayload();
    // Corrupt one seat status at runtime to ensure deep validation rejects it
    const badSeat = badRowPayload.rows[0]?.cells[0]?.seats[0];
    if (badSeat) {
      (badSeat as unknown as Record<string, unknown>).status = "bogus";
    }
    expect(isBoardPayload(badRowPayload)).toBe(false);
  });
});

describe("guardrails evaluator and staging reducer", () => {
  it("blocks frozen, grounded, called-out source, inactive roster, and double-booked drops", () => {
    const payload = makeSamplePayload();

    const alexDay1: DragSource = {
      kind: "seat",
      slot: { day_idx: 1, vehicle_id: "101", shift_key: "Morning" },
      driver: "Alex",
    };

    // Frozen target
    const frozenEval = evaluateDropTarget(payload, payload.rows, alexDay1, {
      day_idx: 0,
      vehicle_id: "102",
      shift_key: "Morning",
    });
    expect(frozenEval.validity).toBe("blocked");
    expect(frozenEval.reasons[0]).toContain("frozen");

    // Grounded target
    const groundedEval = evaluateDropTarget(payload, payload.rows, alexDay1, {
      day_idx: 2,
      vehicle_id: "106",
      shift_key: "Afternoon",
    });
    expect(groundedEval.validity).toBe("blocked");
    expect(groundedEval.reasons[0]).toContain("grounded");

    // CALLED OUT cell as drag source (D-010)
    const calledOutSource: DragSource = {
      kind: "seat",
      slot: { day_idx: 1, vehicle_id: "106", shift_key: "Morning" },
      driver: "Jordan",
    };
    const coSourceEval = evaluateDropTarget(payload, payload.rows, calledOutSource, {
      day_idx: 1,
      vehicle_id: "102",
      shift_key: "Morning__S2",
    });
    expect(coSourceEval.validity).toBe("blocked");
    expect(coSourceEval.reasons[0]).toContain("CALLED OUT");

    // Same-day double-booking (Alex already works day 2 on Van 101)
    const doubleBookEval = evaluateDropTarget(payload, payload.rows, alexDay1, {
      day_idx: 2,
      vehicle_id: "102",
      shift_key: "Afternoon",
    });
    expect(doubleBookEval.validity).toBe("blocked");
    expect(doubleBookEval.reasons[0]).toContain("already scheduled");

    // Inactive driver from roster
    const inactiveEval = evaluateDropTarget(
      payload,
      payload.rows,
      { kind: "roster", driver: "FormerPat" },
      { day_idx: 1, vehicle_id: "102", shift_key: "Morning__S2" },
    );
    expect(inactiveEval.validity).toBe("blocked");
    expect(inactiveEval.reasons[0]).toContain("not on the active");
  });

  it("allows backfill drop onto CALLED OUT cell and emits soft guardrail warnings", () => {
    const payload = makeSamplePayload();

    // Morgan (Afternoon driver) backfilling Morning CALLED OUT slot on Day 1 -> valid with shift mismatch warning
    const backfillEval = evaluateDropTarget(
      payload,
      payload.rows,
      { kind: "roster", driver: "Morgan" },
      { day_idx: 1, vehicle_id: "106", shift_key: "Morning" },
    );
    expect(backfillEval.validity).toBe("warning");
    expect(backfillEval.actionKind).toBe("assign");
    expect(backfillEval.warnings.some((w) => w.includes("Shift Mismatch"))).toBe(true);

    // Taylor (non-2-crew, PTO day 2) assigned to 2-crew Day 2 Afternoon -> multiple soft warnings
    const taylorEval = evaluateDropTarget(
      payload,
      payload.rows,
      { kind: "roster", driver: "Taylor" },
      { day_idx: 2, vehicle_id: "102", shift_key: "Afternoon__S2" },
    );
    expect(taylorEval.validity).toBe("warning");
    expect(taylorEval.warnings.some((w) => w.includes("2-Crew Warning"))).toBe(true);
    expect(taylorEval.warnings.some((w) => w.includes("PTO Warning"))).toBe(true);

    // Morgan assigned to Day 2 Van 102 Afternoon (Afternoon driver, 2-crew qualified, available Tue) -> clean green valid
    const cleanEval = evaluateDropTarget(
      payload,
      payload.rows,
      { kind: "roster", driver: "Morgan" },
      { day_idx: 2, vehicle_id: "102", shift_key: "Afternoon" },
    );
    expect(cleanEval.validity).toBe("valid");
    expect(cleanEval.actionKind).toBe("assign");
    expect(cleanEval.warnings).toEqual([]);
  });

  it("evaluates >6-day consecutive streaks accurately using UTC calendar math", () => {
    expect(
      computeMaxConsecutiveStreak([
        "2026-10-21",
        "2026-10-22",
        "2026-10-23",
        "2026-10-24",
        "2026-10-25",
        "2026-10-26",
        "2026-10-27",
      ]),
    ).toBe(7);

    const payload = makeSamplePayload();
    // Moving Alex (who works Oct 21..27 = 7 days) off Day 1 or swapping doesn't crash;
    // assigning Morgan (worked Oct 21..24) + Day 0/1/2: check streak warning when assigning Alex to an extra day
    const rowsWithoutAlexDay2 = applyStagedEditsToRows(payload, [
      {
        kind: "open",
        target: { day_idx: 2, vehicle_id: "101", shift_key: "Afternoon" },
      },
    ]);
    // Now Alex works Oct 21..26 (6 days). Assigning Alex back to Day 2 (Oct 27) triggers 7-day Streak Warning!
    const streakEval = evaluateDropTarget(
      payload,
      rowsWithoutAlexDay2,
      { kind: "roster", driver: "Alex" },
      { day_idx: 2, vehicle_id: "102", shift_key: "Afternoon" },
    );
    expect(streakEval.validity).toBe("warning");
    expect(streakEval.warnings.some((w) => w.includes("7 consecutive days"))).toBe(true);
  });

  it("manages staged move, swap, assign, and open edits with Undo, Redo, and Discard", () => {
    const payload = makeSamplePayload();
    let state = INITIAL_STAGING_STATE;

    state = boardStagingReducer(state, {
      type: "stage_edit",
      edit: {
        kind: "move",
        source: { day_idx: 1, vehicle_id: "102", shift_key: "Morning" },
        target: { day_idx: 1, vehicle_id: "106", shift_key: "Morning" },
      },
    });
    state = boardStagingReducer(state, {
      type: "stage_edit",
      edit: {
        kind: "assign",
        target: { day_idx: 1, vehicle_id: "102", shift_key: "Morning" },
        driver: "Morgan",
      },
    });
    expect(state.edits).toHaveLength(2);

    const stagedRows = applyStagedEditsToRows(payload, state.edits);
    expect(stagedRows[1]?.cells[2]?.seats[0]?.driver).toBe("Taylor"); // backfilled CALLED OUT
    expect(stagedRows[1]?.cells[1]?.seats[0]?.driver).toBe("Morgan"); // assigned after move
    expect(computeScheduledShiftCounts(stagedRows).get("morgan")).toBe(1);

    // Undo restores Taylor back onto Van 102 and leaves Van 106 backfilled by Taylor? No, undo removes Morgan assign!
    state = boardStagingReducer(state, { type: "undo" });
    expect(state.edits).toHaveLength(1);
    const afterUndoRows = applyStagedEditsToRows(payload, state.edits);
    expect(afterUndoRows[1]?.cells[1]?.seats[0]?.status).toBe("open");
    expect(afterUndoRows[1]?.cells[2]?.seats[0]?.driver).toBe("Taylor");

    // Redo re-applies Morgan
    state = boardStagingReducer(state, { type: "redo" });
    expect(state.edits).toHaveLength(2);

    // Swap Alex (Day 1 Van 101) and Morgan (Day 1 Van 102)
    state = boardStagingReducer(state, {
      type: "stage_edit",
      edit: {
        kind: "swap",
        source: { day_idx: 1, vehicle_id: "101", shift_key: "Morning" },
        target: { day_idx: 1, vehicle_id: "102", shift_key: "Morning" },
      },
    });
    const swappedRows = applyStagedEditsToRows(payload, state.edits);
    expect(swappedRows[1]?.cells[0]?.seats[0]?.driver).toBe("Morgan");
    expect(swappedRows[1]?.cells[1]?.seats[0]?.driver).toBe("Alex");

    // Discard resets everything
    state = boardStagingReducer(state, { type: "discard" });
    expect(state.edits).toEqual([]);
    expect(state.redoStack).toEqual([]);
  });

  it("computes full-cycle roster shift counts from scheduledShifts plus staged visible delta under week filters", () => {
    const payload = makeSamplePayload({
      weekFilter: 1,
      drivers: [
        {
          name: "Alex",
          shiftType: "Morning",
          isActive: true,
          twoPersonQualified: true,
          isFillIn: false,
          scheduledShifts: 5, // 3 visible in Week 1 rows + 2 in Week 2
          target2wk: 8,
        },
        {
          name: "Taylor",
          shiftType: "Morning",
          isActive: true,
          twoPersonQualified: false,
          isFillIn: false,
          scheduledShifts: 4, // 1 visible in Week 1 rows + 3 in Week 2
          target2wk: 8,
        },
        {
          name: "Morgan",
          shiftType: "Afternoon",
          isActive: true,
          twoPersonQualified: true,
          isFillIn: true,
          scheduledShifts: 3, // 0 visible in Week 1 rows + 3 in Week 2
          target2wk: 6,
        },
      ],
    });

    // Unstaged: full 14-day baselines are preserved even though only Week 1 rows are present
    const baseTotals = computeRosterShiftCounts(payload, payload.rows);
    expect(baseTotals.get("alex")).toBe(5);
    expect(baseTotals.get("taylor")).toBe(4);
    expect(baseTotals.get("morgan")).toBe(3);

    // Move Taylor onto CALLED OUT (net 0 delta), assign Morgan (+1), and vacate Alex (-1)
    const stagedRows = applyStagedEditsToRows(payload, [
      {
        kind: "move",
        source: { day_idx: 1, vehicle_id: "102", shift_key: "Morning" },
        target: { day_idx: 1, vehicle_id: "106", shift_key: "Morning" },
      },
      {
        kind: "assign",
        target: { day_idx: 2, vehicle_id: "102", shift_key: "Afternoon" },
        driver: "Morgan",
      },
      {
        kind: "open",
        target: { day_idx: 2, vehicle_id: "101", shift_key: "Afternoon" },
      },
    ]);
    const stagedTotals = computeRosterShiftCounts(payload, stagedRows);
    expect(stagedTotals.get("alex")).toBe(4);
    expect(stagedTotals.get("taylor")).toBe(4);
    expect(stagedTotals.get("morgan")).toBe(4);

    // When scheduledShifts is omitted, falls back to visible staged counts
    const noBaselinePayload = makeSamplePayload({ weekFilter: 2 });
    const fallbackTotals = computeRosterShiftCounts(noBaselinePayload, stagedRows);
    expect(fallbackTotals.get("alex")).toBe(2);
    expect(fallbackTotals.get("morgan")).toBe(1);
  });
});
