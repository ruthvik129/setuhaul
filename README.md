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

## Conversation layer, tools and state

**The conversation layer** is `backend/setuhaul/agent.py` (plain Python) plus one LangChain agent (`agents/assistant.py`). One driver message is one turn:

1. **Duplicate check:** the same text from the same driver within 5 min is stored with `is_duplicate=1` and not answered again.
2. **Booking gate** (`agents/gate.py`, code, before any model): a Book tap, a typed YES to a confirmation code armed in the last 5 min, or the Confirm button commits through `gate.commit_booking` -> `engine.book_slot`. Nothing else books.
3. **The agent** (one model via OpenRouter, `SETUHAUL_AGENT_MODEL`, reasoning effort `SETUHAUL_REASONING_EFFORT`, default `low`):
     - round 1: a forced `read_message` call (structured output, the `TurnExtraction` schema in `agents/extraction.py`); code validates it, picks the load, records the ETA and prefetches the current-slot check;
     - then read-only tools (below), independent calls in one round;
     - last: `finish_turn` (decision `KEEP_CURRENT` / `OFFER_OPTIONS` / `ASK_DRIVER` / `ANSWER_STATUS` / `ESCALATED` / `NO_ACTION`, plus the reply).
4. **Code checks:** `agents/decision.py` validates the decision against this turn's tool results (one retry, then an AGENT_FAILURE card); safety nets in `agent._settle` escalate safety, "wants a person", cancel, regulated cargo, penalty, contradictory data and zero options; `agents/reply_guard.py` allows only this turn's times, docks and ids, and "booked" only when code booked, else the template in `chat/replies.py` is sent.
5. **Limits:** 5 model calls, 6 tool calls, `SETUHAUL_LLM_TIMEOUT_S` (8 s) per call, `SETUHAUL_TURN_BUDGET_S` (25 s) per turn, one retry of round 1 on a timeout or bad output.

**Tools the agent can call** (`agents/tools.py`; LangChain `StructuredTool`s with pydantic argument schemas, built per turn around the signed-in driver, who is never a tool argument; another driver's load is refused):

| Tool | What it does | Writes |
| --- | --- | --- |
| `read_message` | Forced first call: the driver's message as structured fields (intent, load, arrival, delay, finish-by, option number, flags, language) | records the ETA; a "book option 2" arms a confirmation (never books) |
| `get_driver_context` | The driver's loads and today's conversation facts | no |
| `get_shipment` | One of the driver's own loads | no |
| `check_current_slot` | Does the current booking still fit this arrival? | no |
| `search_options` | Feasible slots for this arrival, best first (`engine.search_options`) | records the ETA and the offer (`offer_log`); books nothing |
| `get_booking_status` | Current booking and pending request | no |
| `facility_plan_hint` | Read-only CP-SAT re-plan suggestion for one load | no |
| `escalate` | Hands the case to the coordinator with a reason code | opens a coordinator card |
| `finish_turn` | Ends the turn with the decision and the reply | no |

When a coordinator owns the case (stage `WITH_COORDINATOR` / `ESCALATED`) the agent gets the read-only subset only.

**State the conversation keeps** (all SQLite, details in "Storage and memory" above):

| State | Where | Written by |
| --- | --- | --- |
| Stage: `NEW`, `CLARIFY_SHIPMENT`, `CLARIFY_DELAY`, `OFFERED`, `PENDING_APPROVAL`, `CONFIRMED`, `WITH_COORDINATOR`, `ESCALATED`, `NO_SHIPMENT` | `conversation_state.stage` | the driver's turn |
| Load, facts (ETA, finish-by), open question, current offer id | `conversation_state.data_json` | the driver's turn |
| Nudge sent, stalled card | `conversation_state.sweep_json` | the 15 s ticker |
| Armed confirmation (token, slot, 5-min expiry) | `conversation_state.pending_json` | armed by code, consumed once |
| Options shown | `offer_log` (linked to the message) | `search_options` |
| Messages | `chat_messages` / `chat_threads` | turn, coordinator, engine |
| Short memory: last 6 messages, context only | read from `chat_messages` (`chat/history.py`) | never written |
| Every step of a turn | `agent_traces` + `backend/traces/YYYY-MM-DD.jsonl` | the turn |
| ETA history | `eta_updates`, `driver_exceptions` | `read_message` / `search_options` |

## Library versions

Pinned in `backend/pyproject.toml` and `web/package.json` (installed versions as of 29 Nov 2026):

| Layer | Library | Version |
| --- | --- | --- |
| Runtime | Python | 3.12 (`requires-python >=3.12`; tested on 3.12.9) |
| API | FastAPI / Starlette | 0.165.0 / 1.10.0 |
| API | Uvicorn | 0.54.0 |
| Validation | Pydantic | 2.14.4 |
| Agent | langchain-core | 1.8.4 |
| Agent | langchain-openai (OpenRouter through its OpenAI-compatible API) | 1.8.5 (openai 3.57.0) |
| HTTP | httpx | 0.28.1 |
| Scheduler | OR-Tools (CP-SAT) | 9.15.6755 |
| Config | PyYAML | 6.0.4 |
| Database | SQLite (Python stdlib `sqlite3`, WAL) | bundled with Python |
| Tests | pytest | 9.2.0 |
| Deploy (optional) | bedrock-agentcore, boto3 | unpinned (`agentcore` / `dev` extras); boto3 1.44.13 installed |
| Web | Node.js | 22 (tested on 22.19.0) |
| Web | Next.js | 15.5.29 |
| Web | React / React DOM | 19.3.1 |
| Web | TypeScript | 5.9.3 |
| Web | lucide-react | 0.511.0 |
| Web | ESLint | 9.39.5 |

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
