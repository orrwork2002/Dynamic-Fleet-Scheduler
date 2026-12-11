import { useDraggable, useDroppable } from "@dnd-kit/core";
import type { ReactElement } from "react";
import { type DragSource, type DropEvaluation, evaluateDropTarget, slotsEqual } from "./guardrails";
import type { BoardCell, BoardPayload, BoardRow, BoardSeat, BoardSlotRefPayload } from "./types";

export interface BoardGridProps {
  payload: BoardPayload;
  rows: readonly BoardRow[];
  activeSource: DragSource | null;
  selectedSource: DragSource | null;
  tapEditMode: boolean;
  disabled: boolean;
  onTapOpenShift: (slot: BoardSlotRefPayload) => void;
  onTapEditSlot: (slot: BoardSlotRefPayload, seat: BoardSeat) => void;
  onVacateSlot: (slot: BoardSlotRefPayload) => void;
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
  onTapOpenShift: (slot: BoardSlotRefPayload) => void;
  onTapEditSlot: (slot: BoardSlotRefPayload, seat: BoardSeat) => void;
  onVacateSlot: (slot: BoardSlotRefPayload) => void;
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
  onTapOpenShift,
  onTapEditSlot,
  onVacateSlot,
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

  if (!isInteractiveManagerSlot) {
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
    <div ref={setDropRef} className="iboard-seat-wrapper">
      <button
        ref={setDragRef}
        type="button"
        data-testid={`seat-${row.dayIdx}-${cell.vehicleId}-${seat.seatIdx}`}
        className={sharedClassName}
        style={isDragging ? { opacity: 0.45 } : undefined}
        title={tooltipText}
        onClick={handleManagerClick}
        onMouseEnter={handleMouseEnter}
        onMouseLeave={handleMouseLeave}
        {...(canDragSeat ? attributes : {})}
        {...(canDragSeat ? listeners : {})}
        aria-label={`Van ${cell.vehicleId} ${row.dayLabel} ${row.shift} Seat ${seat.seatIdx}: ${seat.displayLabel}`}
      >
        {seatInnerLabel}
      </button>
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
 * and Manager drag-and-drop / tap-to-edit modes.
 */
export function BoardGrid({
  payload,
  rows,
  activeSource,
  selectedSource,
  tapEditMode,
  disabled,
  onTapOpenShift,
  onTapEditSlot,
  onVacateSlot,
  onHoverDropEval,
}: BoardGridProps): ReactElement {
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
                              onTapOpenShift={onTapOpenShift}
                              onTapEditSlot={onTapEditSlot}
                              onVacateSlot={onVacateSlot}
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
                            onTapOpenShift={onTapOpenShift}
                            onTapEditSlot={onTapEditSlot}
                            onVacateSlot={onVacateSlot}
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
    </div>
  );
}
