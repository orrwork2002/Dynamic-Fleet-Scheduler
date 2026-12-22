export const BOARD_MODES = ["read_only", "driver_pickup", "manager_edit"] as const;

export type BoardMode = (typeof BOARD_MODES)[number];

export const EDIT_TARGETS = ["live", "draft"] as const;

export type EditTarget = (typeof EDIT_TARGETS)[number];

export const SEAT_STATUSES = ["assigned", "open", "called_out", "grounded"] as const;

export type SeatStatus = (typeof SEAT_STATUSES)[number];

export const SHIFT_NAMES = ["Morning", "Afternoon"] as const;

export type ShiftName = (typeof SHIFT_NAMES)[number];

export const BOARD_EDIT_KINDS = ["move", "swap", "assign", "open"] as const;

export type BoardEditKind = (typeof BOARD_EDIT_KINDS)[number];

export const ATTENDANCE_ACTION_MODES = ["callout", "tardy"] as const;

export type AttendanceActionMode = (typeof ATTENDANCE_ACTION_MODES)[number];

export interface BoardVehicle {
  vehicleId: string;
  status: string;
  isActive: boolean;
  crewSize: number;
  groundedFromDayIdx: number | null;
}

export interface BoardSeat {
  seatIdx: number;
  shiftKey: string;
  status: SeatStatus;
  driver: string | null;
  calledOutDriver: string | null;
  displayLabel: string;
  isTappable: boolean;
  isDraggable: boolean;
  isDropTarget: boolean;
  isHighlighted: boolean;
}

export interface BoardCell {
  vehicleId: string;
  crewSize: number;
  isGrounded: boolean;
  seats: BoardSeat[];
}

export interface BoardRow {
  dayIdx: number;
  weekNum: number;
  displayWeekNum: number;
  dayLabel: string;
  isoDate: string;
  weekdayIdx: number;
  shift: ShiftName;
  isToday: boolean;
  isFrozen: boolean;
  cells: BoardCell[];
}

export interface BoardDriver {
  name: string;
  shiftType: string;
  isActive: boolean;
  twoPersonQualified: boolean;
  isFillIn: boolean;
  availableWeekdays?: number[] | undefined;
  unavailableDays?: number[] | undefined;
  preferredVehicles?: string[] | undefined;
  maxConsecutiveDays?: number | undefined;
  target2wk?: number | undefined;
  scheduledShifts?: number | undefined;
  workedDates?: string[] | undefined;
}

export interface BoardPayload {
  boardMode: BoardMode;
  editTarget?: EditTarget | null | undefined;
  blockId: string;
  blockLabel: string;
  isPrimary: boolean;
  weekFilter: number;
  weekOffset: number;
  highlightDriver: string;
  todayIso: string;
  freezeBeforeDayIdx: number;
  maxConsecutiveDaysLimit: number;
  dbReadError: boolean;
  canQuickLogAttendance?: boolean | undefined;
  versionToken: string | null;
  vehicles: BoardVehicle[];
  rows: BoardRow[];
  drivers: BoardDriver[];
}

export interface BoardSlotRefPayload {
  day_idx: number;
  vehicle_id: string;
  shift_key: string;
}

export interface BoardEditActionPayload {
  kind: BoardEditKind;
  target: BoardSlotRefPayload;
  source?: BoardSlotRefPayload | null | undefined;
  driver?: string | null | undefined;
}

export interface BoardPickupTapEvent {
  event_id: number;
  type: "pickup_tap";
  block_id: string;
  slot: BoardSlotRefPayload;
}

export interface BoardSaveBatchEvent {
  event_id: number;
  type: "save_edits";
  block_id: string;
  version_token: string | null;
  edits: BoardEditActionPayload[];
}

export interface BoardAttendanceActionEvent {
  event_id: number;
  type: "attendance_action";
  block_id: string;
  action: AttendanceActionMode;
  slot: BoardSlotRefPayload;
  driver_name: string;
  iso_date: string;
  shift: ShiftName;
}

export type BoardComponentEvent =
  | BoardPickupTapEvent
  | BoardSaveBatchEvent
  | BoardAttendanceActionEvent;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === "string");
}

function isNumberArray(value: unknown): value is number[] {
  return (
    Array.isArray(value) && value.every((item) => typeof item === "number" && Number.isFinite(item))
  );
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function isOneOf<T extends readonly string[]>(value: unknown, allowed: T): value is T[number] {
  return typeof value === "string" && (allowed as readonly string[]).includes(value);
}

/**
 * Runtime type guard validating a `BoardVehicle` serialized by `src/board_actions.py`.
 */
export function isBoardVehicle(value: unknown): value is BoardVehicle {
  if (!isRecord(value)) {
    return false;
  }
  return (
    typeof value.vehicleId === "string" &&
    typeof value.status === "string" &&
    typeof value.isActive === "boolean" &&
    isFiniteNumber(value.crewSize) &&
    (value.groundedFromDayIdx === null || isFiniteNumber(value.groundedFromDayIdx))
  );
}

/**
 * Runtime type guard validating a `BoardSeat` serialized by `src/board_actions.py`.
 */
export function isBoardSeat(value: unknown): value is BoardSeat {
  if (!isRecord(value)) {
    return false;
  }
  return (
    isFiniteNumber(value.seatIdx) &&
    typeof value.shiftKey === "string" &&
    isOneOf(value.status, SEAT_STATUSES) &&
    isNullableString(value.driver) &&
    isNullableString(value.calledOutDriver) &&
    typeof value.displayLabel === "string" &&
    typeof value.isTappable === "boolean" &&
    typeof value.isDraggable === "boolean" &&
    typeof value.isDropTarget === "boolean" &&
    typeof value.isHighlighted === "boolean"
  );
}

/**
 * Runtime type guard validating a `BoardCell` serialized by `src/board_actions.py`.
 */
export function isBoardCell(value: unknown): value is BoardCell {
  if (!isRecord(value)) {
    return false;
  }
  return (
    typeof value.vehicleId === "string" &&
    isFiniteNumber(value.crewSize) &&
    typeof value.isGrounded === "boolean" &&
    Array.isArray(value.seats) &&
    value.seats.every(isBoardSeat)
  );
}

/**
 * Runtime type guard validating a `BoardRow` serialized by `src/board_actions.py`.
 */
export function isBoardRow(value: unknown): value is BoardRow {
  if (!isRecord(value)) {
    return false;
  }
  return (
    isFiniteNumber(value.dayIdx) &&
    isFiniteNumber(value.weekNum) &&
    isFiniteNumber(value.displayWeekNum) &&
    typeof value.dayLabel === "string" &&
    typeof value.isoDate === "string" &&
    isFiniteNumber(value.weekdayIdx) &&
    isOneOf(value.shift, SHIFT_NAMES) &&
    typeof value.isToday === "boolean" &&
    typeof value.isFrozen === "boolean" &&
    Array.isArray(value.cells) &&
    value.cells.every(isBoardCell)
  );
}

/**
 * Runtime type guard validating a `BoardDriver` (both Driver-redacted and Manager shapes).
 */
export function isBoardDriver(value: unknown): value is BoardDriver {
  if (!isRecord(value)) {
    return false;
  }
  if (
    typeof value.name !== "string" ||
    typeof value.shiftType !== "string" ||
    typeof value.isActive !== "boolean" ||
    typeof value.twoPersonQualified !== "boolean" ||
    typeof value.isFillIn !== "boolean"
  ) {
    return false;
  }
  if (value.availableWeekdays !== undefined && !isNumberArray(value.availableWeekdays)) {
    return false;
  }
  if (value.unavailableDays !== undefined && !isNumberArray(value.unavailableDays)) {
    return false;
  }
  if (value.preferredVehicles !== undefined && !isStringArray(value.preferredVehicles)) {
    return false;
  }
  if (value.maxConsecutiveDays !== undefined && !isFiniteNumber(value.maxConsecutiveDays)) {
    return false;
  }
  if (value.target2wk !== undefined && !isFiniteNumber(value.target2wk)) {
    return false;
  }
  if (value.scheduledShifts !== undefined && !isFiniteNumber(value.scheduledShifts)) {
    return false;
  }
  if (value.workedDates !== undefined && !isStringArray(value.workedDates)) {
    return false;
  }
  return true;
}

/**
 * Runtime type guard validating the full `BoardPayload` contract from `build_board_payload`.
 */
export function isBoardPayload(value: unknown): value is BoardPayload {
  if (!isRecord(value)) {
    return false;
  }
  if (
    value.editTarget !== undefined &&
    value.editTarget !== null &&
    !isOneOf(value.editTarget, EDIT_TARGETS)
  ) {
    return false;
  }
  if (
    value.canQuickLogAttendance !== undefined &&
    typeof value.canQuickLogAttendance !== "boolean"
  ) {
    return false;
  }
  return (
    isOneOf(value.boardMode, BOARD_MODES) &&
    typeof value.blockId === "string" &&
    typeof value.blockLabel === "string" &&
    typeof value.isPrimary === "boolean" &&
    isFiniteNumber(value.weekFilter) &&
    isFiniteNumber(value.weekOffset) &&
    typeof value.highlightDriver === "string" &&
    typeof value.todayIso === "string" &&
    isFiniteNumber(value.freezeBeforeDayIdx) &&
    isFiniteNumber(value.maxConsecutiveDaysLimit) &&
    typeof value.dbReadError === "boolean" &&
    isNullableString(value.versionToken) &&
    Array.isArray(value.vehicles) &&
    value.vehicles.every(isBoardVehicle) &&
    Array.isArray(value.rows) &&
    value.rows.every(isBoardRow) &&
    Array.isArray(value.drivers) &&
    value.drivers.every(isBoardDriver)
  );
}
