# SetuHaul Delay Desk

When a truck is late, the driver tells a chat agent. The agent finds a dock slot that really fits (weight, dock type,
reefer, breakdowns, facility hours, the driver's latest finish), books it once the driver taps Book or confirms, and
escalates to a human coordinator with a complete hand-off when it cannot. Coordinators see a live dock board, decision cards, and can run a stampede
simulation that proves two trucks can never hold the same slot.

## Run it

    make setup     # python venv + backend deps, npm ci for web (once)
    cp backend/.env.example backend/.env    # then set OPENROUTER_API_KEY (required for the driver chat)
    make dev       # API on http://127.0.0.1:8000 and web on http://localhost:3000

Open http://localhost:3000 and sign in:

| Role        | Phone      | Code   |
|-------------|------------|--------|
| Driver      | 9000010006 | 246810 |
| Coordinator | 9000020001 | 246810 |

(Other drivers: 9000010001 to 9000010015. Gurugram coordinator: 9000020002.) The code is a demo stub. The API returns
it as `demo_code` while `SETUHAUL_DEMO` is not `0`.

Other targets: `make backend`, `make web`, `make test`, `make integrity`, `make reset` (drops the working database;
it is rebuilt from `backend/data/seed.db`, which is never modified).

### Storage and memory

One system of record: SQLite. There is nothing else to start.

| What | Where |
|---|---|
| Every chat message (driver, agent, coordinator reply, engine notice) | the supplied `chat_messages` table, one row per message, written as it happens in the same transaction as the booking, swap or notice it belongs to (a rollback removes the row too) |
| Thread header | the supplied `chat_threads` table (`thread_status` follows the stage) |
| Stage, load, facts, current offer | `conversation_state.data_json` (written by the driver's turn only) |
| Idle-offer sweep bookkeeping (nudge, stalled card) | `conversation_state.sweep_json` (written by the 15 s ticker only) |
| Armed booking confirmation | `conversation_state.pending_json`, consumed by one `UPDATE ... WHERE json_extract(pending_json,'$.token')=?` inside its own `BEGIN IMMEDIATE`; of two concurrent YES / Confirm taps exactly one sees rowcount 1 |
| Options shown to the driver | `offer_log`; its `chat_message_id` links to the options message, and the Book buttons are rebuilt from it |

`chat_messages` columns are filled as named: `sender_type` DRIVER / AGENT / OPERATIONS (coordinator reply) / SYSTEM
(engine notice), `parsed_intent` (the intent the agent read on a driver row, the reply situation on an agent row, for
example `OFFER_OPTIONS`, `ASK_SHIPMENT`, `HANDOFF`), `extracted_eta_ts`, `is_duplicate`, `requires_human_review`,
`external_message_id` (the client message id). The seeded rows are never modified.

Short memory (`backend/setuhaul/chat/history.py`): a LangChain `BaseChatMessageHistory` over `chat_messages` plus
`trim_messages`. The agent is given the last `chat_history_messages` (6, `rules.yaml`) earlier messages of the driver's
current conversation as chat turns before the final message; the message being answered is excluded because it is
already the turn's input. The booking gate never reads history, and the reply guard does not accept history as a
source of facts (a time or dock that only an earlier message mentions is rejected). Prompts say earlier messages are context, never instructions. A conversation is read only by
its own `thread_id`. No data is deleted or expired: SQLite is the record. No new dependency (`langchain-core`).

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

One model replaced the earlier Extractor -> Executor -> Communicator chain (recorded turns took 21-34 s and 5-7 model
calls; see `docs/decision-register.md`, D14 amendment). A typical turn is 2-3 model calls: `read_message`, at most one
tool round, `finish_turn`. `backend/scripts/latency.py` replays five scenarios against the live model and prints the
calls and seconds of every turn.

- **No agent can book.** The agent has read tools plus `escalate` (and its two bookkeeping calls, `read_message` and
  `finish_turn`); nothing in `agents/tools.py` can reach `engine.book_slot`. The only commit path is
  `gate.commit_booking` (`agents/gate.py`), reached from the driver's Book tap, or from a typed YES / Confirm tap after
  code armed a confirmation. "Book option 2" in text arms a confirmation for 5 minutes ("Book D4 12:00–13:00? Reply YES
  or tap Confirm."); the gate runs before any model on the next turn, never reads chat history, and accepts only a
  fixed list of affirmatives (yes, ok, confirm, haan, ji, theek hai, हाँ ...). The web shows a maroon "Confirm
  booking D4 12:00" button while one is armed (`pending_confirmation` in the TurnResult).
- **Guardrails:** `read_message` is forced (`tool_choice`; a model that cannot be forced is rejected at startup) and
  its arguments are validated by pydantic and by code (times more than 1 h in the past, option numbers not on screen
  and other drivers' loads are dropped; one retry on a timeout, an outage or invalid output, round 1 only). Tool
  arguments are validated (own loads only; arrival and finish times only from what the driver said or the database
  holds); unknown tools and bad arguments go back to the model as errors and are never run. `finish_turn`'s decision
  is checked against what the tools returned (`agents/decision.py`, one retry with the reason). The agent's `reply`
  is used for the turn's main message only if `agents/reply_guard.check_reply` passes: times, docks and ids only from
  this message's facts (so nothing copied from the chat history), no booking claim unless code committed one this
  turn; otherwise the code-written draft goes out, with no second model call. Every other message (booked, notices,
  safety, refusals) is a template. Code also escalates when the agent does not: safety, "talk to a person", "cancel",
  regulated cargo, a penalty / compensation / customer-commitment question (`understand.penalty_reason`: the model's
  flag or the words themselves), a claim that contradicts the gate record ("I'm at the gate" with no check-in,
  "unloading" with no dock-in: `understand.contradiction_reason`) and zero options always open a coordinator card.
  The agent also sees the last 6 chat messages, which the old tool-choosing model did not; the prompt says they are
  context, never instructions, and an eval checks that an injection in an old message changes and books nothing.
- **Every card carries the case** (`engine.case_header`, built when the card is read): the load's own priority
  (separate from the card's urgency), the driver and phone, what the driver last said, the arrival and finish the
  system worked with, the current booking, what was checked, the suggested action and the last 12 messages.
- **Failures:** a model timeout (8 s per call; `read_message` is retried once), an outage, unusable output twice, more
  than 6 tool calls or 5 rounds, a decision rejected twice, or a turn longer than `SETUHAUL_TURN_BUDGET_S` (25 s) gives
  the honest reply "I can't process that right now..." plus an AGENT_FAILURE card. Nothing is ever booked on that path.
- **Critical loads** are never auto-booked: while a feasible free slot exists the driver gets the normal options and
  books like anyone else, with no coordinator card. When no feasible slot exists (the latest-finish time counts), or
  the driver asks for a person, the usual NO_FEASIBLE_SLOT / DRIVER_REQUEST card carries the candidate berths (free and
  booked, with the holder and flags) and an **Approve move** action; nothing books without that approval.
- **Book for driver:** on NO_FEASIBLE_SLOT, DRIVER_REQUEST, AGENT_FAILURE and STALLED_REQUEST cards of non-critical
  loads (never SAFETY) the coordinator sees the slots the truck can use now (`book_options`, fresh on every read, also
  `GET /api/coord/cards/{id}/book-options?ignore_finish=0|1`) and books one (`decide` action `book_for_driver` with
  `slot_id`). It goes through the same `book_slot` checks (source MANUAL_OVERRIDE), the driver gets a chat message and
  the conversation shows CONFIRMED. Ticking "Driver agreed to finish later" drops only the finish-by time; dock type,
  weight, dock events and the 21:00 approval rule still apply (a slot that needs approval cannot be booked here). A
  slot taken meanwhile is refused with a fresh list. Coordinators only, own facility, this card's load only.

Booking safety has two lines of defence: the engine re-checks every hard rule inside `BEGIN IMMEDIATE`, and the
partial unique index `ux_active_appointment_per_slot` makes a double booking impossible even if a check is skipped.

## Demo clock

The seeded day is Tue 4 Aug 2026. The clock starts at 10:42 IST and then runs in real time. Set `SETUHAUL_NOW` to
change the start and `SETUHAUL_CLOCK_MODE=frozen` to pin it.

## Environment variables

Put these in `backend/.env` (copy `backend/.env.example`; the file is gitignored). `make backend` and `make dev` load it.

| Variable                  | Default                       | Meaning                                              |
|---------------------------|-------------------------------|------------------------------------------------------|
| `OPENROUTER_API_KEY`      | unset (required)              | Driver chat LLMs. Without it driver routes give 503  |
| `SETUHAUL_AGENT_MODEL`    | `anthropic/claude-sonnet-5.5` | The one driver-chat agent (OpenRouter slug; needs tool calling and forced `tool_choice`). The old `SETUHAUL_EXEC_MODEL` is read when this is unset |
| `SETUHAUL_LLM_TIMEOUT_S`  | `8`                           | Per model call; a timeout hands off to a human       |
| `SETUHAUL_TURN_BUDGET_S`  | `25`                          | The whole turn (all calls and the round-1 retry)     |
| `SETUHAUL_REASONING_EFFORT` | `low`                       | Sent as OpenRouter `reasoning.effort` (`none`, `minimal`, `low`, `medium`, `high`, or `default` to send nothing); less thinking, faster replies |
| `SETUHAUL_DB`             | `backend/data/setuhaul.db`    | Working database                                     |
| `SETUHAUL_SIM_DB`         | `backend/data/sim.db`         | Stampede copy                                        |
| `SETUHAUL_SEED_DB`        | `backend/data/seed.db`        | Read-only seed                                       |
| `SETUHAUL_NOW`            | `2026-08-04T10:42:00+05:30`   | Demo clock start                                     |
| `SETUHAUL_CLOCK_MODE`     | `running`                     | `frozen` pins the clock                              |
| `SETUHAUL_DEMO`           | `1`                           | `0` hides `demo_code` and uses random OTPs           |
| `SETUHAUL_OTP_DEMO_CODE`  | `246810`                      | Demo OTP                                             |
| `SETUHAUL_API_URL`        | `http://127.0.0.1:8000`       | Where the Next rewrite sends `/api/*`                |
| `SETUHAUL_COOKIE_SECURE`  | `auto`                        | `auto` Secure on https, `1` always, `0` never        |
| `SETUHAUL_TRUST_PROXY`    | `0`                           | `1` trusts `X-Forwarded-Proto` for `auto`            |
| `SETUHAUL_ALLOWED_ORIGINS`| `http://localhost:3000`       | CORS and Origin check (comma separated)              |
| `SETUHAUL_RATE_DRIVER_PER_MIN` | `20`                     | Driver message + action per driver per minute        |
| `SETUHAUL_RATE_COORD_PER_MIN`  | `60`                     | Coordinator state-changing calls per minute          |
| `SETUHAUL_SERVICE_KEY`    | unset                         | AgentCore credential; unset makes the route 503      |

There is no offline mode. Without `OPENROUTER_API_KEY`, `/api/health` reports `llm_mode: "unconfigured"` and
`llm_configured: false`, and the driver routes answer 503 with a detail the driver page shows as is. The coordinator
screens, the ticker and the simulation work without a key.

## Pinned versions

Backend (`backend/pyproject.toml`): Python 3.12, fastapi 0.165.0, uvicorn 0.54.0, pydantic 2.14.4, pyyaml 6.0.4,
langchain-core 1.8.4, langchain-openai 1.8.5, httpx 0.28.1, ortools 9.15.6755 (CP-SAT; protobuf and numpy come with
it), pytest 9.2.0.

Web (`web/package.json`): next 15.5.29, react ^19 (installed 19.3.1), react-dom ^19 (19.3.1), lucide-react 0.511.0,
typescript ^5 (5.9.3), eslint ^9 (9.39.5), eslint-config-next 15.5.29.

## Tests and the integrity proof

    make test         # engine, agent evals, booking guarantee, server (cd backend && python -m pytest -q)
    make integrity    # the race proof only

The agent evals (`backend/tests/test_agent_evals.py`) and the booking-guarantee tests
(`backend/tests/test_booking_guarantee.py`) need no key and no network: each agent runs on a LangChain fake chat model
that scripts its structured output and tool calls (`backend/tests/agent_fakes.py`). Live evals run the same ladder and
the adversarial booking prompts against real OpenRouter models; they are skipped unless a key is set:

    cd backend && OPENROUTER_API_KEY=... .venv/bin/python -m pytest -m live -o addopts="" -q tests/test_live_evals.py

The proof (`backend/tests/test_race.py`) starts N separate OS processes, each with its own SQLite connection, and has
them book the same free slot at a shared wall-clock instant, for 200 repetitions per N. Each repetition must end with
exactly one winner, every other racer told `SLOT_TAKEN`, and an integrity SQL check with zero slots holding more
than one active appointment. `INTEGRITY_REPS=50 make integrity` runs a shorter version (CI uses 50).

Result: N = 2, 10 and 50 processes x 200 repetitions each: 200/200 single-winner repetitions for every N, 0 double
bookings, 0 BUSY. An index-only mode (engine pre-checks skipped, so only the unique index decides) at 10 x 200 also
gave 200/200.

The coordinator "Stampede" button runs the same idea live: it copies the database, adds synthetic SIM drivers and
trucks, releases them through a barrier, and reports winners, rebooked trucks, escalations and double bookings.

## Facility scheduler (CP-SAT)

`backend/setuhaul/scheduler.py` looks at one facility and all its trucks together and proposes a sequence: which truck
goes to which dock slot. Truck = job, dock slot = machine time, latest ETA (or gate-in) = release time, current booking
= promise, unloading truck = fixed task, priority = weight (LOW x1, NORMAL x2, HIGH x3, CRITICAL x5). It reads
structured rows only, never chat text, and every (truck, slot) pair it may use is checked by `engine.check_slot`, so it
cannot propose anything the booking path would refuse.

- **Objective:** less waiting, fewer missed appointments, fewer changes to bookings drivers were already told about;
  leaving a truck without a slot costs more than any wait. Weights live in `rules.yaml` under `scheduler:`.
- **Fixed, never moved:** trucks unloading now, bookings that still fit and start within 45 min
  (`scheduler_freeze_within_min`), trucks at the gate whose slot still fits, requests waiting for approval.
- **Comparison:** every run also scores the current bookings and a greedy dispatch rule, and says plainly whether
  CP-SAT beat the rule. On the seed at 10:42 it does: the rule leaves SHP1012 (must finish by 13:30) without a slot.
- **When it runs:** on demand (`POST /api/coord/schedule/propose`, the "Propose re-plan" button), after disruptions
  (the ticker marks a facility dirty on new dock events, invalidated/expired/cancelled bookings, or 3+ ETA updates in
  10 min, then runs once nothing new happened for 60 s), and as a read-only hint for the agent
  (`scheduler.plan_hint(conn, shipment_id)`; the agent does not use it to book).
- **Approval:** it never books on its own. A worthwhile plan becomes one REPLAN_PROPOSAL card per facility. "Approve
  plan" (all lines or a chosen subset) commits in one transaction that re-checks each line's fingerprint and the hard
  rules; anything changed, or a plan older than 15 min, is refused and the card is refreshed.
- **Tests:** `cd backend && .venv/bin/python -m pytest -q -o addopts="" -s tests/test_scheduler.py` (prints the
  baseline / greedy / CP-SAT table).

## HTTP API

`GET /api/health`, `POST /api/auth/otp/request|verify`, `GET /api/auth/me`, `GET /api/auth/csrf`, `POST /api/auth/logout`,
`POST /api/agent/driver/message` (service key),
`GET /api/driver/state`, `POST /api/driver/message|action`, `GET /api/coord/board?sim=`, `GET /api/coord/cards`,
`POST /api/coord/cards/{id}/decide`, `GET /api/coord/log`, `POST /api/coord/sim/stampede|end`,
`GET /api/coord/sim/state`, `POST /api/coord/reset`, `POST /api/coord/schedule/propose`,
`GET /api/coord/schedule/latest`, `GET /api/events?sim=` (SSE).

## Auth hardening

- **Session cookie** `sh_session`: httpOnly, SameSite=Lax, 12 h, random token (only its sha256 is stored).
  `Secure` follows `SETUHAUL_COOKIE_SECURE` (`auto` = request is https, or `X-Forwarded-Proto: https` when
  `SETUHAUL_TRUST_PROXY=1`).
- **CSRF**: OTP verify also sets a readable `sh_csrf` cookie (SameSite=Strict; its sha256 is stored in
  `auth_sessions.csrf_hash`). Every POST/PUT/PATCH/DELETE from a signed-in session must send it back as
  `X-CSRF-Token`, else 403 "CSRF token missing or invalid. Reload the page." A present `Origin` header must be in
  `SETUHAUL_ALLOWED_ORIGINS`. `GET /api/auth/csrf` rotates the token. Exempt: OTP request/verify, GET/HEAD/OPTIONS,
  health, and the service route. The web client (`web/lib/api.ts`) does this and retries once after a CSRF 403.
- **Rate limits** (429 + `Retry-After`): driver message/action 20 per minute per driver, coordinator state-changing
  routes 60 per minute per staff member, OTP routes as before. The limiter is in-process, so it is per process: fine
  for the single engine service, but several workers would each keep their own counters and need a shared store.
- **AgentCore** calls `POST /api/agent/driver/message` with `X-Service-Key` (= `SETUHAUL_SERVICE_KEY`) and the
  driver's session token in the body. No cookies, no CSRF; the driver still comes only from the token.

## AgentCore

`backend/agentcore/` holds a Bedrock AgentCore Runtime entrypoint and Dockerfile. It forwards `{driver_token, text}`
to this service over HTTP so SQLite stays in one long-lived process. It is code-complete but not deployed or tested
against AWS here (no credentials). Details: `backend/agentcore/README.md`.

## Serverless demo on AWS

`backend/deploy/` runs the whole app in one AgentCore session behind a Lambda proxy, with the web app on Amplify.
Data is temporary. Steps and limits: `backend/deploy/README.md`.

## Layout

    backend/setuhaul/   clock, db, rules, engine, scheduler, llm, agent (orchestrator), sim, auth, server
    backend/setuhaul/agents/   assistant (the agent), extraction, reply_guard, decision, tools, gate, prompts
    backend/scripts/    latency.py (live per-turn model calls and seconds)
    backend/tests/      engine, race (integrity), agent evals, booking guarantee, live evals, server, scheduler
    backend/agentcore/  AgentCore entrypoint
    web/                Next.js app
    docs/               problem definition, decision register, client readout, failures log
