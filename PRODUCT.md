# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

Next.js (React) frontend, chosen by the user on 2026-11-21. It talks to the Python FastAPI backend from `setuhaul-design.md`, which owns the SQLite system of record, the feasibility and booking engine, and the Claude conversation agent. Live updates reach the browser over server-sent events.

## Users

One app, two roles, chosen at sign-in by phone number + OTP. The role comes from the account, never from anything the user types.

- **Driver** (primary job: get a trustworthy new dock appointment fast). Truck drivers for SetuHaul's company-owned and contracted fleet, messaging from the road, often stopped at the roadside, on a phone, sometimes in Hindi-English mix, after a breakdown, traffic or a loading delay. They see only the chat for their own shipments.
- **Coordinator** (primary job: keep the dock day honest and make the calls the system must not make alone). The operations coordinators at the facility (5 per shift across SetuHaul), working at a desk on a laptop or a wall screen. They see the live dock board, the escalation queue and the decision cards (no feasible slot, pending approvals, priority swaps for CRITICAL loads).
- **Evaluators** (demo audience, not a role in the app): course graders and FDE hiring managers watching a 10-minute presentation, including a "stampede" where many simulated drivers race for the same slots.

## Product Purpose

SetuHaul Logistics moves full-truckload freight across North and West India: 280 to 360 loads a day into 6 facilities with 32 dock doors. When a truck runs late, the driver needs a new dock appointment in a few turns of messy chat, and the warehouse must never promise one slot to two trucks. Success means: drivers get a usable outcome quickly, no conflicting or infeasible promises are made, and every case with no safe automatic answer reaches a coordinator with a complete record.

## Positioning

Conversation is soft and capacity is hard. The AI only understands the driver and explains; deterministic code decides feasibility, ranking and booking, and the database guarantees one active booking per slot. Every decision about moving another truck's commitment goes to a human coordinator with the full picture.

## Operating Context

- Snapshot data: one SQLite database for 4 August 2026, Asia/Kolkata (+05:30), with 2 facilities (Jaipur Distribution Centre FAC-JAI-01 with docks D1 to D6, Gurugram FAC-GGN-01 with D1 to D3), 21 shipments, 106 one-hour (D6: 90-minute) slots, 20 appointments.
- Dock types: STANDARD, REEFER (temperature-controlled, D5 only at Jaipur), HEAVY (D6, loads over 25,000 kg).
- Spike load: 20 to 35 driver messages within 30 minutes during disruptions; 15 to 25 on a normal day.
- No live GPS. ETAs come from the original plan, the driver, a warehouse estimate or an operations override, each with a confidence level.
- Appointment states: PENDING_CONFIRMATION, CONFIRMED, IN_PROGRESS, COMPLETED, CANCELLED, NO_SHOW, REJECTED. Priorities: LOW, NORMAL, HIGH, CRITICAL.
- Facility rules: reefer only on D5, heavy dock above 25,000 kg, no new start after 21:00 without approval, no-show after 30 minutes.

## Capabilities and Constraints

- Driver: report a delay, answer only the questions the system can't look up, see ranked options with reasons, book one, be told plainly when a slot was just taken or when nothing fits and a coordinator has the case.
- Coordinator: watch the dock timeline live; act on decision cards (no feasible slot, after-21:00 approvals, pending warehouse confirmations, CRITICAL swap proposals with flags such as truck unloading, at gate, starts within 45 minutes, already moved today, holder has no alternative).
- The agent never decides alone: double-promising, vehicle-dock fit, ranking scarce capacity under conflict, or whether a booking committed.
- Hard checks no human can override: dock type, weight limit, dock breakdown or maintenance, a truck that is mid-unload.
- Out of scope: national network optimisation, carrier selection, autonomous safety decisions, hazmat/customs/legal workflows, penalty approval.
- Undecided: whether a coordinator view for Gurugram ships in the first version (data supports it; demo centres on Jaipur).

## Brand Commitments

Client name: SetuHaul Logistics Pvt. Ltd. No existing logo, palette or brand assets were supplied.

## Evidence on Hand

- Brief: `~/Documents/workspace/fde-academy/C3-Hub/05-projects/mini-project-2/brief.pdf` (read-only course repo).
- Database and guide: the same folder's `data/` (setuhaul_freight_operations.db, database guide, data dictionary, ER diagram).
- Engineering plan: `setuhaul-design.md` in this folder.
- No real driver testimonials, customer logos, benchmarks or production metrics exist. Do not invent them.

## Product Principles

1. Never promise what the database hasn't committed.
2. Ask the driver only what the system can't look up.
3. Every refusal carries a reason and a next step.
4. Humans decide trade-offs between trucks; the system supplies the facts.
5. Show the state honestly: as-of times, confidence and pending status are always visible.

## Accessibility & Inclusion

Drivers read on small phones outdoors and may have limited English: short sentences, large touch targets, high contrast. Coordinator states (priority, dock status, booking status) must never rely on colour alone.
