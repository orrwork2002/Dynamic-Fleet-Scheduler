import { useDraggable, useDroppable } from "@dnd-kit/core";
import {
  type ReactElement,
  type MouseEvent as ReactMouseEvent,
  useEffect,
  useRef,
  useState,
} from "react";
import { type DragSource, type DropEvaluation, evaluateDropTarget, slotsEqual } from "./guardrails";
import type {
  AttendanceActionMode,
  BoardCell,
  BoardPayload,
  BoardRow,
  BoardSeat,
  BoardSlotRefPayload,
  ShiftName,
} from "./types";

export interface AttendanceQuickLogTarget {
  slot: BoardSlotRefPayload;
  driverName: string;
  isoDate: string;
  dayLabel: string;
  shift: ShiftName;
}

interface QuickLogMenuState {
  target: AttendanceQuickLogTarget;
  x: number;
  y: number;
}

const MENU_ESTIMATED_WIDTH = 228;
const MENU_ESTIMATED_HEIGHT = 132;
const MENU_VIEWPORT_PADDING = 8;

function clampMenuPosition(clientX: number, clientY: number): { x: number; y: number } {
  if (typeof window === "undefined") {
    return {
      x: Math.max(MENU_VIEWPORT_PADDING, clientX),
      y: Math.max(MENU_VIEWPORT_PADDING, clientY),
    };
  }
  const maxX = Math.max(
    MENU_VIEWPORT_PADDING,
    window.innerWidth - MENU_ESTIMATED_WIDTH - MENU_VIEWPORT_PADDING,
  );
  const maxY = Math.max(
    MENU_VIEWPORT_PADDING,
    window.innerHeight - MENU_ESTIMATED_HEIGHT - MENU_VIEWPORT_PADDING,
  );
  return {
    x: Math.min(Math.max(MENU_VIEWPORT_PADDING, clientX), maxX),
    y: Math.min(Math.max(MENU_VIEWPORT_PADDING, clientY), maxY),
  };
}

export interface BoardGridProps {
  payload: BoardPayload;
  rows: readonly BoardRow[];
  activeSource: DragSource | null;
  selectedSource: DragSource | null;
  tapEditMode: boolean;
  disabled: boolean;
  canQuickLog?: boolean | undefined;
  onTapOpenShift: (slot: BoardSlotRefPayload) => void;
  onTapEditSlot: (slot: BoardSlotRefPayload, seat: BoardSeat) => void;
  onVacateSlot: (slot: BoardSlotRefPayload) => void;
  onQuickLogAttendance?:
    | ((target: AttendanceQuickLogTarget, action: AttendanceActionMode) => void)
    | undefined;
  onHoverDropEval?: (slot: BoardSlotRefPayload | null, evaluation: DropEvaluation | null) => void;
}

function makeSeatDomId(slot: BoardSlotRefPayload): string {
  return `seat:${slot.day_idx}:${slot.vehicle_id}:${slot.shift_key}`;
}

interface SeatTileProps {
  payload: BoardPayload;
  rows: readonly BoardRow[];
  row: BoardRow;
  cell: BoardCell;
  seat: BoardSeat;
  activeSource: DragSource | null;
  selectedSource: DragSource | null;
  tapEditMode: boolean;
  disabled: boolean;
  canQuickLog: boolean;
  onTapOpenShift: (slot: BoardSlotRefPayload) => void;
  onTapEditSlot: (slot: BoardSlotRefPayload, seat: BoardSeat) => void;
  onVacateSlot: (slot: BoardSlotRefPayload) => void;
  onOpenQuickLogMenu: (target: AttendanceQuickLogTarget, clientX: number, clientY: number) => void;
  onHoverDropEval?: (slot: BoardSlotRefPayload | null, evaluation: DropEvaluation | null) => void;
}

function SeatTile({
  payload,
  rows,
  row,
  cell,
  seat,
  activeSource,
  selectedSource,
  tapEditMode,
  disabled,
  canQuickLog,
  onTapOpenShift,
  onTapEditSlot,
  onVacateSlot,
  onOpenQuickLogMenu,
  onHoverDropEval,
}: SeatTileProps): ReactElement {
  const slot: BoardSlotRefPayload = {
    day_idx: row.dayIdx,
    vehicle_id: cell.vehicleId,
    shift_key: seat.shiftKey,
  };
  const slotDomId = makeSeatDomId(slot);
  const isManagerEdit = payload.boardMode === "manager_edit" && !payload.dbReadError && !disabled;
  const isLocked = row.isFrozen || cell.isGrounded || seat.status === "grounded";

  // D-010: CALLED OUT seats are drop-targets only (never draggable sources).
  const canDragSeat =
    isManagerEdit &&
    !tapEditMode &&
    !isLocked &&
    seat.status === "assigned" &&
    Boolean(seat.driver) &&
    seat.isDraggable;

  const canDropHere = isManagerEdit && !isLocked && seat.isDropTarget;

  const dragData: DragSource | undefined =
    seat.status === "assigned" && seat.driver
      ? { kind: "seat", slot, driver: seat.driver }
      : undefined;

  const {
    attributes,
    listeners,
    setNodeRef: setDragRef,
    isDragging,
  } = useDraggable({
    id: slotDomId,
    disabled: !canDragSeat,
    ...(dragData ? { data: dragData } : {}),
  });

  const { setNodeRef: setDropRef, isOver } = useDroppable({
    id: slotDomId,
    data: { slot },
    disabled: !canDropHere,
  });

  const setCombinedRef = (node: HTMLElement | null): void => {
    setDragRef(node);
    setDropRef(node);
  };

  const isSelectedSource = selectedSource?.kind === "seat" && slotsEqual(selectedSource.slot, slot);

  let dropEval: DropEvaluation | null = null;
  if (isManagerEdit && activeSource && !isSelectedSource) {
    dropEval = evaluateDropTarget(payload, rows, activeSource, slot);
  }

  const hasHighlightFilter =
    payload.highlightDriver.trim() !== "" && payload.highlightDriver.trim().toUpperCase() !== "ALL";

  const statusClass =
    seat.status === "grounded"
      ? "iboard-seat-grounded"
      : seat.status === "called_out"
        ? "iboard-seat-called-out"
        : seat.status === "open"
          ? "iboard-seat-open"
          : row.shift === "Morning"
            ? "iboard-seat-am"
            : "iboard-seat-pm";

  const dropClass =
    dropEval?.validity === "valid"
      ? "iboard-seat-drop-valid"
      : dropEval?.validity === "warning"
        ? "iboard-seat-drop-warning"
        : dropEval?.validity === "blocked"
          ? "iboard-seat-drop-blocked"
          : "";

  const hlClass = seat.isHighlighted
    ? "iboard-seat-highlighted"
    : hasHighlightFilter && seat.status === "assigned"
      ? "iboard-seat-dim"
      : "";

  const seatPrefix =
    cell.crewSize === 2 && seat.status !== "grounded" ? (
      <span className="iboard-seat-num">S{seat.seatIdx}</span>
    ) : null;

  // Driver tap-to-pick-up strictly on unfrozen OPEN cells (D-009: never on CALLED OUT cells).
  if (
    payload.boardMode === "driver_pickup" &&
    seat.status === "open" &&
    seat.isTappable &&
    !payload.dbReadError &&
    !disabled &&
    !isLocked
  ) {
    return (
      <button
        type="button"
        className={`iboard-seat-slot iboard-seat-open iboard-seat-tappable`}
        data-testid={`open-seat-${row.dayIdx}-${cell.vehicleId}-${seat.seatIdx}`}
        aria-label={`Pick up ${seat.displayLabel} on Van ${cell.vehicleId} ${row.dayLabel} ${row.shift}`}
        onClick={() => onTapOpenShift(slot)}
      >
        <span>
          {seatPrefix}
          {seat.displayLabel}
        </span>
      </button>
    );
  }

  const tooltipText = dropEval
    ? [...dropEval.reasons, ...dropEval.warnings].join(" • ") || undefined
    : undefined;

  const isInteractiveManagerSlot = isManagerEdit && !isLocked;

  const canQuickLogSeat =
    canQuickLog && !cell.isGrounded && seat.status === "assigned" && Boolean(seat.driver);

  const quickLogTarget: AttendanceQuickLogTarget | null =
    canQuickLogSeat && seat.driver
      ? {
          slot,
          driverName: seat.driver,
          isoDate: row.isoDate,
          dayLabel: row.dayLabel,
          shift: row.shift,
        }
      : null;

  const handleContextMenu = (event: ReactMouseEvent<HTMLElement>): void => {
    if (!quickLogTarget) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    onOpenQuickLogMenu(quickLogTarget, event.clientX, event.clientY);
  };

  const handleQuickLogTriggerClick = (event: ReactMouseEvent<HTMLButtonElement>): void => {
    event.preventDefault();
    event.stopPropagation();
    if (!quickLogTarget) {
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    onOpenQuickLogMenu(quickLogTarget, rect.right, rect.bottom + 4);
  };

  const handleManagerClick = (): void => {
    if (!isInteractiveManagerSlot) {
      return;
    }
    onTapEditSlot(slot, seat);
  };

  const handleMouseEnter = (): void => {
    if (onHoverDropEval && dropEval) {
      onHoverDropEval(slot, dropEval);
    }
  };

  const handleMouseLeave = (): void => {
    if (onHoverDropEval && dropEval) {
      onHoverDropEval(null, null);
    }
  };

  const sharedClassName = [
    "iboard-seat-slot",
    statusClass,
    hlClass,
    canDragSeat ? "iboard-seat-draggable" : "",
    isSelectedSource ? "iboard-seat-selected-source" : "",
    dropClass,
    isOver && canDropHere ? "iboard-seat-drop-over" : "",
  ]
    .filter(Boolean)
    .join(" ");

  const seatInnerLabel = (
    <span>
      {seatPrefix}
      {seat.status === "assigned" ? `👤 ${seat.displayLabel}` : seat.displayLabel}
    </span>
  );

  const quickLogTriggerButton =
    quickLogTarget !== null ? (
      <button
        type="button"
        className="iboard-quick-log-btn"
        data-testid={`quick-log-btn-${row.dayIdx}-${cell.vehicleId}-${seat.seatIdx}`}
        aria-label={`Attendance actions for ${quickLogTarget.driverName} on Van ${cell.vehicleId} ${row.dayLabel} ${row.shift}`}
        title="Log absence / call-out or tardy"
        onPointerDown={(event) => event.stopPropagation()}
        onMouseDown={(event) => event.stopPropagation()}
        onClick={handleQuickLogTriggerClick}
      >
        ⋮
      </button>
    ) : null;

  if (!isInteractiveManagerSlot) {
    if (!quickLogTarget) {
      return (
        <div
          ref={setCombinedRef}
          data-testid={`seat-${row.dayIdx}-${cell.vehicleId}-${seat.seatIdx}`}
          className={sharedClassName}
        >
          {seatInnerLabel}
        </div>
      );
    }
    return (
      <div className="iboard-seat-wrapper">
        {/* biome-ignore lint/a11y/noStaticElementInteractions: right-click context menu shortcut; keyboard & touch users use the adjacent ⋮ button */}
        <div
          ref={setCombinedRef}
          data-testid={`seat-${row.dayIdx}-${cell.vehicleId}-${seat.seatIdx}`}
          className={sharedClassName}
          onContextMenu={handleContextMenu}
        >
          {seatInnerLabel}
        </div>
        {quickLogTriggerButton}
      </div>
    );
  }

  return (
    <div ref={setDropRef} className="iboard-seat-wrapper">
      <button
        ref={setDragRef}
        type="button"
        data-testid={`seat-${row.dayIdx}-${cell.vehicleId}-${seat.seatIdx}`}
        className={sharedClassName}
        style={isDragging ? { opacity: 0.45 } : undefined}
        title={tooltipText}
        onClick={handleManagerClick}
        onContextMenu={quickLogTarget ? handleContextMenu : undefined}
        onMouseEnter={handleMouseEnter}
        onMouseLeave={handleMouseLeave}
        {...(canDragSeat ? attributes : {})}
        {...(canDragSeat ? listeners : {})}
        aria-label={`Van ${cell.vehicleId} ${row.dayLabel} ${row.shift} Seat ${seat.seatIdx}: ${seat.displayLabel}`}
      >
        {seatInnerLabel}
      </button>
      {quickLogTriggerButton}
      {seat.status === "assigned" ? (
        <button
          type="button"
          className="iboard-vacate-btn"
          aria-label={`Open slot for ${seat.driver ?? "driver"} on Van ${cell.vehicleId} ${row.dayLabel}`}
          title="Mark slot as OPEN"
          onClick={() => onVacateSlot(slot)}
        >
          ×
        </button>
      ) : null}
    </div>
  );
}

/**
 * Responsive 7-vehicle schedule matrix supporting read-only, Driver tap-to-pickup,
 * Manager drag-and-drop / tap-to-edit, and Live Manager attendance quick-log menus.
 */
export function BoardGrid({
  payload,
  rows,
  activeSource,
  selectedSource,
  tapEditMode,
  disabled,
  canQuickLog,
  onTapOpenShift,
  onTapEditSlot,
  onVacateSlot,
  onQuickLogAttendance,
  onHoverDropEval,
}: BoardGridProps): ReactElement {
  const effectiveCanQuickLog =
    (canQuickLog ?? payload.canQuickLogAttendance === true) &&
    payload.canQuickLogAttendance === true &&
    !payload.dbReadError &&
    !disabled &&
    Boolean(onQuickLogAttendance);

  const [quickLogMenu, setQuickLogMenu] = useState<QuickLogMenuState | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);

  const menuResetKey = `${payload.blockId}|${payload.versionToken ?? "none"}|${payload.boardMode}|${effectiveCanQuickLog ? "1" : "0"}|${rows.length}`;

  useEffect(() => {
    if (!menuResetKey) {
      return;
    }
    setQuickLogMenu(null);
  }, [menuResetKey]);

  useEffect(() => {
    if (!quickLogMenu) {
      return;
    }

    const handleKeyDown = (event: KeyboardEvent): void => {
      if (event.key === "Escape") {
        setQuickLogMenu(null);
      }
    };

    const handleOutsidePointer = (event: Event): void => {
      const targetNode = event.target;
      if (menuRef.current && targetNode instanceof Node && menuRef.current.contains(targetNode)) {
        return;
      }
      setQuickLogMenu(null);
    };

    const handleScroll = (): void => {
      setQuickLogMenu(null);
    };

    document.addEventListener("keydown", handleKeyDown);
    document.addEventListener("pointerdown", handleOutsidePointer, true);
    document.addEventListener("mousedown", handleOutsidePointer, true);
    window.addEventListener("scroll", handleScroll, true);

    return () => {
      document.removeEventListener("keydown", handleKeyDown);
      document.removeEventListener("pointerdown", handleOutsidePointer, true);
      document.removeEventListener("mousedown", handleOutsidePointer, true);
      window.removeEventListener("scroll", handleScroll, true);
    };
  }, [quickLogMenu]);

  const handleOpenQuickLogMenu = (
    target: AttendanceQuickLogTarget,
    clientX: number,
    clientY: number,
  ): void => {
    if (!effectiveCanQuickLog) {
      return;
    }
    const { x, y } = clampMenuPosition(clientX, clientY);
    setQuickLogMenu({ target, x, y });
  };

  const handleSelectQuickLogAction = (action: AttendanceActionMode): void => {
    const activeMenu = quickLogMenu;
    setQuickLogMenu(null);
    if (!activeMenu || !effectiveCanQuickLog || !onQuickLogAttendance) {
      return;
    }
    onQuickLogAttendance(activeMenu.target, action);
  };
  return (
    <div className="iboard-wrap" data-testid="board-grid-wrap">
      <table className="iboard-table">
        <thead>
          <tr>
            <th>Week</th>
            <th>Day / Date</th>
            <th>Shift</th>
            {payload.vehicles.map((veh) => (
              <th key={veh.vehicleId}>
                {veh.isActive ? "🟢" : "🔴"} {veh.crewSize === 2 ? "👥 " : ""}Van {veh.vehicleId}
                {veh.crewSize === 2 ? " (2-Crew)" : ""}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const isPm = row.shift === "Afternoon";
            const rowClasses = [
              isPm ? "day-separator" : "",
              row.isFrozen ? "row-frozen" : "",
              row.isToday ? "today-row" : "",
              row.isToday ? (isPm ? "today-row-pm" : "today-row-am") : "",
            ]
              .filter(Boolean)
              .join(" ");

            return (
              <tr key={`${row.dayIdx}-${row.shift}`} className={rowClasses}>
                <td style={{ color: "#94a3b8", fontWeight: 700 }}>W{row.displayWeekNum}</td>
                <td>
                  <strong style={{ color: row.isToday ? "#dcfce7" : "#f8fafc" }}>
                    {row.isFrozen ? "🔒 " : ""}
                    {row.dayLabel}
                  </strong>{" "}
                  <span style={{ color: row.isToday ? "#86efac" : "#64748b", fontSize: "0.74rem" }}>
                    ({row.isoDate.slice(5)})
                  </span>
                  {row.isToday && !isPm ? <span className="iboard-today-pill">TODAY</span> : null}
                </td>
                <td>
                  <span className={`iboard-shift-pill ${isPm ? "pm" : "am"}`}>
                    {isPm ? "🌇 PM" : "☀️ AM"}
                  </span>
                </td>
                {row.cells.map((cell) => {
                  if (cell.isGrounded && cell.seats.length > 0) {
                    const firstSeat = cell.seats[0];
                    if (firstSeat) {
                      return (
                        <td key={cell.vehicleId}>
                          <div className="iboard-seats-stack">
                            <SeatTile
                              payload={payload}
                              rows={rows}
                              row={row}
                              cell={cell}
                              seat={firstSeat}
                              activeSource={activeSource}
                              selectedSource={selectedSource}
                              tapEditMode={tapEditMode}
                              disabled={disabled}
                              canQuickLog={effectiveCanQuickLog}
                              onTapOpenShift={onTapOpenShift}
                              onTapEditSlot={onTapEditSlot}
                              onVacateSlot={onVacateSlot}
                              onOpenQuickLogMenu={handleOpenQuickLogMenu}
                              {...(onHoverDropEval ? { onHoverDropEval } : {})}
                            />
                          </div>
                        </td>
                      );
                    }
                  }
                  return (
                    <td key={cell.vehicleId}>
                      <div className="iboard-seats-stack">
                        {cell.seats.map((seat) => (
                          <SeatTile
                            key={seat.shiftKey}
                            payload={payload}
                            rows={rows}
                            row={row}
                            cell={cell}
                            seat={seat}
                            activeSource={activeSource}
                            selectedSource={selectedSource}
                            tapEditMode={tapEditMode}
                            disabled={disabled}
                            canQuickLog={effectiveCanQuickLog}
                            onTapOpenShift={onTapOpenShift}
                            onTapEditSlot={onTapEditSlot}
                            onVacateSlot={onVacateSlot}
                            onOpenQuickLogMenu={handleOpenQuickLogMenu}
                            {...(onHoverDropEval ? { onHoverDropEval } : {})}
                          />
                        ))}
                      </div>
                    </td>
                  );
                })}
              </tr>
            );
          })}
        </tbody>
      </table>
      {quickLogMenu && effectiveCanQuickLog ? (
        <div
          ref={menuRef}
          className="iboard-context-menu"
          role="menu"
          aria-label={`Attendance quick-log actions for ${quickLogMenu.target.driverName}`}
          data-testid="attendance-quick-log-menu"
          style={{ left: `${quickLogMenu.x}px`, top: `${quickLogMenu.y}px` }}
        >
          <div className="iboard-context-menu-header">
            {quickLogMenu.target.driverName} · Van {quickLogMenu.target.slot.vehicle_id} ·{" "}
            {quickLogMenu.target.dayLabel} ({quickLogMenu.target.shift === "Morning" ? "AM" : "PM"})
          </div>
          <button
            type="button"
            role="menuitem"
            className="iboard-context-menu-item iboard-context-menu-item-callout"
            data-testid="quick-log-action-callout"
            onClick={() => handleSelectQuickLogAction("callout")}
          >
            🚨 Log Absence / Call-Out
          </button>
          <button
            type="button"
            role="menuitem"
            className="iboard-context-menu-item iboard-context-menu-item-tardy"
            data-testid="quick-log-action-tardy"
            onClick={() => handleSelectQuickLogAction("tardy")}
          >
            ⏰ Log Tardy
          </button>
        </div>
      ) : null}
    </div>
  );
}
