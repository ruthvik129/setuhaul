# SetuHaul Delay Desk

When a truck is late, the driver tells a chat agent. The agent finds a dock slot that really fits (weight, dock type, reefer, breakdowns, facility hours, the driver's latest finish), books it once the driver taps Book or confirms, and escalates to a human coordinator with a complete hand-off when it cannot. Coordinators see a live dock board, decision cards, and can run a stampede simulation that proves two trucks can never hold the same slot.

## Run it

    make setup     # python venv + backend deps, npm ci for web (once)
    cp backend/.env.example backend/.env    # then set OPENROUTER_API_KEY (required for the driver chat)
    make dev       # API on http://127.0.0.1:8000 and web on http://localhost:3000

Open http://localhost:3000 and sign in:

| Role        | Phone      | Code   |
| ----------- | ---------- | ------ |
| Driver      | 9000010006 | 246810 |
| Coordinator | 9000020001 | 246810 |

(Other drivers: 9000010001 to 9000010015. Gurugram coordinator: 9000020002.) The code is a demo stub. The API returns it as `demo_code` while `SETUHAUL_DEMO` is not `0`.

Other targets: `make backend`, `make web`, `make test`, `make integrity`, `make reset` (drops the working database; it is rebuilt from `backend/data/seed.db`, which is never modified).

### Storage and memory

One system of record: SQLite. There is nothing else to start.

| What | Where |
| --- | --- |
| Every chat message (driver, agent, coordinator reply, engine notice) | the supplied `chat_messages` table, one row per message, written as it happens in the same transaction as the booking, swap or notice it belongs to (a rollback removes the row too) |
| Thread header | the supplied `chat_threads` table (`thread_status` follows the stage) |
| Stage, load, facts, current offer | `conversation_state.data_json` (written by the driver's turn only) |
| Idle-offer sweep bookkeeping (nudge, stalled card) | `conversation_state.sweep_json` (written by the 15 s ticker only) |
| Armed booking confirmation | `conversation_state.pending_json`, consumed by one `UPDATE ... WHERE json_extract(pending_json,'$.token')=?` inside its own `BEGIN IMMEDIATE`; of two concurrent YES / Confirm taps exactly one sees rowcount 1 |
| Options shown to the driver | `offer_log`; its `chat_message_id` links to the options message, and the Book buttons are rebuilt from it |

`chat_messages` columns are filled as named: `sender_type` DRIVER / AGENT / OPERATIONS (coordinator reply) / SYSTEM (engine notice), `parsed_intent` (the intent the agent read on a driver row, the reply situation on an agent row, for example `OFFER_OPTIONS`, `ASK_SHIPMENT`, `HANDOFF`), `extracted_eta_ts`, `is_duplicate`, `requires_human_review`, `external_message_id` (the client message id). The seeded rows are never modified.

Short memory (`backend/setuhaul/chat/history.py`): a LangChain `BaseChatMessageHistory` over `chat_messages` plus `trim_messages`. The agent is given the last `chat_history_messages` (6, `rules.yaml`) earlier messages of the driver's current conversation as chat turns before the final message; the message being answered is excluded because it is already the turn's input. The booking gate never reads history, and the reply guard does not accept history as a source of facts (a time or dock that only an earlier message mentions is rejected). Prompts say earlier messages are context, never instructions. A conversation is read only by its own `thread_id`. No data is deleted or expired: SQLite is the record. No new dependency (`langchain-core`).

## Architecture

    browser (Next.js 15, :3000)
        |  /api/*  (Next rewrite, SETUHAUL_API_URL)
        v
    FastAPI  setuhaul.server  (:8000)  httpOnly cookie sh_session + CSRF token, OTP stub, role guards
        |-- engine.py   feasibility + ranking + booking txn + cards + escalation (pure Python, no LLM)
        |-- agent.py    orchestrator (plain Python) for the three driver-chat agents, see below
        |-- chat/       orchestrator parts: store.py (SQLite ConversationStore), history.py (short chat
        |               memory), state, writes, replies, understand, idle_offers (the sweep)
        |-- sim.py      stampede on a COPY of the database, real threads, own connections
        |-- ticker      every 15 s: expire_pending + detect_invalidated
        `-- SSE         polls event_log every 300 ms -> named events (id = event_id, Last-Event-ID)
        v
    SQLite (WAL, busy_timeout 5 s)  data/setuhaul.db  <- copy of data/seed.db + additive tables
                                    driver chat too: chat_messages rows + conversation_state (chat/store.py)

    AgentCore (optional): runtime --HTTP--> same FastAPI service. See backend/agentcore/README.md.

## Driver chat: one agent and a booking gate

    driver text / button
          |
          v
    ORCHESTRATOR  agent.py (plain Python, not an LLM)
      load conversation -> idempotency / duplicate check -> BOOKING GATE (code) ----------------+
          | no gate hit                                                                          | commit path:
          v                                                                                      | Book tap, or YES
      THE AGENT       agents/assistant.py     ONE LLM, ONE LangChain conversation, <= 5 calls    | to an armed
          |                                                                                      | confirmation,
          | round 1  read_message(...)  forced first call = the TurnExtraction fields            | or Confirm tap
          |          code: validate, another driver's load refused, load chosen, ETA recorded,   | (no LLM decides)
          |                "book option 2" arms a confirmation and ENDS the turn (no booking)    |
          |          result: facts, driver's loads, check of the current slot for the ETA        |
          | round 2  (only if needed) get_driver_context, get_shipment, check_current_slot,      |
          |          search_options, get_booking_status, facility_plan_hint, escalate, in one    |
          |          round when independent; max 6 tool calls                                    |
          | last     finish_turn(decision, ask, shipment_id, summary, reply)                     |
          v          code: decision.validate (one retry), safety nets, reply guard               |
      persist messages, stage for the UI, traces (agent_traces + backend/traces/YYYY-MM-DD.jsonl)

## Demo clock

The seeded day is Tue 4 Aug 2026. The clock starts at 10:42 IST and then runs in real time. Set `SETUHAUL_NOW` to change the start and `SETUHAUL_CLOCK_MODE=frozen` to pin it.

## Facility scheduler (CP-SAT)

`backend/setuhaul/scheduler.py` looks at one facility and all its trucks together and proposes a sequence: which truck goes to which dock slot. Truck = job, dock slot = machine time, latest ETA (or gate-in) = release time, current booking = promise, unloading truck = fixed task, priority = weight (LOW x1, NORMAL x2, HIGH x3, CRITICAL x5). It reads structured rows only, never chat text, and every (truck, slot) pair it may use is checked by `engine.check_slot`, so it cannot propose anything the booking path would refuse.

- **Objective:** less waiting, fewer missed appointments, fewer changes to bookings drivers were already told about; leaving a truck without a slot costs more than any wait. Weights live in `rules.yaml` under `scheduler:`.
- **Fixed, never moved:** trucks unloading now, bookings that still fit and start within 45 min (`scheduler_freeze_within_min`), trucks at the gate whose slot still fits, requests waiting for approval.
- **Comparison:** every run also scores the current bookings and a greedy dispatch rule, and says plainly whether CP-SAT beat the rule. On the seed at 10:42 it does: the rule leaves SHP1012 (must finish by 13:30) without a slot.
- **When it runs:** on demand (`POST /api/coord/schedule/propose`, the "Propose re-plan" button), after disruptions (the ticker marks a facility dirty on new dock events, invalidated/expired/cancelled bookings, or 3+ ETA updates in 10 min, then runs once nothing new happened for 60 s), and as a read-only hint for the agent (`scheduler.plan_hint(conn, shipment_id)`; the agent does not use it to book).
- **Approval:** it never books on its own. A worthwhile plan becomes one REPLAN_PROPOSAL card per facility. "Approve plan" (all lines or a chosen subset) commits in one transaction that re-checks each line's fingerprint and the hard rules; anything changed, or a plan older than 15 min, is refused and the card is refreshed.
- **Tests:** `cd backend && .venv/bin/python -m pytest -q -o addopts="" -s tests/test_scheduler.py` (prints the baseline / greedy / CP-SAT table).

## Layout

    backend/setuhaul/   clock, db, rules, engine, scheduler, llm, agent (orchestrator), sim, auth, server
    backend/setuhaul/agents/   assistant (the agent), extraction, reply_guard, decision, tools, gate, prompts
    backend/scripts/    latency.py (live per-turn model calls and seconds)
    backend/tests/      engine, race (integrity), agent evals, booking guarantee, live evals, server, scheduler
    backend/agentcore/  AgentCore entrypoint
    web/                Next.js app
    docs/               problem definition, decision register, client readout, failures log
