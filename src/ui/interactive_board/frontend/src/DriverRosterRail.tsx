import { useDraggable } from "@dnd-kit/core";
import { type ReactElement, useMemo, useState } from "react";
import type { DragSource } from "./guardrails";
import type { BoardDriver } from "./types";

export interface DriverRosterRailProps {
  drivers: readonly BoardDriver[];
  shiftCounts: ReadonlyMap<string, number>;
  selectedSource: DragSource | null;
  disabled: boolean;
  onSelectRosterDriver: (driverName: string) => void;
}

type RosterFilter = "ALL" | "Morning" | "Afternoon" | "TWO_CREW";

interface RosterDriverChipProps {
  driver: BoardDriver;
  scheduledCount: number;
  isSelected: boolean;
  disabled: boolean;
  onSelect: (driverName: string) => void;
}

function RosterDriverChip({
  driver,
  scheduledCount,
  isSelected,
  disabled,
  onSelect,
}: RosterDriverChipProps): ReactElement {
  const { attributes, listeners, setNodeRef, isDragging } = useDraggable({
    id: `roster:${driver.name}`,
    data: {
      kind: "roster",
      driver: driver.name,
    } satisfies DragSource,
    disabled,
  });

  const targetLabel =
    driver.target2wk !== undefined ? `${scheduledCount}/${driver.target2wk}` : `${scheduledCount}`;
  const shiftClass = driver.shiftType === "Morning" ? "iboard-tag-am" : "iboard-tag-pm";
  const shiftShort = driver.shiftType === "Morning" ? "AM" : "PM";

  return (
    <button
      ref={setNodeRef}
      type="button"
      className={["iboard-roster-chip", isSelected ? "selected" : "", isDragging ? "dragging" : ""]
        .filter(Boolean)
        .join(" ")}
      disabled={disabled}
      onClick={() => onSelect(driver.name)}
      aria-label={`Assign or drag driver ${driver.name} (${driver.shiftType})`}
      {...attributes}
      {...listeners}
      aria-pressed={isSelected}
    >
      <span>{driver.name}</span>
      <span className={`iboard-tag ${shiftClass}`}>{shiftShort}</span>
      {driver.twoPersonQualified ? <span className="iboard-tag iboard-tag-2p">2P</span> : null}
      {driver.isFillIn ? <span className="iboard-tag">Fill</span> : null}
      <span className="iboard-tag" title="Scheduled shifts / 2-week target">
        {targetLabel}
      </span>
    </button>
  );
}

/**
 * Draggable and tap-selectable active Driver Roster rail for Manager edit mode.
 */
export function DriverRosterRail({
  drivers,
  shiftCounts,
  selectedSource,
  disabled,
  onSelectRosterDriver,
}: DriverRosterRailProps): ReactElement {
  const [filter, setFilter] = useState<RosterFilter>("ALL");

  const activeDrivers = useMemo(() => {
    const filtered = drivers.filter((drv) => {
      if (!drv.isActive) {
        return false;
      }
      if (filter === "Morning") {
        return drv.shiftType === "Morning";
      }
      if (filter === "Afternoon") {
        return drv.shiftType === "Afternoon";
      }
      if (filter === "TWO_CREW") {
        return drv.twoPersonQualified;
      }
      return true;
    });
    return filtered.sort((a, b) => a.name.localeCompare(b.name));
  }, [drivers, filter]);

  const selectedRosterDriver =
    selectedSource?.kind === "roster" ? selectedSource.driver.toLowerCase() : null;

  return (
    <section
      className="iboard-roster-rail"
      aria-label="Active Driver Roster"
      data-testid="driver-roster-rail"
    >
      <div className="iboard-roster-header">
        <span className="iboard-roster-title">
          Driver Roster ({activeDrivers.length} Active — Drag or Tap to Assign)
        </span>
        <fieldset
          className="iboard-roster-filters"
          style={{ border: "none", margin: 0, padding: 0 }}
          aria-label="Filter driver roster"
        >
          {(
            [
              ["ALL", "All"],
              ["Morning", "AM"],
              ["Afternoon", "PM"],
              ["TWO_CREW", "2-Crew Qualified"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              className={`iboard-filter-chip ${filter === key ? "active" : ""}`}
              onClick={() => setFilter(key)}
            >
              {label}
            </button>
          ))}
        </fieldset>
      </div>

      <div className="iboard-roster-list">
        {activeDrivers.length === 0 ? (
          <span style={{ color: "#94a3b8", fontSize: "0.78rem" }}>
            No active drivers match this filter.
          </span>
        ) : (
          activeDrivers.map((drv) => {
            const count = shiftCounts.get(drv.name.trim().toLowerCase()) ?? 0;
            const isSelected = selectedRosterDriver === drv.name.trim().toLowerCase();
            return (
              <RosterDriverChip
                key={drv.name}
                driver={drv}
                scheduledCount={count}
                isSelected={isSelected}
                disabled={disabled}
                onSelect={onSelectRosterDriver}
              />
            );
          })
        )}
      </div>
    </section>
  );
}
