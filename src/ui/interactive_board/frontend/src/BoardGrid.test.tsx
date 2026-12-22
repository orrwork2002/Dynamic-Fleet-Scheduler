import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { BoardGrid } from "./BoardGrid";
import { DriverRosterRail } from "./DriverRosterRail";
import { type BoardComponentEvent, type BoardPayload, isBoardPayload } from "./types";

afterEach(() => {
  cleanup();
});

function makeUiPayload(overrides?: Partial<BoardPayload>): BoardPayload {
  return {
    boardMode: "driver_pickup",
    blockId: "2026-10-25",
    blockLabel: "Cycle: Oct 25 – Nov 07",
    isPrimary: true,
    weekFilter: 0,
    weekOffset: 0,
    highlightDriver: "ALL",
    todayIso: "2026-10-26",
    freezeBeforeDayIdx: 1,
    maxConsecutiveDaysLimit: 6,
    dbReadError: false,
    versionToken: "v-token-1",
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
        vehicleId: "104",
        status: "Active",
        isActive: true,
        crewSize: 1,
        groundedFromDayIdx: null,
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
          {
            vehicleId: "102",
            crewSize: 2,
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
            vehicleId: "104",
            crewSize: 1,
            isGrounded: true,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Morning",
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
      {
        dayIdx: 1,
        weekNum: 1,
        displayWeekNum: 1,
        dayLabel: "Mon Oct 26",
        isoDate: "2026-10-26",
        weekdayIdx: 0,
        shift: "Morning",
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
                shiftKey: "Morning",
                status: "open",
                driver: null,
                calledOutDriver: null,
                displayLabel: "★ OPEN SHIFT",
                isTappable: true,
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
                status: "assigned",
                driver: "Taylor",
                calledOutDriver: null,
                displayLabel: "Taylor",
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
                isTappable: true,
                isDraggable: false,
                isDropTarget: false,
                isHighlighted: false,
              },
            ],
          },
          {
            vehicleId: "104",
            crewSize: 1,
            isGrounded: false,
            seats: [
              {
                seatIdx: 1,
                shiftKey: "Morning",
                status: "called_out",
                driver: null,
                calledOutDriver: null,
                displayLabel: "🚨 CALLED OUT",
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
        workedDates: ["2026-10-25"],
        target2wk: 8,
      },
      {
        name: "Taylor",
        shiftType: "Morning",
        isActive: true,
        twoPersonQualified: true,
        isFillIn: false,
        availableWeekdays: [0, 1, 2, 3, 4],
        unavailableDays: [],
        workedDates: ["2026-10-26"],
        target2wk: 8,
      },
      {
        name: "Morgan",
        shiftType: "Afternoon",
        isActive: true,
        twoPersonQualified: false,
        isFillIn: true,
        availableWeekdays: [0, 1, 2, 3, 4],
        unavailableDays: [],
        workedDates: [],
        target2wk: 6,
      },
      {
        name: "FormerPat",
        shiftType: "Morning",
        isActive: false,
        twoPersonQualified: false,
        isFillIn: false,
      },
    ],
    ...overrides,
  };
}

function makeManagerPayload(overrides?: Partial<BoardPayload>): BoardPayload {
  const base = makeUiPayload({ boardMode: "manager_edit", ...overrides });
  for (const row of base.rows) {
    if (row.isFrozen) {
      continue;
    }
    for (const cell of row.cells) {
      if (cell.isGrounded) {
        continue;
      }
      for (const seat of cell.seats) {
        seat.isTappable = false;
        seat.isDropTarget = true;
        seat.isDraggable = seat.status === "assigned";
      }
    }
  }
  return base;
}

describe("Interactive Board UI components", () => {
  it("renders read_only mode without pickup buttons or manager edit controls", () => {
    const payload = makeUiPayload({ boardMode: "read_only" });
    for (const row of payload.rows) {
      for (const cell of row.cells) {
        for (const seat of cell.seats) {
          seat.isTappable = false;
        }
      }
    }

    render(<App payloadOverride={payload} />);
    expect(screen.queryByTestId("manager-edit-toolbar")).toBeNull();
    expect(screen.queryByTestId("driver-roster-rail")).toBeNull();
    expect(screen.queryByTestId("open-seat-1-101-1")).toBeNull();
    expect(screen.getByText("🚨 CALLED OUT")).toBeTruthy();
  });

  it("allows Driver tap-to-pickup on OPEN cells and never on masked CALLED OUT cells (D-009)", () => {
    const emitted: BoardComponentEvent[] = [];
    const payload = makeUiPayload({ boardMode: "driver_pickup" });

    render(<App payloadOverride={payload} onEmitEvent={(evt) => emitted.push(evt)} />);

    // Open solo shift & 2-crew Seat 2 are tappable buttons
    const openSoloBtn = screen.getByTestId("open-seat-1-101-1");
    const openSeat2Btn = screen.getByTestId("open-seat-1-102-2");
    fireEvent.click(openSoloBtn);
    fireEvent.click(openSeat2Btn);

    expect(emitted).toHaveLength(2);
    expect(emitted[0]?.type).toBe("pickup_tap");
    expect(emitted[0]).toMatchObject({
      type: "pickup_tap",
      block_id: "2026-10-25",
      slot: { day_idx: 1, vehicle_id: "101", shift_key: "Morning" },
    });
    expect(emitted[1]).toMatchObject({
      type: "pickup_tap",
      slot: { day_idx: 1, vehicle_id: "102", shift_key: "Morning__S2" },
    });
    expect((emitted[1]?.event_id ?? 0) > (emitted[0]?.event_id ?? 0)).toBe(true);

    // Frozen open shift (day 0) and CALLED OUT cell (day 1, van 104) are NOT tappable pickup buttons
    expect(screen.queryByTestId("open-seat-0-101-1")).toBeNull();
    const calledOutTile = screen.getByTestId("seat-1-104-1");
    expect(calledOutTile.tagName).not.toBe("BUTTON");
    fireEvent.click(calledOutTile);
    expect(emitted).toHaveLength(2);
  });

  it("supports Manager tap-source to tap-target moves, CALLED OUT backfill, Undo, and Save (D-010, D-012)", () => {
    const emitted: BoardComponentEvent[] = [];
    const payload = makeManagerPayload();

    render(<App payloadOverride={payload} onEmitEvent={(evt) => emitted.push(evt)} />);

    // Roster rail renders active drivers only (never FormerPat) and filters AM/PM/2-Crew
    const rail = screen.getByTestId("driver-roster-rail");
    expect(rail.textContent).toContain("Alex");
    expect(rail.textContent).toContain("Morgan");
    expect(rail.textContent).not.toContain("FormerPat");

    fireEvent.click(screen.getByRole("button", { name: "PM" }));
    expect(rail.textContent).toContain("Morgan");
    expect(rail.textContent).not.toContain("Alex");
    fireEvent.click(screen.getByRole("button", { name: "All" }));

    // Ensure CALLED OUT cell cannot be selected as a tap source
    const calledOutTile = screen.getByTestId("seat-1-104-1");
    fireEvent.click(calledOutTile);
    expect(screen.getByTestId("board-status-banner").textContent).toContain(
      "backfill targets only",
    );

    // Tap Taylor (Day 1 Van 102 Seat 1) -> tap CALLED OUT cell (Day 1 Van 104) to backfill!
    const taylorTile = screen.getByTestId("seat-1-102-1");
    fireEvent.click(taylorTile);
    expect(taylorTile.className).toContain("iboard-seat-selected-source");
    // Open Seat 2 on Van 102 shows green drop-valid class while Taylor is selected
    expect(screen.getByTestId("seat-1-102-2").className).toContain("iboard-seat-drop-valid");

    fireEvent.click(calledOutTile);
    expect(calledOutTile.textContent).toContain("Taylor");
    expect(screen.getByTestId("seat-1-102-1").textContent).toContain("OPEN SEAT");

    // Tap Alex from RosterRail -> assign to Day 1 Van 102 Seat 2 (2-crew)
    const alexChip = screen.getByRole("button", {
      name: /Assign or drag driver Alex/i,
    });
    fireEvent.click(alexChip);
    fireEvent.click(screen.getByTestId("seat-1-102-2"));
    expect(screen.getByTestId("seat-1-102-2").textContent).toContain("Alex");

    // Undo Alex assignment, then Redo it
    fireEvent.click(screen.getByRole("button", { name: /Undo/i }));
    expect(screen.getByTestId("seat-1-102-2").textContent).toContain("OPEN SEAT");
    fireEvent.click(screen.getByRole("button", { name: /Redo/i }));
    expect(screen.getByTestId("seat-1-102-2").textContent).toContain("Alex");

    // Vacate Alex via the quick open button, then Undo so 2 edits remain
    const vacateBtn = screen.getByRole("button", {
      name: /Open slot for Alex on Van 102/i,
    });
    fireEvent.click(vacateBtn);
    expect(screen.getByTestId("seat-1-102-2").textContent).toContain("OPEN SEAT");
    fireEvent.click(screen.getByRole("button", { name: /Undo/i }));

    // Save emits save_edits event with both staged edits
    const saveBtn = screen.getByRole("button", { name: /Review & Apply Changes \(2\)/i });
    fireEvent.click(saveBtn);

    expect(emitted).toHaveLength(1);
    expect(emitted[0]).toMatchObject({
      type: "save_edits",
      block_id: "2026-10-25",
      version_token: "v-token-1",
      edits: [
        {
          kind: "move",
          source: { day_idx: 1, vehicle_id: "102", shift_key: "Morning" },
          target: { day_idx: 1, vehicle_id: "104", shift_key: "Morning" },
        },
        {
          kind: "assign",
          target: { day_idx: 1, vehicle_id: "102", shift_key: "Morning__S2" },
          driver: "Alex",
        },
      ],
    });
  });

  it("locks out pickup and edit actions when dbReadError is true (A5)", () => {
    const emitted: BoardComponentEvent[] = [];
    const driverErrPayload = makeUiPayload({ boardMode: "driver_pickup", dbReadError: true });
    for (const row of driverErrPayload.rows) {
      for (const cell of row.cells) {
        for (const seat of cell.seats) {
          seat.isTappable = false;
        }
      }
    }

    render(<App payloadOverride={driverErrPayload} onEmitEvent={(evt) => emitted.push(evt)} />);
    expect(screen.getByTestId("db-error-banner")).toBeTruthy();
    expect(screen.queryByTestId("open-seat-1-101-1")).toBeNull();

    cleanup();
    const mgrErrPayload = makeManagerPayload({ dbReadError: true });
    render(<App payloadOverride={mgrErrPayload} onEmitEvent={(evt) => emitted.push(evt)} />);
    const tapToggle = screen.getByRole("button", { name: /Tap-to-Edit/i }) as HTMLButtonElement;
    expect(tapToggle.disabled).toBe(true);
    expect(emitted).toHaveLength(0);
  });

  it("renders DriverRosterRail and BoardGrid directly when composed", () => {
    const payload = makeManagerPayload();
    const onTapOpen = vi.fn();
    const onTapEdit = vi.fn();
    const onVacate = vi.fn();
    const onSelectRoster = vi.fn();

    render(
      <>
        <DriverRosterRail
          drivers={payload.drivers}
          shiftCounts={new Map([["taylor", 1]])}
          selectedSource={null}
          disabled={false}
          onSelectRosterDriver={onSelectRoster}
        />
        <BoardGrid
          payload={payload}
          rows={payload.rows}
          activeSource={null}
          selectedSource={null}
          tapEditMode={true}
          disabled={false}
          onTapOpenShift={onTapOpen}
          onTapEditSlot={onTapEdit}
          onVacateSlot={onVacate}
        />
      </>,
    );

    expect(screen.getByTestId("board-grid-wrap")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Assign or drag driver Taylor/i }));
    expect(onSelectRoster).toHaveBeenCalledWith("Taylor");
  });

  it("displays full 14-day roster shift ratio under Week 1 filter and updates by staged delta", () => {
    const payload = makeManagerPayload({
      weekFilter: 1,
      drivers: [
        {
          name: "Alex",
          shiftType: "Morning",
          isActive: true,
          twoPersonQualified: true,
          isFillIn: false,
          availableWeekdays: [0, 1, 2, 3, 4, 6],
          unavailableDays: [],
          workedDates: ["2026-10-25"],
          scheduledShifts: 5, // 1 visible in fixture + 4 in Week 2
          target2wk: 8,
        },
        {
          name: "Taylor",
          shiftType: "Morning",
          isActive: true,
          twoPersonQualified: true,
          isFillIn: false,
          availableWeekdays: [0, 1, 2, 3, 4],
          unavailableDays: [],
          workedDates: ["2026-10-26"],
          scheduledShifts: 4, // 1 visible in fixture + 3 in Week 2
          target2wk: 8,
        },
        {
          name: "Morgan",
          shiftType: "Afternoon",
          isActive: true,
          twoPersonQualified: false,
          isFillIn: true,
          availableWeekdays: [0, 1, 2, 3, 4],
          unavailableDays: [],
          workedDates: [],
          scheduledShifts: 3, // 0 visible in Week 1 + 3 in Week 2
          target2wk: 6,
        },
      ],
    });

    render(<App payloadOverride={payload} />);

    const alexChip = screen.getByRole("button", { name: /Assign or drag driver Alex/i });
    const taylorChip = screen.getByRole("button", { name: /Assign or drag driver Taylor/i });
    const morganChip = screen.getByRole("button", { name: /Assign or drag driver Morgan/i });

    expect(alexChip.textContent).toContain("5/8");
    expect(taylorChip.textContent).toContain("4/8");
    expect(morganChip.textContent).toContain("3/6");

    // Stage assigning Morgan onto Day 1 Van 101 Morning -> Morgan increments from 3/6 to 4/6
    fireEvent.click(morganChip);
    fireEvent.click(screen.getByTestId("seat-1-101-1"));
    expect(morganChip.textContent).toContain("4/6");
    expect(alexChip.textContent).toContain("5/8");

    // Stage vacating Taylor on Day 1 Van 102 Seat 1 -> Taylor decrements from 4/8 to 3/8
    fireEvent.click(screen.getByRole("button", { name: /Open slot for Taylor on Van 102/i }));
    expect(taylorChip.textContent).toContain("3/8");
  });

  it("derives save button label from explicit editTarget regardless of isPrimary (Nit #1)", () => {
    // Draft Sandbox is isPrimary=true but editTarget="draft" -> "Save Staged Changes (N)"
    const draftPayload = makeManagerPayload({ isPrimary: true, editTarget: "draft" });
    render(<App payloadOverride={draftPayload} />);
    expect(screen.getByRole("button", { name: /^Save Staged Changes \(0\)$/i })).toBeTruthy();

    cleanup();
    // Stacked live block is isPrimary=false but editTarget="live" -> "Review & Apply Changes (N)"
    const stackedLivePayload = makeManagerPayload({ isPrimary: false, editTarget: "live" });
    render(<App payloadOverride={stackedLivePayload} />);
    expect(screen.getByRole("button", { name: /^Review & Apply Changes \(0\)$/i })).toBeTruthy();

    cleanup();
    // Primary live block is isPrimary=true and editTarget="live" -> "Review & Apply Changes (N)"
    const primaryLivePayload = makeManagerPayload({ isPrimary: true, editTarget: "live" });
    render(<App payloadOverride={primaryLivePayload} />);
    expect(screen.getByRole("button", { name: /^Review & Apply Changes \(0\)$/i })).toBeTruthy();
  });

  it("validates optional canQuickLogAttendance field in isBoardPayload", () => {
    expect(isBoardPayload(makeUiPayload())).toBe(true);
    expect(isBoardPayload(makeUiPayload({ canQuickLogAttendance: true }))).toBe(true);
    expect(isBoardPayload(makeUiPayload({ canQuickLogAttendance: false }))).toBe(true);
    const invalid = {
      ...makeUiPayload(),
      canQuickLogAttendance: "yes",
    };
    expect(isBoardPayload(invalid)).toBe(false);
  });

  it("opens quick-log menu on right-click in read_only Live mode and emits callout event (A6)", () => {
    const emitted: BoardComponentEvent[] = [];
    const payload = makeUiPayload({
      boardMode: "read_only",
      canQuickLogAttendance: true,
    });

    render(<App payloadOverride={payload} onEmitEvent={(evt) => emitted.push(evt)} />);

    const taylorSeat = screen.getByTestId("seat-1-102-1");
    const ctxEvent = new MouseEvent("contextmenu", {
      bubbles: true,
      cancelable: true,
      clientX: 120,
      clientY: 160,
    });
    const dispatched = fireEvent(taylorSeat, ctxEvent);
    expect(dispatched).toBe(false); // preventDefault called

    const menu = screen.getByTestId("attendance-quick-log-menu");
    expect(menu.textContent).toContain("Taylor");
    expect(menu.textContent).toContain("Van 102");

    fireEvent.click(screen.getByTestId("quick-log-action-callout"));
    expect(screen.queryByTestId("attendance-quick-log-menu")).toBeNull();
    expect(emitted).toHaveLength(1);
    expect(emitted[0]).toMatchObject({
      type: "attendance_action",
      block_id: "2026-10-25",
      action: "callout",
      slot: { day_idx: 1, vehicle_id: "102", shift_key: "Morning" },
      driver_name: "Taylor",
      iso_date: "2026-10-26",
      shift: "Morning",
    });
    expect(emitted[0]?.event_id).toBeGreaterThan(0);

    // Frozen assigned seat (day 0 Alex) also supports quick-log on Live boards
    const alexBtn = screen.getByTestId("quick-log-btn-0-102-1");
    fireEvent.click(alexBtn);
    fireEvent.click(screen.getByTestId("quick-log-action-tardy"));
    expect(emitted).toHaveLength(2);
    expect(emitted[1]).toMatchObject({
      type: "attendance_action",
      block_id: "2026-10-25",
      action: "tardy",
      slot: { day_idx: 0, vehicle_id: "102", shift_key: "Morning" },
      driver_name: "Alex",
      iso_date: "2026-10-25",
      shift: "Morning",
    });
    expect((emitted[1]?.event_id ?? 0) > (emitted[0]?.event_id ?? 0)).toBe(true);
  });

  it("opens quick-log menu via touch ⋮ button in manager_edit mode without triggering tap-to-edit", () => {
    const emitted: BoardComponentEvent[] = [];
    const payload = makeManagerPayload({ canQuickLogAttendance: true });

    render(<App payloadOverride={payload} onEmitEvent={(evt) => emitted.push(evt)} />);

    const triggerBtn = screen.getByTestId("quick-log-btn-1-102-1");
    expect(triggerBtn.getAttribute("type")).toBe("button");
    expect(triggerBtn.getAttribute("aria-label")).toContain("Taylor");

    fireEvent.click(triggerBtn);
    expect(screen.getByTestId("attendance-quick-log-menu")).toBeTruthy();
    // Seat must NOT be selected for tap-to-edit
    expect(screen.getByTestId("seat-1-102-1").className).not.toContain(
      "iboard-seat-selected-source",
    );

    fireEvent.click(screen.getByTestId("quick-log-action-tardy"));
    expect(emitted).toHaveLength(1);
    expect(emitted[0]).toMatchObject({
      type: "attendance_action",
      action: "tardy",
      driver_name: "Taylor",
      slot: { day_idx: 1, vehicle_id: "102", shift_key: "Morning" },
    });
  });

  it("closes quick-log menu on Escape, outside pointer click, scroll, and replaces on new seat", () => {
    const payload = makeUiPayload({
      boardMode: "read_only",
      canQuickLogAttendance: true,
    });
    render(<App payloadOverride={payload} />);

    // Escape closes menu
    fireEvent.click(screen.getByTestId("quick-log-btn-1-102-1"));
    expect(screen.getByTestId("attendance-quick-log-menu")).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByTestId("attendance-quick-log-menu")).toBeNull();

    // Outside pointerdown closes menu
    fireEvent.click(screen.getByTestId("quick-log-btn-1-102-1"));
    expect(screen.getByTestId("attendance-quick-log-menu")).toBeTruthy();
    fireEvent.pointerDown(document.body);
    expect(screen.queryByTestId("attendance-quick-log-menu")).toBeNull();

    // Outside mousedown closes menu
    fireEvent.click(screen.getByTestId("quick-log-btn-1-102-1"));
    expect(screen.getByTestId("attendance-quick-log-menu")).toBeTruthy();
    fireEvent.mouseDown(document.body);
    expect(screen.queryByTestId("attendance-quick-log-menu")).toBeNull();

    // Scroll closes menu
    fireEvent.click(screen.getByTestId("quick-log-btn-1-102-1"));
    expect(screen.getByTestId("attendance-quick-log-menu")).toBeTruthy();
    fireEvent.scroll(window);
    expect(screen.queryByTestId("attendance-quick-log-menu")).toBeNull();

    // Clicking another seat replaces single open menu
    fireEvent.click(screen.getByTestId("quick-log-btn-1-102-1"));
    expect(screen.getByTestId("attendance-quick-log-menu").textContent).toContain("Taylor");
    fireEvent.click(screen.getByTestId("quick-log-btn-0-102-1"));
    expect(screen.getAllByTestId("attendance-quick-log-menu")).toHaveLength(1);
    expect(screen.getByTestId("attendance-quick-log-menu").textContent).toContain("Alex");
  });

  it("never renders ⋮ button or opens menu on OPEN, GROUNDED, or CALLED OUT cells", () => {
    const payload = makeUiPayload({
      boardMode: "read_only",
      canQuickLogAttendance: true,
    });
    render(<App payloadOverride={payload} />);

    // Only Alex (0-102-1) and Taylor (1-102-1) are assigned
    expect(screen.queryByTestId("quick-log-btn-0-102-1")).toBeTruthy();
    expect(screen.queryByTestId("quick-log-btn-1-102-1")).toBeTruthy();

    // Open, Grounded, Called Out seats have zero quick-log buttons
    expect(screen.queryByTestId("quick-log-btn-0-101-1")).toBeNull(); // frozen open
    expect(screen.queryByTestId("quick-log-btn-1-101-1")).toBeNull(); // open solo
    expect(screen.queryByTestId("quick-log-btn-1-102-2")).toBeNull(); // open seat 2
    expect(screen.queryByTestId("quick-log-btn-0-104-1")).toBeNull(); // grounded
    expect(screen.queryByTestId("quick-log-btn-1-104-1")).toBeNull(); // called out

    for (const nonAssignedId of [
      "seat-0-101-1",
      "seat-1-101-1",
      "seat-1-102-2",
      "seat-0-104-1",
      "seat-1-104-1",
    ]) {
      fireEvent.contextMenu(screen.getByTestId(nonAssignedId));
      expect(screen.queryByTestId("attendance-quick-log-menu")).toBeNull();
    }
  });

  it("omits quick-log controls when canQuickLogAttendance is false, omitted, or dbReadError/disabled is true (A6, A9)", () => {
    // Omitted (default)
    render(<App payloadOverride={makeUiPayload({ boardMode: "read_only" })} />);
    expect(screen.queryByTestId("quick-log-btn-1-102-1")).toBeNull();
    fireEvent.contextMenu(screen.getByTestId("seat-1-102-1"));
    expect(screen.queryByTestId("attendance-quick-log-menu")).toBeNull();

    // Explicitly false (Driver View, Draft Sandbox, Past Schedules)
    cleanup();
    render(
      <App
        payloadOverride={makeUiPayload({
          boardMode: "driver_pickup",
          canQuickLogAttendance: false,
        })}
      />,
    );
    expect(screen.queryByTestId("quick-log-btn-1-102-1")).toBeNull();

    // dbReadError locks out quick-log even when flag is true
    cleanup();
    render(
      <App
        payloadOverride={makeUiPayload({
          boardMode: "read_only",
          canQuickLogAttendance: true,
          dbReadError: true,
        })}
      />,
    );
    expect(screen.queryByTestId("quick-log-btn-1-102-1")).toBeNull();
    fireEvent.contextMenu(screen.getByTestId("seat-1-102-1"));
    expect(screen.queryByTestId("attendance-quick-log-menu")).toBeNull();

    // disabled prop locks out quick-log
    cleanup();
    render(
      <App
        disabled={true}
        payloadOverride={makeUiPayload({
          boardMode: "read_only",
          canQuickLogAttendance: true,
        })}
      />,
    );
    expect(screen.queryByTestId("quick-log-btn-1-102-1")).toBeNull();
  });

  it("locks out quick-log while staged drag-and-drop edits exist and restores on Undo", () => {
    const payload = makeManagerPayload({ canQuickLogAttendance: true });
    render(<App payloadOverride={payload} />);

    // Initially available with 0 staged edits
    expect(screen.getByTestId("quick-log-btn-1-102-1")).toBeTruthy();

    // Stage vacating Taylor on Van 102 -> Alex (day 0) must also lose quick-log button
    fireEvent.click(screen.getByRole("button", { name: /Open slot for Taylor on Van 102/i }));
    expect(screen.queryByTestId("quick-log-btn-0-102-1")).toBeNull();
    expect(screen.queryByTestId("quick-log-btn-1-102-1")).toBeNull();
    fireEvent.contextMenu(screen.getByTestId("seat-0-102-1"));
    expect(screen.queryByTestId("attendance-quick-log-menu")).toBeNull();

    // Undo restores 0 staged edits -> quick-log triggers reappear
    fireEvent.click(screen.getByRole("button", { name: /Undo/i }));
    expect(screen.getByTestId("quick-log-btn-0-102-1")).toBeTruthy();
    expect(screen.getByTestId("quick-log-btn-1-102-1")).toBeTruthy();
  });
});
