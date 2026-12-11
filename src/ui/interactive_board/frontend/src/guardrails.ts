import type {
  BoardCell,
  BoardDriver,
  BoardEditActionPayload,
  BoardEditKind,
  BoardPayload,
  BoardRow,
  BoardSeat,
  BoardSlotRefPayload,
} from "./types";

export type DragSource =
  | {
      kind: "seat";
      slot: BoardSlotRefPayload;
      driver: string;
    }
  | {
      kind: "roster";
      driver: string;
    };

export type DropValidity = "valid" | "warning" | "blocked";

export interface DropEvaluation {
  validity: DropValidity;
  actionKind: BoardEditKind | null;
  reasons: string[];
  warnings: string[];
}

export interface BoardStagingState {
  edits: BoardEditActionPayload[];
  redoStack: BoardEditActionPayload[];
}

export type BoardStagingAction =
  | { type: "stage_edit"; edit: BoardEditActionPayload }
  | { type: "undo" }
  | { type: "redo" }
  | { type: "discard" };

export const INITIAL_STAGING_STATE: BoardStagingState = {
  edits: [],
  redoStack: [],
};

export function slotsEqual(a: BoardSlotRefPayload, b: BoardSlotRefPayload): boolean {
  return a.day_idx === b.day_idx && a.vehicle_id === b.vehicle_id && a.shift_key === b.shift_key;
}

/**
 * Pure reducer managing locally staged Manager edits with Undo, Redo, and Discard.
 */
export function boardStagingReducer(
  state: BoardStagingState,
  action: BoardStagingAction,
): BoardStagingState {
  switch (action.type) {
    case "stage_edit": {
      const { edit } = action;
      if (
        (edit.kind === "move" || edit.kind === "swap") &&
        edit.source != null &&
        slotsEqual(edit.source, edit.target)
      ) {
        return state;
      }
      return {
        edits: [...state.edits, edit],
        redoStack: [],
      };
    }
    case "undo": {
      if (state.edits.length === 0) {
        return state;
      }
      const popped = state.edits[state.edits.length - 1];
      if (!popped) {
        return state;
      }
      return {
        edits: state.edits.slice(0, -1),
        redoStack: [...state.redoStack, popped],
      };
    }
    case "redo": {
      if (state.redoStack.length === 0) {
        return state;
      }
      const restored = state.redoStack[state.redoStack.length - 1];
      if (!restored) {
        return state;
      }
      return {
        edits: [...state.edits, restored],
        redoStack: state.redoStack.slice(0, -1),
      };
    }
    case "discard": {
      if (state.edits.length === 0 && state.redoStack.length === 0) {
        return state;
      }
      return INITIAL_STAGING_STATE;
    }
  }
}

function cloneRows(rows: readonly BoardRow[]): BoardRow[] {
  return rows.map((row) => ({
    ...row,
    cells: row.cells.map((cell) => ({
      ...cell,
      seats: cell.seats.map((seat) => ({ ...seat })),
    })),
  }));
}

interface LocatedSeat {
  row: BoardRow;
  cell: BoardCell;
  seat: BoardSeat;
}

function locateSeat(rows: readonly BoardRow[], slot: BoardSlotRefPayload): LocatedSeat | null {
  for (const row of rows) {
    if (row.dayIdx !== slot.day_idx) {
      continue;
    }
    for (const cell of row.cells) {
      if (cell.vehicleId !== slot.vehicle_id) {
        continue;
      }
      for (const seat of cell.seats) {
        if (seat.shiftKey === slot.shift_key) {
          return { row, cell, seat };
        }
      }
    }
  }
  return null;
}

function openSeatLabel(crewSize: number): string {
  return crewSize === 2 ? "★ OPEN SEAT" : "★ OPEN SHIFT";
}

function setSeatAssigned(
  seat: BoardSeat,
  driverName: string,
  highlightLower: string,
  canEdit: boolean,
): void {
  seat.status = "assigned";
  seat.driver = driverName;
  seat.calledOutDriver = null;
  seat.displayLabel = driverName;
  seat.isTappable = false;
  seat.isDraggable = canEdit;
  seat.isDropTarget = canEdit;
  seat.isHighlighted = Boolean(highlightLower && driverName.toLowerCase() === highlightLower);
}

function setSeatOpen(
  seat: BoardSeat,
  crewSize: number,
  canEdit: boolean,
  isDriverMode: boolean,
): void {
  seat.status = "open";
  seat.driver = null;
  seat.calledOutDriver = null;
  seat.displayLabel = openSeatLabel(crewSize);
  seat.isTappable = isDriverMode && canEdit;
  seat.isDraggable = false;
  seat.isDropTarget = canEdit;
  seat.isHighlighted = false;
}

/**
 * Applies locally staged Manager edits onto a cloned `BoardRow[]` preview grid.
 * Preserves frozen/grounded restrictions and treats `called_out` slots as backfill-only targets.
 */
export function applyStagedEditsToRows(
  payload: BoardPayload,
  edits: readonly BoardEditActionPayload[],
): BoardRow[] {
  const rows = cloneRows(payload.rows);
  if (edits.length === 0) {
    return rows;
  }

  const hlRaw = payload.highlightDriver.trim();
  const highlightLower = hlRaw && hlRaw.toUpperCase() !== "ALL" ? hlRaw.toLowerCase() : "";
  const isManagerMode = payload.boardMode === "manager_edit" && !payload.dbReadError;
  const isDriverMode = payload.boardMode === "driver_pickup" && !payload.dbReadError;

  for (const edit of edits) {
    const targetLoc = locateSeat(rows, edit.target);
    if (!targetLoc || targetLoc.row.isFrozen || targetLoc.cell.isGrounded) {
      continue;
    }
    const targetEditable = isManagerMode && !targetLoc.row.isFrozen && !targetLoc.cell.isGrounded;

    if (edit.kind === "move" && edit.source != null) {
      const sourceLoc = locateSeat(rows, edit.source);
      if (
        !sourceLoc ||
        sourceLoc.row.isFrozen ||
        sourceLoc.cell.isGrounded ||
        slotsEqual(edit.source, edit.target) ||
        sourceLoc.seat.status !== "assigned" ||
        !sourceLoc.seat.driver
      ) {
        continue;
      }
      if (targetLoc.seat.status === "assigned") {
        continue;
      }
      const movingDriver = sourceLoc.seat.driver;
      const sourceEditable = isManagerMode && !sourceLoc.row.isFrozen && !sourceLoc.cell.isGrounded;
      setSeatAssigned(targetLoc.seat, movingDriver, highlightLower, targetEditable);
      setSeatOpen(sourceLoc.seat, sourceLoc.cell.crewSize, sourceEditable, isDriverMode);
    } else if (edit.kind === "swap" && edit.source != null) {
      const sourceLoc = locateSeat(rows, edit.source);
      if (
        !sourceLoc ||
        sourceLoc.row.isFrozen ||
        sourceLoc.cell.isGrounded ||
        slotsEqual(edit.source, edit.target) ||
        sourceLoc.seat.status === "called_out" ||
        targetLoc.seat.status === "called_out"
      ) {
        continue;
      }
      const srcDriver = sourceLoc.seat.status === "assigned" ? sourceLoc.seat.driver : null;
      const tgtDriver = targetLoc.seat.status === "assigned" ? targetLoc.seat.driver : null;
      if (!srcDriver && !tgtDriver) {
        continue;
      }
      const sourceEditable = isManagerMode && !sourceLoc.row.isFrozen && !sourceLoc.cell.isGrounded;
      if (tgtDriver) {
        setSeatAssigned(sourceLoc.seat, tgtDriver, highlightLower, sourceEditable);
      } else {
        setSeatOpen(sourceLoc.seat, sourceLoc.cell.crewSize, sourceEditable, isDriverMode);
      }
      if (srcDriver) {
        setSeatAssigned(targetLoc.seat, srcDriver, highlightLower, targetEditable);
      } else {
        setSeatOpen(targetLoc.seat, targetLoc.cell.crewSize, targetEditable, isDriverMode);
      }
    } else if (edit.kind === "assign" && edit.driver) {
      const driverName = edit.driver.trim();
      if (!driverName) {
        continue;
      }
      setSeatAssigned(targetLoc.seat, driverName, highlightLower, targetEditable);
    } else if (edit.kind === "open") {
      if (targetLoc.seat.status === "called_out") {
        continue;
      }
      setSeatOpen(targetLoc.seat, targetLoc.cell.crewSize, targetEditable, isDriverMode);
    }
  }

  return rows;
}

function parseIsoDayMs(isoDate: string): number | null {
  const clean = isoDate.slice(0, 10);
  const parts = clean.split("-");
  if (parts.length !== 3) {
    return null;
  }
  const year = Number(parts[0]);
  const month = Number(parts[1]);
  const day = Number(parts[2]);
  if (!Number.isInteger(year) || !Number.isInteger(month) || !Number.isInteger(day)) {
    return null;
  }
  return Date.UTC(year, month - 1, day);
}

/**
 * Computes the longest consecutive working-day streak from ISO date strings (`YYYY-MM-DD`).
 */
export function computeMaxConsecutiveStreak(isoDates: Iterable<string>): number {
  const uniqueMs = new Set<number>();
  for (const iso of isoDates) {
    const ms = parseIsoDayMs(iso);
    if (ms !== null) {
      uniqueMs.add(ms);
    }
  }
  if (uniqueMs.size === 0) {
    return 0;
  }
  const sorted = Array.from(uniqueMs).sort((a, b) => a - b);
  let maxStreak = 1;
  let curStreak = 1;
  const ONE_DAY_MS = 86_400_000;
  for (let i = 1; i < sorted.length; i += 1) {
    const prev = sorted[i - 1];
    const curr = sorted[i];
    if (prev !== undefined && curr !== undefined && curr - prev === ONE_DAY_MS) {
      curStreak += 1;
      if (curStreak > maxStreak) {
        maxStreak = curStreak;
      }
    } else {
      curStreak = 1;
    }
  }
  return maxStreak;
}

function isDriverScheduledOnDay(
  rows: readonly BoardRow[],
  dayIdx: number,
  driverName: string,
  ignoreSlot?: BoardSlotRefPayload,
): boolean {
  const targetLower = driverName.trim().toLowerCase();
  for (const row of rows) {
    if (row.dayIdx !== dayIdx) {
      continue;
    }
    for (const cell of row.cells) {
      for (const seat of cell.seats) {
        if (
          ignoreSlot &&
          slotsEqual(
            { day_idx: dayIdx, vehicle_id: cell.vehicleId, shift_key: seat.shiftKey },
            ignoreSlot,
          )
        ) {
          continue;
        }
        if (seat.status === "assigned" && seat.driver?.toLowerCase() === targetLower) {
          return true;
        }
      }
    }
  }
  return false;
}

function computeDriverProjectedStreak(
  rows: readonly BoardRow[],
  driverInfo: BoardDriver,
  addDayIdxs: readonly number[],
  removeDayIdxs: readonly number[],
): number {
  const driverLower = driverInfo.name.trim().toLowerCase();
  const blockIsoDates = new Set<string>();
  const dayIdxToIso = new Map<number, string>();
  const currentBlockWorked = new Set<string>();

  for (const row of rows) {
    const iso = row.isoDate.slice(0, 10);
    blockIsoDates.add(iso);
    dayIdxToIso.set(row.dayIdx, iso);
    for (const cell of row.cells) {
      for (const seat of cell.seats) {
        if (seat.status === "assigned" && seat.driver?.toLowerCase() === driverLower) {
          currentBlockWorked.add(iso);
        }
      }
    }
  }

  const workedSet = new Set<string>();
  for (const dt of driverInfo.workedDates ?? []) {
    const iso = dt.slice(0, 10);
    if (!blockIsoDates.has(iso)) {
      workedSet.add(iso);
    }
  }
  for (const iso of currentBlockWorked) {
    workedSet.add(iso);
  }
  for (const remDay of removeDayIdxs) {
    const iso = dayIdxToIso.get(remDay);
    if (iso) {
      workedSet.delete(iso);
    }
  }
  for (const addDay of addDayIdxs) {
    const iso = dayIdxToIso.get(addDay);
    if (iso) {
      workedSet.add(iso);
    }
  }
  return computeMaxConsecutiveStreak(workedSet);
}

function collectPlacementWarnings(
  payload: BoardPayload,
  rows: readonly BoardRow[],
  driverInfo: BoardDriver | undefined,
  driverName: string,
  destRow: BoardRow,
  destCell: BoardCell,
  addDayIdxs: readonly number[],
  removeDayIdxs: readonly number[],
): string[] {
  const warnings: string[] = [];
  if (!driverInfo) {
    return warnings;
  }
  if (destCell.crewSize === 2 && !driverInfo.twoPersonQualified) {
    warnings.push(
      `2-Crew Warning: ${driverName} is not 2-Person Qualified for Van ${destCell.vehicleId}.`,
    );
  }
  if (driverInfo.unavailableDays?.includes(destRow.dayIdx)) {
    warnings.push(`PTO Warning: ${driverName} is marked unavailable on ${destRow.dayLabel}.`);
  }
  if (
    driverInfo.availableWeekdays !== undefined &&
    !driverInfo.availableWeekdays.includes(destRow.weekdayIdx)
  ) {
    warnings.push(
      `Availability Warning: ${driverName} is normally unavailable on ${destRow.dayLabel}.`,
    );
  }
  if (driverInfo.shiftType !== destRow.shift) {
    warnings.push(
      `Shift Mismatch: ${driverName} (${driverInfo.shiftType}) assigned to ${destRow.shift}.`,
    );
  }
  const streakLimit = payload.maxConsecutiveDaysLimit || 6;
  const maxStreak = computeDriverProjectedStreak(rows, driverInfo, addDayIdxs, removeDayIdxs);
  if (maxStreak > streakLimit) {
    warnings.push(
      `Streak Warning: ${driverName} would work ${maxStreak} consecutive days (limit ${streakLimit}).`,
    );
  }
  return warnings;
}

/**
 * Computes active shift count for each driver on the current staged board grid.
 */
export function computeScheduledShiftCounts(rows: readonly BoardRow[]): Map<string, number> {
  const counts = new Map<string, number>();
  for (const row of rows) {
    for (const cell of row.cells) {
      for (const seat of cell.seats) {
        if (seat.status === "assigned" && seat.driver) {
          const key = seat.driver.trim().toLowerCase();
          counts.set(key, (counts.get(key) ?? 0) + 1);
        }
      }
    }
  }
  return counts;
}

/**
 * Computes full-cycle driver shift counts by applying the visible staged delta
 * (`stagedRows` minus `payload.rows`) onto each driver's `scheduledShifts` baseline.
 * Falls back to `stagedRows` counts when `scheduledShifts` is omitted.
 */
export function computeRosterShiftCounts(
  payload: BoardPayload,
  stagedRows: readonly BoardRow[],
): Map<string, number> {
  const baseCounts = computeScheduledShiftCounts(payload.rows);
  const stagedCounts = computeScheduledShiftCounts(stagedRows);
  const totals = new Map<string, number>();

  for (const drv of payload.drivers) {
    const key = drv.name.trim().toLowerCase();
    const baseVisible = baseCounts.get(key) ?? 0;
    const stagedVisible = stagedCounts.get(key) ?? 0;
    const baseline = drv.scheduledShifts ?? baseVisible;
    totals.set(key, Math.max(0, baseline + (stagedVisible - baseVisible)));
  }

  for (const [key, stagedVisible] of stagedCounts) {
    if (!totals.has(key)) {
      totals.set(key, stagedVisible);
    }
  }
  return totals;
}

/**
 * Evaluates whether dropping `dragSource` onto `targetSlot` is valid (green),
 * allowed with soft guardrail warnings (amber), or blocked by hard rules (red).
 */
export function evaluateDropTarget(
  payload: BoardPayload,
  rows: readonly BoardRow[],
  dragSource: DragSource,
  targetSlot: BoardSlotRefPayload,
): DropEvaluation {
  if (payload.dbReadError || payload.boardMode !== "manager_edit") {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: ["Editing is disabled in read-only or degraded database mode."],
      warnings: [],
    };
  }

  const targetLoc = locateSeat(rows, targetSlot);
  if (!targetLoc) {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: ["Target slot not found."],
      warnings: [],
    };
  }
  if (targetLoc.row.isFrozen) {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: [`${targetLoc.row.dayLabel} is frozen and cannot be edited.`],
      warnings: [],
    };
  }
  if (targetLoc.cell.isGrounded || targetLoc.seat.status === "grounded") {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: [`Van ${targetLoc.cell.vehicleId} is grounded on ${targetLoc.row.dayLabel}.`],
      warnings: [],
    };
  }

  const driverByLower = new Map<string, BoardDriver>();
  for (const drv of payload.drivers) {
    driverByLower.set(drv.name.trim().toLowerCase(), drv);
  }

  if (dragSource.kind === "roster") {
    const drvInfo = driverByLower.get(dragSource.driver.trim().toLowerCase());
    if (!drvInfo?.isActive) {
      return {
        validity: "blocked",
        actionKind: null,
        reasons: [`${dragSource.driver} is not on the active driver roster.`],
        warnings: [],
      };
    }
    if (
      targetLoc.seat.status === "assigned" &&
      targetLoc.seat.driver?.toLowerCase() === drvInfo.name.toLowerCase()
    ) {
      return {
        validity: "blocked",
        actionKind: null,
        reasons: [`${drvInfo.name} is already assigned to this slot.`],
        warnings: [],
      };
    }
    if (isDriverScheduledOnDay(rows, targetLoc.row.dayIdx, drvInfo.name, targetSlot)) {
      return {
        validity: "blocked",
        actionKind: null,
        reasons: [
          `${drvInfo.name} is already scheduled on ${targetLoc.row.dayLabel}; same-day double-booking is blocked.`,
        ],
        warnings: [],
      };
    }
    const warnings = collectPlacementWarnings(
      payload,
      rows,
      drvInfo,
      drvInfo.name,
      targetLoc.row,
      targetLoc.cell,
      [targetLoc.row.dayIdx],
      [],
    );
    return {
      validity: warnings.length > 0 ? "warning" : "valid",
      actionKind: "assign",
      reasons: [],
      warnings,
    };
  }

  // dragSource.kind === "seat"
  const sourceLoc = locateSeat(rows, dragSource.slot);
  if (!sourceLoc) {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: ["Source slot not found."],
      warnings: [],
    };
  }
  if (slotsEqual(dragSource.slot, targetSlot)) {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: ["Drop onto a different slot to move or swap."],
      warnings: [],
    };
  }
  if (sourceLoc.row.isFrozen || sourceLoc.cell.isGrounded || sourceLoc.seat.status === "grounded") {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: ["Source slot is frozen or grounded."],
      warnings: [],
    };
  }
  if (sourceLoc.seat.status === "called_out") {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: [
        "CALLED OUT cells cannot be dragged; drop a replacement driver onto them to backfill.",
      ],
      warnings: [],
    };
  }
  if (sourceLoc.seat.status !== "assigned" || !sourceLoc.seat.driver) {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: ["Source slot has no assigned driver."],
      warnings: [],
    };
  }

  const srcDriver = sourceLoc.seat.driver;
  const srcDriverInfo = driverByLower.get(srcDriver.toLowerCase());
  const sameDay = sourceLoc.row.dayIdx === targetLoc.row.dayIdx;

  if (targetLoc.seat.status === "open" || targetLoc.seat.status === "called_out") {
    if (!sameDay && isDriverScheduledOnDay(rows, targetLoc.row.dayIdx, srcDriver)) {
      return {
        validity: "blocked",
        actionKind: null,
        reasons: [
          `${srcDriver} is already scheduled on ${targetLoc.row.dayLabel}; same-day double-booking is blocked.`,
        ],
        warnings: [],
      };
    }
    const warnings = collectPlacementWarnings(
      payload,
      rows,
      srcDriverInfo,
      srcDriver,
      targetLoc.row,
      targetLoc.cell,
      [targetLoc.row.dayIdx],
      [sourceLoc.row.dayIdx],
    );
    return {
      validity: warnings.length > 0 ? "warning" : "valid",
      actionKind: "move",
      reasons: [],
      warnings,
    };
  }

  // targetLoc.seat.status === "assigned" -> swap
  const tgtDriver = targetLoc.seat.driver;
  if (!tgtDriver) {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: ["Target slot has no assigned driver."],
      warnings: [],
    };
  }
  if (tgtDriver.toLowerCase() === srcDriver.toLowerCase()) {
    return {
      validity: "blocked",
      actionKind: null,
      reasons: ["Cannot swap a driver with themselves."],
      warnings: [],
    };
  }
  if (!sameDay) {
    if (isDriverScheduledOnDay(rows, targetLoc.row.dayIdx, srcDriver, targetSlot)) {
      return {
        validity: "blocked",
        actionKind: null,
        reasons: [
          `${srcDriver} is already scheduled on ${targetLoc.row.dayLabel}; same-day double-booking is blocked.`,
        ],
        warnings: [],
      };
    }
    if (isDriverScheduledOnDay(rows, sourceLoc.row.dayIdx, tgtDriver, dragSource.slot)) {
      return {
        validity: "blocked",
        actionKind: null,
        reasons: [
          `${tgtDriver} is already scheduled on ${sourceLoc.row.dayLabel}; same-day double-booking is blocked.`,
        ],
        warnings: [],
      };
    }
  }

  const tgtDriverInfo = driverByLower.get(tgtDriver.toLowerCase());
  const warnings = [
    ...collectPlacementWarnings(
      payload,
      rows,
      srcDriverInfo,
      srcDriver,
      targetLoc.row,
      targetLoc.cell,
      [targetLoc.row.dayIdx],
      [sourceLoc.row.dayIdx],
    ),
    ...collectPlacementWarnings(
      payload,
      rows,
      tgtDriverInfo,
      tgtDriver,
      sourceLoc.row,
      sourceLoc.cell,
      [sourceLoc.row.dayIdx],
      [targetLoc.row.dayIdx],
    ),
  ];

  return {
    validity: warnings.length > 0 ? "warning" : "valid",
    actionKind: "swap",
    reasons: [],
    warnings,
  };
}
