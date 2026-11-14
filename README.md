# 🚐 Dynamic Fleet Scheduling & Dispatch Optimization Engine

An enterprise-grade **multi-constraint combinatorial scheduling and dispatch platform** built with **Google OR-Tools (CP-SAT)**, **SQLAlchemy 2.0 (Async PostgreSQL ORM)**, **Pydantic v2**, **Gemini 3.5 Flash-Lite**, and **Streamlit**.

Designed to solve the 14-day bi-weekly vehicle & driver scheduling problem for any number of vehicles and driver, across Morning and Afternoon shift windows—complete with 1-person and 2-person crew configurations, mid-cycle schedule freezes, automated compliance guardrails, and a transactional shift-swap & PTO portal.

---

## 🏗️ 4-Layer Architectural Blueprint

The system is structured around strict separation of concerns so the optimization engine and transactional business rules remain 100% decoupled from the presentation layer:

```mermaid
flowchart TD
    subgraph Layer1["Tier 1: Domain & Schema Layer (src/models.py, src/default_data.py)"]
        D1["DriverProfile, VehicleSpec, CycleDateConfig, SolverConfig"]
        D2["Synthetic Fleet & Roster Factories (generate_synthetic_fleet / drivers)"]
    end

    subgraph Layer2["Tier 2: Combinatorial Optimization Engine (src/solver.py, src/mid_cycle_freeze.py)"]
        S1["CP-SAT Boolean Decision Tensor: X[driver, vehicle, day, shift, seat]"]
        S2["Hard Constraints: Shift windows, rest limits, max 6 consecutive days, 2-person qualification"]
        S3["Multi-Objective Soft Penalties: Target shift equity, ranked vehicle preferences, consecutive blocks"]
    end

    subgraph Layer3["Tier 3: Transactional Services & Guardrails (src/swap_routes.py, src/guardrails.py)"]
        G1["Async SQLAlchemy 2.0 PostgreSQL Persistence (src/database.py, src/history_store.py)"]
        G2["Transactional Shift Swaps, 1-Way Giveaways, Open Pickups & Multi-Day PTO"]
        G3["Gemini 3.5 Flash-Lite Natural-Language Intent Parser (src/gemini_swap_assistant.py)"]
    end

    subgraph Layer4["Tier 4: Multi-Role Presentation Layer (app.py, src/ui/*)"]
        U1["Driver Workspace: Master Board, Individual Schedule (.ics / Google Calendar), Swap Portal"]
        U2["Manager Workspace: CP-SAT Control Panel, Draft Sandbox, Attendance & Callout Analytics"]
    end

    Layer1 --> Layer2
    Layer1 --> Layer3
    Layer2 --> Layer3
    Layer3 --> Layer4
```

---

## 🧮 Mathematical Formulation (OR-Tools CP-SAT)

The solver (`src/solver.py`) formulates the 14-day scheduling horizon $T = \{0, \dots, 13\}$, fleet $V$, driver roster $D$, shift windows $S = \{\text{Morning}, \text{Afternoon}\}$, and crew seats $C \in \{1, 2\}$ as a binary integer program:

### Decision Variables
$$X_{d, v, t, s, c} \in \{0, 1\} \quad \forall d \in D,\; v \in V,\; t \in T,\; s \in S,\; c \in C_{v,t}$$

### Hard Constraints
1. **Single Assignment per Seat**: Every active vehicle-shift-seat slot is assigned at most one driver:
   $$\sum_{d \in D} X_{d, v, t, s, c} \le 1$$
2. **At Most One Shift per Driver per Day**: No driver can work multiple vehicles, shifts, or seats on the same day:
   $$\sum_{v \in V} \sum_{s \in S} \sum_{c \in C_{v,t}} X_{d, v, t, s, c} \le 1$$
3. **Shift Window Dedication & Availability**: Drivers are clamped to their dedicated shift window (`Morning` or `Afternoon`), weekly availability mask, and approved PTO / unavailable dates.
4. **Maximum Consecutive Working Days ($\le 6$ Days)**: Prevents fatigue across any rolling 7-day window:
   $$\sum_{\tau = t}^{t+6} \text{Work}_{d, \tau} \le 6 \quad \forall t \in \{0, \dots, 7\}$$
5. **2-Person Crew Qualification**: Vehicles configured with `crew_size = 2` restrict both Seat 1 and Seat 2 to drivers with `two_person_qualified = True`.
6. **Mid-Cycle Freeze Clamping**: When re-solving mid-cycle (`freeze_before_day_idx = k`), all assignments for days $t < k$ are locked to their historical state while remaining targets scale proportionally.

### Multi-Objective Function
Maximizes total schedule utility across weighted soft objectives:
- **Coverage Maximization**: Heavily rewards filling every active vehicle seat (`+1,000,000` per filled seat).
- **Target Equity & Historical Fairness Boost**: Penalizes absolute deviation $| \text{Shifts}_d - \text{Target}_d |$ and boosts priority for drivers under-scheduled in the prior cycle.
- **Ranked Vehicle Affinity**: Rewards assigning drivers to their 1st, 2nd, or 3rd preferred vehicles.
- **Consecutive Block Cohesion**: Penalizes isolated single-day work islands and split off-days for drivers requesting contiguous blocks.

---

## ✨ Key Capabilities

* **Role-Based Access Control (Driver vs. Dispatch Manager)**:
  * **Driver View**: Interactive Master Schedule Board, personalized 2-week schedule with 1-click `.ics` iCalendar download & Google Calendar links, and the Shift Swap & Time-Off Portal.
  * **Manager View**: Full CP-SAT parameter tuning, Private Draft Sandbox for what-if simulations, Mid-Cycle Freeze controls, Excel round-trip import/export, and Attendance/Callout analytics.
* **AI-Powered Shift Swap & PTO Assistant**:
  * Uses **Gemini 3.5 Flash-Lite** (`src/gemini_swap_assistant.py`) with structured Pydantic schema output to translate natural-language requests (*"give my shift on Monday to Alex"* or *"I need Saturday off"*) directly into validated swap payloads.
* **Automated Compliance Guardrails**:
  * Real-time pre-approval checks (`src/guardrails.py`) flag 7+ consecutive day streak violations and unqualified 2-person van assignments before a manager approves a trade.
* **Async Relational Persistence**:
  * Powered by **SQLAlchemy 2.0 AsyncORM** (`src/database.py`, `src/history_store.py`) with a persistent background event loop thread so Streamlit synchronous reruns safely execute non-blocking database transactions.

---

## 🚀 Quick Start

### 1. Clone & Install Dependencies
Using [`uv`](https://github.com/astral-sh/uv) (recommended) or standard `venv`:

```bash
uv venv .venv
source .venv/bin/activate
uv pip install -r requirements.txt
```

### 2. Configure Environment (Optional for Demo Mode)
The app runs out-of-the-box with built-in demo defaults:
- **Demo Manager Email**: `fleet.manager@example.com` (or `dispatch.lead@example.com`)
- **Demo Manager PIN**: `123456`

To customize credentials, database URL, or enable the Gemini AI assistant, copy the example templates:
```bash
cp .env.example .env
cp .streamlit/secrets.toml.example .streamlit/secrets.toml
```

### 3. Launch the Application
```bash
streamlit run app.py
```

### 4. Run the Headless Solver or Automated Test Suite
You can invoke the CP-SAT solver directly from Python without starting Streamlit:
```python
from src.default_data import generate_synthetic_drivers, generate_synthetic_fleet
from src.solver import solve_schedule

fleet = generate_synthetic_fleet(num_vehicles=7, active_count=5)
drivers = generate_synthetic_drivers(num_drivers=18, fleet=fleet)
result = solve_schedule(drivers=drivers, fleet=fleet)
print(result.status, f"Assigned {len(result.assignments)} shifts in {result.solve_time_seconds:.2f}s")
```

Run the full unit & integration test suite (36 tests across solver, guardrails, persistence, auth, swap routes, and Gemini assistant):
```bash
pytest
```

---

## 📁 Repository Structure

```text
├── app.py                          # Tier 4 Streamlit application entrypoint
├── pyproject.toml                  # Project metadata & pytest configuration
├── requirements.txt                # Pinned production dependencies
├── .env.example                    # Environment variable template
├── .streamlit/secrets.toml.example # Streamlit secrets template
├── src/
│   ├── models.py                   # Tier 1 domain dataclasses & normalization helpers
│   ├── default_data.py             # Baseline roster + procedural synthetic data factories
│   ├── solver.py                   # Tier 2 Google OR-Tools CP-SAT optimization engine
│   ├── mid_cycle_freeze.py         # Mid-cycle freeze clamping & proportional target scaling
│   ├── guardrails.py               # Compliance guardrails (streaks, 2-person qualifications)
│   ├── database.py                 # Tier 3 SQLAlchemy 2.0 Async ORM schema
│   ├── history_store.py            # Async PostgreSQL CRUD & historical fairness boost engine
│   ├── swap_routes.py              # Transactional swap, giveaway, pickup & PTO mutations
│   ├── gemini_swap_assistant.py    # Gemini 3.5 Flash-Lite natural-language intent parser
│   ├── attendance_service.py       # Callout & attendance tracking service
│   ├── email_service.py            # SMTP & 1-click Gmail/mailto notification service
│   ├── calendar_export.py          # RFC 5545 .ics calendar & Google Calendar link generator
│   ├── excel_exporter.py           # Multi-sheet OpenPyXL workbook exporter
│   ├── excel_importer.py           # Crew-aware Excel schedule parser & importer
│   └── ui/                         # Modular Streamlit tabs & components
└── tests/                          # Pytest suite (CP-SAT, guardrails, async DB, auth, AI)
```
