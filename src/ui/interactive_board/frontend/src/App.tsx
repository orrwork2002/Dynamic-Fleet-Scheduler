import {
  DndContext,
  type DragEndEvent,
  type DragOverEvent,
  DragOverlay,
  type DragStartEvent,
  KeyboardSensor,
  PointerSensor,
  TouchSensor,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import { type ReactElement, useEffect, useMemo, useReducer, useState } from "react";
import { type ComponentProps, Streamlit } from "streamlit-component-lib";
import { type AttendanceQuickLogTarget, BoardGrid } from "./BoardGrid";
import { DriverRosterRail } from "./DriverRosterRail";
import {
  applyStagedEditsToRows,
  boardStagingReducer,
  computeRosterShiftCounts,
  type DragSource,
  type DropEvaluation,
  evaluateDropTarget,
  INITIAL_STAGING_STATE,
  slotsEqual,
} from "./guardrails";
import {
  type AttendanceActionMode,
  type BoardComponentEvent,
  type BoardEditActionPayload,
  type BoardPayload,
  type BoardSeat,
  type BoardSlotRefPayload,
  isBoardPayload,
} from "./types";
import "./styles.css";

let monotonicEventCounter = 0;

/**
 * Generates strictly monotonically increasing positive integer event IDs for Streamlit rerun deduplication.
 */
export function nextEventId(): number {
  monotonicEventCounter = Math.max(monotonicEventCounter + 1, Date.now());
  return monotonicEventCounter;
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function extractDragSource(event: DragStartEvent): DragSource | null {
  const raw = event.active.data.current;
  if (!isPlainRecord(raw)) {
    return null;
  }
  if (raw.kind === "roster" && typeof raw.driver === "string") {
    return { kind: "roster", driver: raw.driver };
  }
  if (raw.kind === "seat" && typeof raw.driver === "string" && isPlainRecord(raw.slot)) {
    const slot = raw.slot;
    if (
      typeof slot.day_idx === "number" &&
      typeof slot.vehicle_id === "string" &&
      typeof slot.shift_key === "string"
    ) {
      return {
        kind: "seat",
        driver: raw.driver,
        slot: {
          day_idx: slot.day_idx,
          vehicle_id: slot.vehicle_id,
          shift_key: slot.shift_key,
        },
      };
    }
  }
  return null;
}

function extractTargetSlot(event: DragOverEvent | DragEndEvent): BoardSlotRefPayload | null {
  const raw = event.over?.data.current;
  if (!isPlainRecord(raw) || !isPlainRecord(raw.slot)) {
    return null;
  }
  const slot = raw.slot;
  if (
    typeof slot.day_idx === "number" &&
    typeof slot.vehicle_id === "string" &&
    typeof slot.shift_key === "string"
  ) {
    return {
      day_idx: slot.day_idx,
      vehicle_id: slot.vehicle_id,
      shift_key: slot.shift_key,
    };
  }
  return null;
}

interface StatusNotice {
  tone: "info" | "warning" | "error";
  text: string;
}

export interface InteractiveBoardAppProps {
  args?: ComponentProps["args"];
  disabled?: boolean;
  width?: number;
  payloadOverride?: BoardPayload;
  onEmitEvent?: (event: BoardComponentEvent) => void;
}

function formatEvaluationNotice(evaluation: DropEvaluation): StatusNotice | null {
  if (evaluation.validity === "blocked") {
    return {
      tone: "error",
      text: evaluation.reasons.join(" ") || "Blocked move.",
    };
  }
  if (evaluation.warnings.length > 0) {
    return {
      tone: "warning",
      text: evaluation.warnings.join(" • "),
    };
  }
  return null;
}

function defaultEmitEvent(event: BoardComponentEvent): void {
  Streamlit.setComponentValue(event);
}

/**
 * Root Interactive Schedule Board component coordinating Streamlit communication,
 * role-gated interaction modes, drag-and-drop, touch fallback, and Undo staging.
 */
export function App({
  args,
  disabled = false,
  payloadOverride,
  onEmitEvent = defaultEmitEvent,
}: InteractiveBoardAppProps): ReactElement {
  const rawPayload = payloadOverride ?? (isPlainRecord(args) ? args.payload : undefined);

  const payload = isBoardPayload(rawPayload) ? rawPayload : null;

  const [staging, dispatchStaging] = useReducer(boardStagingReducer, INITIAL_STAGING_STATE);
  const [activeDragSource, setActiveDragSource] = useState<DragSource | null>(null);
  const [selectedSource, setSelectedSource] = useState<DragSource | null>(null);
  const [hoverFeedback, setHoverFeedback] = useState<StatusNotice | null>(null);
  const [actionNotice, setActionNotice] = useState<StatusNotice | null>(null);
  const [tapEditMode, setTapEditMode] = useState<boolean>(() => {
    if (typeof window !== "undefined" && typeof window.innerWidth === "number") {
      return window.innerWidth <= 768;
    }
    return false;
  });

  const payloadResetKey = payload
    ? `${payload.blockId}|${payload.versionToken ?? "none"}|${payload.boardMode}|${payload.editTarget ?? "none"}`
    : "empty";

  useEffect(() => {
    if (!payloadResetKey) {
      return;
    }
    dispatchStaging({ type: "discard" });
    setActiveDragSource(null);
    setSelectedSource(null);
    setHoverFeedback(null);
    setActionNotice(null);
  }, [payloadResetKey]);

  const stagedRows = useMemo(() => {
    if (!payload) {
      return [];
    }
    return applyStagedEditsToRows(payload, staging.edits);
  }, [payload, staging.edits]);

  const shiftCounts = useMemo(() => {
    if (!payload) {
      return new Map<string, number>();
    }
    return computeRosterShiftCounts(payload, stagedRows);
  }, [payload, stagedRows]);

  useEffect(() => {
    if (typeof window !== "undefined") {
      try {
        Streamlit.setFrameHeight();
      } catch {
        // Ignore when rendered outside a Streamlit iframe during unit tests
      }
    }
  });

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 6 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 180, tolerance: 6 } }),
    useSensor(KeyboardSensor),
  );

  if (!payload) {
    return (
      <div className="iboard-root" data-testid="board-invalid-payload">
        <div className="iboard-banner iboard-banner-error">
          Interactive Schedule Board could not load schedule data. Please reload the page.
        </div>
      </div>
    );
  }

  const isManagerEdit = payload.boardMode === "manager_edit" && !payload.dbReadError && !disabled;
  const canQuickLogAttendance =
    payload.canQuickLogAttendance === true &&
    !payload.dbReadError &&
    !disabled &&
    staging.edits.length === 0;
  const activeSource = activeDragSource ?? selectedSource;

  const commitCandidateMove = (source: DragSource, targetSlot: BoardSlotRefPayload): void => {
    const evalResult = evaluateDropTarget(payload, stagedRows, source, targetSlot);
    if (evalResult.validity === "blocked" || evalResult.actionKind === null) {
      setActionNotice({
        tone: "error",
        text: evalResult.reasons.join(" ") || "That move is not allowed.",
      });
      return;
    }

    let edit: BoardEditActionPayload;
    if (source.kind === "roster") {
      edit = {
        kind: "assign",
        target: targetSlot,
        driver: source.driver,
      };
    } else if (evalResult.actionKind === "swap") {
      edit = {
        kind: "swap",
        source: source.slot,
        target: targetSlot,
      };
    } else {
      edit = {
        kind: "move",
        source: source.slot,
        target: targetSlot,
      };
    }

    dispatchStaging({ type: "stage_edit", edit });
    setSelectedSource(null);
    setHoverFeedback(null);
    if (evalResult.warnings.length > 0) {
      setActionNotice({
        tone: "warning",
        text: `Staged with guardrail note: ${evalResult.warnings.join(" • ")}`,
      });
    } else {
      setActionNotice({
        tone: "info",
        text: `Staged ${edit.kind} on Van ${targetSlot.vehicle_id}.`,
      });
    }
  };

  const handleDragStart = (event: DragStartEvent): void => {
    const src = extractDragSource(event);
    setActiveDragSource(src);
    setSelectedSource(null);
    setHoverFeedback(null);
  };

  const handleDragOver = (event: DragOverEvent): void => {
    if (!activeDragSource) {
      return;
    }
    const targetSlot = extractTargetSlot(event);
    if (!targetSlot) {
      setHoverFeedback(null);
      return;
    }
    const evalResult = evaluateDropTarget(payload, stagedRows, activeDragSource, targetSlot);
    setHoverFeedback(formatEvaluationNotice(evalResult));
  };

  const handleDragEnd = (event: DragEndEvent): void => {
    const src = activeDragSource ?? extractDragSource(event);
    setActiveDragSource(null);
    setHoverFeedback(null);
    if (!src) {
      return;
    }
    const targetSlot = extractTargetSlot(event);
    if (!targetSlot) {
      return;
    }
    commitCandidateMove(src, targetSlot);
  };

  const handleDragCancel = (): void => {
    setActiveDragSource(null);
    setHoverFeedback(null);
  };

  const handleTapOpenShift = (slot: BoardSlotRefPayload): void => {
    if (payload.dbReadError || disabled || payload.boardMode !== "driver_pickup") {
      return;
    }
    onEmitEvent({
      event_id: nextEventId(),
      type: "pickup_tap",
      block_id: payload.blockId,
      slot,
    });
  };

  const handleSelectRosterDriver = (driverName: string): void => {
    if (!isManagerEdit) {
      return;
    }
    if (
      selectedSource?.kind === "roster" &&
      selectedSource.driver.toLowerCase() === driverName.toLowerCase()
    ) {
      setSelectedSource(null);
      setActionNotice(null);
      return;
    }
    setSelectedSource({ kind: "roster", driver: driverName });
    setActionNotice({
      tone: "info",
      text: `Selected ${driverName} — tap any green or amber slot to assign.`,
    });
  };

  const handleTapEditSlot = (slot: BoardSlotRefPayload, seat: BoardSeat): void => {
    if (!isManagerEdit) {
      return;
    }
    if (selectedSource) {
      if (selectedSource.kind === "seat" && slotsEqual(selectedSource.slot, slot)) {
        setSelectedSource(null);
        setActionNotice(null);
        return;
      }
      commitCandidateMove(selectedSource, slot);
      return;
    }

    if (seat.status === "called_out") {
      setActionNotice({
        tone: "warning",
        text: "CALLED OUT cells are backfill targets only — select a replacement driver first, then tap here.",
      });
      return;
    }
    if (seat.status === "assigned" && seat.driver) {
      setSelectedSource({ kind: "seat", slot, driver: seat.driver });
      setActionNotice({
        tone: "info",
        text: `Selected ${seat.driver} (Van ${slot.vehicle_id}) — tap a target slot to move or swap.`,
      });
    }
  };

  const handleVacateSlot = (slot: BoardSlotRefPayload): void => {
    if (!isManagerEdit) {
      return;
    }
    dispatchStaging({
      type: "stage_edit",
      edit: { kind: "open", target: slot },
    });
    setSelectedSource(null);
    setActionNotice({
      tone: "info",
      text: `Staged opening Van ${slot.vehicle_id} (${slot.shift_key}).`,
    });
  };

  const handleQuickLogAttendance = (
    target: AttendanceQuickLogTarget,
    action: AttendanceActionMode,
  ): void => {
    if (!canQuickLogAttendance) {
      return;
    }
    onEmitEvent({
      event_id: nextEventId(),
      type: "attendance_action",
      block_id: payload.blockId,
      action,
      slot: target.slot,
      driver_name: target.driverName,
      iso_date: target.isoDate,
      shift: target.shift,
    });
  };

  const handleHoverDropEval = (
    slot: BoardSlotRefPayload | null,
    evaluation: DropEvaluation | null,
  ): void => {
    if (!slot || !evaluation) {
      setHoverFeedback(null);
      return;
    }
    setHoverFeedback(formatEvaluationNotice(evaluation));
  };

  const handleSaveBatch = (): void => {
    if (!isManagerEdit || staging.edits.length === 0) {
      return;
    }
    onEmitEvent({
      event_id: nextEventId(),
      type: "save_edits",
      block_id: payload.blockId,
      version_token: payload.versionToken,
      edits: staging.edits,
    });
  };

  const activeBanner: StatusNotice | null = hoverFeedback ?? actionNotice;
  const saveButtonLabel =
    payload.editTarget === "draft"
      ? `Save Staged Changes (${staging.edits.length})`
      : `Review & Apply Changes (${staging.edits.length})`;

  return (
    <div className="iboard-root" data-testid="interactive-board-app">
      {payload.dbReadError ? (
        <div
          className="iboard-banner iboard-banner-error"
          role="alert"
          data-testid="db-error-banner"
        >
          ⚠️ Database connection is degraded — interactive pickup and edit controls are locked until
          connection recovers.
        </div>
      ) : null}

      {payload.boardMode === "driver_pickup" ? (
        <div className="iboard-toolbar">
          <div className="iboard-toolbar-group">
            <span className="iboard-mode-badge pickup">★ Driver Self-Pickup Mode</span>
            <span style={{ fontSize: "0.78rem", color: "#cbd5e1" }}>
              Tap any green <strong>★ OPEN SHIFT</strong> or <strong>★ OPEN SEAT</strong> to request
              it.
            </span>
          </div>
        </div>
      ) : null}

      {payload.boardMode === "manager_edit" ? (
        <div className="iboard-toolbar" data-testid="manager-edit-toolbar">
          <div className="iboard-toolbar-group">
            <span className="iboard-mode-badge edit">✏️ Manager Edit Mode</span>
            <button
              type="button"
              className={`iboard-btn ${tapEditMode ? "iboard-btn-active" : ""}`}
              aria-pressed={tapEditMode}
              disabled={payload.dbReadError || disabled}
              onClick={() => setTapEditMode((prev) => !prev)}
            >
              {tapEditMode ? "📱 Tap-to-Edit: ON" : "📱 Tap-to-Edit: OFF"}
            </button>
            {selectedSource ? (
              <button
                type="button"
                className="iboard-btn"
                onClick={() => {
                  setSelectedSource(null);
                  setActionNotice(null);
                }}
              >
                Cancel Selection ({selectedSource.driver})
              </button>
            ) : null}
          </div>

          <div className="iboard-toolbar-group">
            <button
              type="button"
              className="iboard-btn"
              disabled={!isManagerEdit || staging.edits.length === 0}
              onClick={() => dispatchStaging({ type: "undo" })}
            >
              ↩ Undo
            </button>
            <button
              type="button"
              className="iboard-btn"
              disabled={!isManagerEdit || staging.redoStack.length === 0}
              onClick={() => dispatchStaging({ type: "redo" })}
            >
              ↪ Redo
            </button>
            <button
              type="button"
              className="iboard-btn"
              disabled={!isManagerEdit || staging.edits.length === 0}
              onClick={() => {
                dispatchStaging({ type: "discard" });
                setSelectedSource(null);
                setActionNotice({ tone: "info", text: "Discarded staged edits." });
              }}
            >
              Discard
            </button>
            <button
              type="button"
              className="iboard-btn iboard-btn-primary"
              disabled={!isManagerEdit || staging.edits.length === 0}
              onClick={handleSaveBatch}
            >
              {saveButtonLabel}
            </button>
          </div>
        </div>
      ) : null}

      {activeBanner ? (
        <div
          className={`iboard-banner iboard-banner-${activeBanner.tone}`}
          role="status"
          data-testid="board-status-banner"
        >
          {activeBanner.text}
        </div>
      ) : null}

      <DndContext
        sensors={sensors}
        onDragStart={handleDragStart}
        onDragOver={handleDragOver}
        onDragEnd={handleDragEnd}
        onDragCancel={handleDragCancel}
      >
        <div className="iboard-layout">
          {payload.boardMode === "manager_edit" ? (
            <DriverRosterRail
              drivers={payload.drivers}
              shiftCounts={shiftCounts}
              selectedSource={selectedSource}
              disabled={!isManagerEdit}
              onSelectRosterDriver={handleSelectRosterDriver}
            />
          ) : null}

          <BoardGrid
            payload={payload}
            rows={stagedRows}
            activeSource={activeSource}
            selectedSource={selectedSource}
            tapEditMode={tapEditMode}
            disabled={disabled}
            canQuickLog={canQuickLogAttendance}
            onTapOpenShift={handleTapOpenShift}
            onTapEditSlot={handleTapEditSlot}
            onVacateSlot={handleVacateSlot}
            onQuickLogAttendance={handleQuickLogAttendance}
            onHoverDropEval={handleHoverDropEval}
          />
        </div>

        <DragOverlay>
          {activeDragSource ? (
            <div className="iboard-drag-overlay">🚐 {activeDragSource.driver}</div>
          ) : null}
        </DragOverlay>
      </DndContext>
    </div>
  );
}
