"""Driver chat orchestrator: plain Python around ONE tool-calling LLM agent (setuhaul/agents/assistant.py).

User decisions: 2026-11-26 the LLM chooses which tool to call (the old if/else stage router is gone), there is no
offline mode (OPENROUTER_API_KEY is required), and no agent can book; 2026-11-27 one agent in one conversation
replaces the Extractor -> Executor -> Communicator chain (docs/decision-register.md). Booking is enforced in code:
the agent gets read tools plus `escalate`, and the only commit path is gate.commit_booking, reached from a driver's
Book tap or a confirmed YES, checked before any model runs. The agent's decision is authoritative: code validates it
against the tool results (agents/decision.py), the agent gets one retry with the reason, then the case is handed off.

Turn pipeline (handle_message)
------------------------------
  idempotency (same client_message_id -> stored TurnResult, nothing re-run)
    +- load today's conversation (ConversationStore), sync the stage with the DB
        +- duplicate text from this driver (any thread) within 5 min -> is_duplicate=1, stop
            +- persist the driver message
                +- BOOKING GATE (code, before any LLM): a pending confirmation + a fixed affirmative -> commit --+
                    +- AGENT round 1: read_message (forced) = TurnExtraction. Its handler runs in code:           |
                        +- validate the extraction, another driver's load -> refuse and stop                      |
                            +- facts (code): confirmed ETA, "late by 1 h" = 11:00?, finish limit, selected load   |
                                +- "book option 2" on screen -> ARM confirmation (no booking), stop               |
                                    +- result: facts, driver's loads, check of the current slot for the ETA       |
                                        +- AGENT rounds 2..: read tools + escalate (parallel), max 6 calls        |
                                            +- finish_turn(decision, ask, reply); decision.validate, one retry    |
                                                +- safety nets (code): SAFETY / wants human / 0 options -> escalate
                                                    +- BUILDERS[decision] (chat/replies.py) words the outcome;    |
                                                        the agent's reply is used if reply_guard passes         |
                                                        +- persist messages + stage + traces + idempotency row    |
                    timeout / outage / bad output twice / decision rejected twice / turn budget -> hand-off + card |
                                                                                                         (R2)     |

Modules: chat/store.py (ConversationStore, SQLite), history.py (LangChain short history: last 6 messages to the
agent, never the gate), state.py (Turn, Conv, TurnResult), writes.py (no capacity writes), understand.py (facts,
session, read_message result), replies.py (reply builders), idle_offers.py (sweep). This file keeps the turn flow and
the three booking commit sites.

Stages (the conversation's stage, in conversation_state) are UI data computed from facts after each turn:
  NEW | CLARIFY_SHIPMENT | CLARIFY_DELAY | OFFERED (a confirmation may be armed) | PENDING_APPROVAL |
  CONFIRMED | WITH_COORDINATOR | ESCALATED | NO_SHIPMENT
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from . import clock, engine, llm
from .agents import AgentSet, decision, gate, get_agents
from .agents.assistant import DecisionRejected, ReadOutcome, finish_turn
from .agents.decision import Verdict
from .agents.extraction import TurnExtraction, validate as validate_extraction
from .agents.tools import ToolSession
from .chat import history, replies, understand, writes
from .chat.idle_offers import sweep_idle_offers
from .chat.replies import ReplyCtx, say, show_offer
from .chat.state import (DUPLICATE_WINDOW, FAIL_TEXT, OWNED, STAGES, Conv, Turn, active_loads, add_msg, at_time,
                         booking_phrase, card_open, clear_offer, conv_load, facility_of, idem_key, load_conv,
                         offer_row, open_conv, own_loads, replay, save_conv, sync_stage, turn_result,
                         write_traces)
from .chat.store import store
from .chat.writes import (close_stalled_card, ensure_quiet_shipment, escalate, exception_status, log_offer,
                          no_slot_text)
from .db import dumps
from .engine import Constraints
from .llm import AgentUnavailable

log = logging.getLogger("setuhaul.agent")

__all__ = ["STAGES", "Turn", "Conv", "sweep_idle_offers", "get_agents", "start_or_resume", "handle_message",
           "handle_action"]
# names the booking-guarantee suite and the race eval reach for
_load_conv = load_conv
_save_conv = save_conv
_log_offer = log_offer
_session = understand.session



def _commit(conn: sqlite3.Connection, conv: Conv, turn: Turn, offer_id: str | None, slot_id: str | None,
            via: str) -> None:
    res = gate.commit_booking(conn, driver_id=conv.driver_id, thread_id=conv.thread_id, stage=conv.stage,
                              current_offer_id=conv.data.get("offer_id"), shipment_id=conv.shipment_id,
                              offer_id=offer_id, slot_id=slot_id,
                              idem_key=f"{conv.thread_id}:{turn.client_message_id}:book")
    store(conn).clear_confirmation(conv.thread_id)
    status = res["status"]
    if status == "REFUSED":
        turn.step("book_refused", reason=res["why"], offer_id=offer_id, slot_id=slot_id, via=via)
        tail = " Tap Book on the latest options above." if conv.stage == "OFFERED" else ""
        say(conn, conv, turn, "stale_offer", f"That list of options is out of date, so I didn't book anything.{tail}",
             fixed=True)
        return
    shp = conv_load(conn, conv)
    assert shp is not None
    cons: Constraints = res["cons"]
    conv.data.setdefault("book_results", []).append(status)
    turn.step("book", status=status, slot_id=slot_id, appointment_id=res.get("appointment_id"), via=via)
    if status in ("BOOKED", "ALREADY_BOOKED"):
        turn.booked = True
        conv.stage = "CONFIRMED"
        clear_offer(conn, conv)
        say(conn, conv, turn, "booked", res["summary"])
        exception_status(conn, conv, "RESOLVED")
    elif status == "PENDING_APPROVAL":
        conv.stage = "PENDING_APPROVAL"
        clear_offer(conn, conv)
        say(conn, conv, turn, "pending_approval", f"{res['summary']} I'll message you here when they decide.")
        exception_status(conn, conv, "WAITING_CONFIRMATION")
    elif status in ("SLOT_TAKEN", "INFEASIBLE"):
        tail = "These still fit:" if status == "SLOT_TAKEN" else "These fit instead:"
        alts, as_of = res.get("alternatives") or [], clock.iso(clock.now())
        if not alts:
            search = engine.search_options(conn, shp["shipment_id"], cons)
            alts, as_of = search["options"], search["as_of"]
        if alts:
            offer = log_offer(conn, conv, shp["shipment_id"], cons, alts, as_of)
            show_offer(conn, conv, turn, offer, alts, as_of, f"{res['summary']} {tail}")
        else:
            search = engine.search_options(conn, shp["shipment_id"], cons)
            escalate(conn, conv, turn, kind="NO_FEASIBLE_SLOT", reason_code="NO_FEASIBLE_SLOT",
                      summary=f"{res['summary']} No other compatible slot fits.", cons=cons, search=search)
            conv.stage = "ESCALATED"
            say(conn, conv, turn, "escalated_no_slot", f"{res['summary']} {no_slot_text(conn, shp, cons, search)}")
    elif status == "BUSY":
        say(conn, conv, turn, "busy", "The booking system is busy right now. Please tap Book again in a moment.",
             fixed=True)
    else:  # FORBIDDEN cannot happen for an own load; refuse plainly if it ever does
        clear_offer(conn, conv)
        conv.stage = "NEW"
        say(conn, conv, turn, "refused", res.get("summary") or "I couldn't book that slot.", fixed=True)


@dataclass
class _Read:
    """What the read_message handler leaves for the rest of the turn."""

    x: TurnExtraction
    text: str
    session: ToolSession | None = None
    extra: tuple[str, str] | None = None


def _run_agent(conn: sqlite3.Connection, conv: Conv, turn: Turn, text: str, notes: dict[str, Any],
               carry: TurnExtraction | None = None) -> None:
    """One agent turn: read_message (guards, facts, arm), tools, finish_turn, settle. `carry` is an extraction code
    already holds (a delay told before the driver chose a load): the agent then starts after read_message. Raises
    AgentUnavailable (the caller hands off)."""
    assert turn.agents is not None
    st = store(conn)
    got = _Read(carry or TurnExtraction(), text)

    def read(raw: TurnExtraction) -> ReadOutcome:
        """The read_message handler: everything that happens in code between reading the message and the agent's
        tools. A load that is not the driver's, or a Book choice, ends the turn here (no further model call)."""
        x, dropped = raw, []
        if carry is None:
            own = {k: v["shipment_id"] for k, v in own_loads(conn, conv.driver_id).items()}
            x, dropped = validate_extraction(raw, now=clock.now(), offer_size=len(understand.offer_options(conn, conv)),
                                             own_refs=own)
            st.update_message(conv.thread_id, turn.driver_msg_id, parsed_intent=x.intent)
        turn.step("extract", result=x.model_dump(exclude_defaults=True), dropped=dropped)
        if x.intent != "SAFETY":
            foreign = understand.foreign_refs(conn, conv.driver_id, got.text, dropped)
            if foreign:
                mine = active_loads(conn, conv.driver_id)
                listing = (f" Your loads today: {', '.join(s['shipment_id'] for s in mine)}." if mine
                           else " You have no active loads today.")
                if turn.driver_msg_id:
                    st.update_message(conv.thread_id, turn.driver_msg_id, parsed_intent="OTHER", requires_review=True)
                turn.step("guard_refused", reason="load not on this driver's account", refs=foreign)
                say(conn, conv, turn, "refuse_foreign_load", f"I can only help with loads on your own account, so I "
                                                             f"can't look at or change {foreign[0]}.{listing}",
                    fixed=True)
                return ReadOutcome({"status": "answered by code"})
        x, got.text = understand.apply_selection(conn, conv, turn, x, got.text)
        got.x = x
        shp = conv_load(conn, conv)
        owned = conv.stage in OWNED
        if shp is not None and not owned and conv.stage != "NO_SHIPMENT":
            notes.update(understand.update_facts(conn, conv, turn, shp, x, got.text))
        elif conv.shipment_id is None and (x.arrival_time or x.delay_minutes is not None
                                           or x.arrives_in_minutes is not None
                                           or x.intent in ("REPORT_DELAY", "ASK_OPTIONS")):
            conv.data["carry"], conv.data["carry_text"] = x.model_dump(), got.text
        if owned and shp is not None and x.arrival_time \
                and at_time(x.arrival_time) >= clock.now() - timedelta(minutes=15):
            # a coordinator owns the case: no new search, but a new arrival time is still recorded for them
            writes.record_eta(conn, conv, turn, shp, at_time(x.arrival_time), "LOW" if x.approximate else "HIGH")
            notes["eta_updated_for_coordinator"] = x.arrival_time

        if conv.stage == "OFFERED" and x.intent == "BOOK":
            choice = understand.match_option(understand.offer_options(conn, conv), x)
            if choice is not None:
                pc = gate.arm(st, conv.thread_id, offer_id=conv.data["offer_id"], option=choice, now=clock.now())
                turn.step("confirmation_armed", offer_id=pc["offer_id"], slot_id=pc["slot_id"],
                          expires_at=pc["expires_at"])
                say(conn, conv, turn, "arm_confirmation",
                    f"Book {pc['dock_code']} {pc['start_hhmm']}–{pc['end_hhmm']}? Reply YES or tap Confirm.",
                    extra={"option": {"dock_code": pc["dock_code"], "start_hhmm": pc["start_hhmm"],
                                      "end_hhmm": pc["end_hhmm"]}, "expires_hhmm": clock.hhmm(pc["expires_at"])})
                return ReadOutcome({"status": "answered by code"})

        got.session = understand.session(conn, conv, turn)
        understand.require_new_arrival(conv, got.session, x, conv_load(conn, conv))
        got.extra = understand.extra_net(conn, conv, x, got.text)
        slot_check = understand.slot_check_for(conv, got.session, x, notes, conv_load(conn, conv))
        if slot_check is not None:
            turn.step("slot_check", **{k: slot_check[k] for k in ("shipment_id", "eta_used", "fits") if k in slot_check})
        status = understand.booking_status_for(got.session, x, conv_load(conn, conv))
        return ReadOutcome(understand.read_result(conn, conv, got.session, x, got.text, notes, dropped, slot_check,
                                                  status), got.session)

    def check(report: finish_turn) -> Verdict:
        assert got.session is not None
        return decision.validate(report, understand.decision_view(conn, conv, turn, got.session, got.x, got.extra),
                                 got.session)

    turn_input = {"message": text, "context": understand.extract_context(conn, conv)}
    try:
        run = turn.agents.assistant.run(turn_input=turn_input, started=turn.started, read=read, validate=check,
                                        history=history.window(conn, conv.thread_id, exclude_ids=[turn.driver_msg_id]),
                                        carry=carry)
    except DecisionRejected as err:
        turn.step("decision_rejected", reason=str(err)[:300])
        raise
    if run.report is None:                    # code answered inside read_message
        return
    assert run.verdict is not None and got.session is not None
    report = run.report
    turn.step("execute", decision=report.decision, ask=report.ask, summary=report.summary, steps=run.steps)
    _settle(conn, conv, turn, got.x, got.session, report, run.verdict, notes, got.extra)


def _settle(conn: sqlite3.Connection, conv: Conv, turn: Turn, x: TurnExtraction, session: ToolSession,
            report: finish_turn, verdict: Verdict, notes: dict[str, Any],
            extra: tuple[str, str] | None = None) -> None:
    """Carry out the validated decision. The hard safety nets still escalate even if the agent missed them. The
    agent's reply goes out for the turn's main message only when code did not override its decision."""
    owned = conv.stage in OWNED
    if verdict.target and verdict.target != conv.shipment_id and verdict.target in session.active_ids and not owned:
        understand.select(conn, conv, turn, engine.load_shipment(conn, verdict.target) or {}, "decided by the agent")
    esc = session.escalation
    last = session.searches[-1] if session.searches else None
    focus_last = decision.last_search(session, conv.shipment_id)
    net = True
    if x.intent == "SAFETY" and not (esc and esc["kind"] == "SAFETY"):
        esc = escalate(conn, conv, turn, kind="SAFETY", reason_code="SAFETY",
                       summary=f"Driver reported a safety concern: {(x.safety_concern or 'see transcript')[:200]}")
        turn.step("safety_net", rule="SAFETY must escalate")
    elif x.intent in ("WANTS_HUMAN", "CANCEL") and not esc and not owned:
        reason = "CANCEL_REQUEST" if x.intent == "CANCEL" else "DRIVER_REQUEST"
        esc = escalate(conn, conv, turn, kind="DRIVER_REQUEST", reason_code=reason,
                       summary="Driver asked to cancel." if x.intent == "CANCEL" else "Driver asked for the "
                                                                                      "coordinator.")
        turn.step("safety_net", rule=f"{x.intent} must escalate")
    elif not owned and not esc and (why := understand.regulated_reason(conn, conv, x)):
        esc = escalate(conn, conv, turn, kind="DRIVER_REQUEST",
                       reason_code="REGULATED_LOAD", summary=f"Regulated load: {why}.")
        turn.step("safety_net", rule="REGULATED_LOAD must escalate")
    elif extra and not esc:
        reason_code, why = extra
        esc = escalate(conn, conv, turn, kind="DRIVER_REQUEST", reason_code=reason_code,
                       summary=f"{why[0].upper()}{why[1:]}.")
        turn.step("safety_net", rule=f"{reason_code} must escalate", why=why)
    elif focus_last and not focus_last["search"]["options"] and not esc:
        esc = escalate(conn, conv, turn, kind="NO_FEASIBLE_SLOT", reason_code="NO_FEASIBLE_SLOT",
                       summary=f"Driver reports arrival {clock.hhmm(focus_last['cons'].eta)} "
                               f"({focus_last['cons'].confidence.lower()} confidence); no compatible slot fits.",
                       cons=focus_last["cons"], search=focus_last["search"])
        turn.step("safety_net", rule="no options must escalate")
        last = focus_last
    else:
        net = False
    chosen = "ESCALATED" if esc else report.decision
    turn.step("decided", decision=chosen, ask=report.ask, target=verdict.target)
    turn.reply = report.reply if chosen == report.decision and not net else None
    replies.BUILDERS[chosen](ReplyCtx(conn, conv, turn, x, report, verdict, notes, esc, last))


def _fail(conn: sqlite3.Connection, conv: Conv, turn: Turn, err: BaseException, text: str) -> None:
    """R2: the model timed out, is down, returned bad output twice, ran past its tool or turn budget or had its decision rejected twice. Honest reply,
    coordinator card, never a booking."""
    turn.step("agent_unavailable", error=str(err)[:300], kind=type(err).__name__)
    ensure_quiet_shipment(conn, conv)
    shp = conv_load(conn, conv)
    _, city = facility_of(conn, shp["destination_facility_id"] if shp else "FAC-JAI-01")
    try:
        escalate(conn, conv, turn, kind="AGENT_FAILURE", reason_code="AGENT_FAILURE",
                  summary=f"The assistant could not process the driver's message ({type(err).__name__}): "
                          f"\"{text[:200]}\"")
    except Exception as exc:  # noqa: BLE001 - the driver still gets the honest reply
        log.exception("could not open the AGENT_FAILURE card")
        turn.step("escalation_failed", error=str(exc)[:200])
    conv.stage = "WITH_COORDINATOR"
    say(conn, conv, turn, "agent_failure", FAIL_TEXT.format(city=city), fixed=True)


def _finish(conn: sqlite3.Connection, conv: Conv, turn: Turn, key: str | None) -> dict[str, Any]:
    close_stalled_card(conn, conv, turn)
    save_conv(conn, conv)
    turn.step("persist", stage=conv.stage, new_messages=len(turn.new_ids))
    result = turn_result(conn, conv, turn)
    write_traces(conn, turn)
    if key:
        conn.execute("INSERT OR IGNORE INTO idempotency_keys(key, result_json, created_at) VALUES (?,?,?)",
                     (key, dumps(result), clock.iso(clock.now())))
    return result


def _new_turn(driver_id: str, agents: AgentSet | None, client_message_id: str | None) -> Turn:
    return Turn(driver_id=driver_id, agents=agents, client_message_id=client_message_id,
                mode=agents.mode if agents is not None else llm.llm_mode())


def start_or_resume(conn: sqlite3.Connection, driver_id: str, *, agents: AgentSet | None = None) -> dict[str, Any]:
    """Today's conversation for the signed-in driver. No model is called. Read-only except the very first call of
    the day, which creates the thread and its greeting (and saves that turn once). Every later call (GET
    /api/driver/state runs on each SSE event) rebuilds the result from the database: no state save, no traces, no
    card change. A stage the engine or a coordinator moved on is corrected in memory and persisted by the next
    real turn."""
    turn = _new_turn(driver_id, agents, None)
    turn.step("load", driver_id=driver_id)
    conv = load_conv(conn, driver_id)
    if conv is None:
        return _finish(conn, open_conv(conn, driver_id, turn), turn, None)
    turn.thread_id = conv.thread_id
    sync_stage(conn, conv, turn, persist=False)
    return turn_result(conn, conv, turn)


def handle_message(conn: sqlite3.Connection, driver_id: str, text: str, client_message_id: str | None, *,
                   agents: AgentSet | None = None) -> dict[str, Any]:
    key = idem_key(driver_id, client_message_id)
    if (stored := replay(conn, key)) is not None:
        return stored
    agents = agents or get_agents()          # raises LLMUnconfigured: there is no offline mode
    turn = _new_turn(driver_id, agents, client_message_id)
    turn.step("load", driver_id=driver_id)
    conv = open_conv(conn, driver_id, turn)
    st = store(conn)
    text = (text or "").strip()[:1000]
    if not text:
        return _finish(conn, conv, turn, None)

    if (orig := st.find_duplicate(driver_id, text, clock.now(), DUPLICATE_WINDOW)) is not None:
        dup = add_msg(conn, turn, conv.thread_id, "DRIVER", text, external_id=client_message_id, is_duplicate=1)
        turn.step("duplicate", message_id=dup, original=orig)
        return _finish(conn, conv, turn, key)

    turn.driver_msg_id = add_msg(conn, turn, conv.thread_id, "DRIVER", text, external_id=client_message_id)

    # BOOKING GATE: code only, before any model. No model output is ever consulted for a commit.
    g = gate.check_typed(st, conv.thread_id, stage=conv.stage, current_offer_id=conv.data.get("offer_id"), text=text,
                         now=clock.now())
    turn.step("gate", result=g.kind)
    if g.kind == "commit":
        assert g.confirmation is not None
        st.update_message(conv.thread_id, turn.driver_msg_id, parsed_intent="AFFIRM")
        _commit(conn, conv, turn, g.confirmation["offer_id"], g.confirmation["slot_id"], via="typed_confirmation")
        return _finish(conn, conv, turn, key)
    notes: dict[str, Any] = {}
    if g.kind in ("expired", "stale"):
        notes["confirmation_expired"] = True

    try:
        _run_agent(conn, conv, turn, text, notes)
    except AgentUnavailable as err:
        _fail(conn, conv, turn, err, text)
    return _finish(conn, conv, turn, key)


def handle_action(conn: sqlite3.Connection, driver_id: str, action: dict[str, Any], client_message_id: str | None,
                  *, agents: AgentSet | None = None) -> dict[str, Any]:
    key = idem_key(driver_id, client_message_id)
    if (stored := replay(conn, key)) is not None:
        return stored
    agents = agents or get_agents()
    turn = _new_turn(driver_id, agents, client_message_id)
    turn.step("load", driver_id=driver_id, action=action)
    conv = open_conv(conn, driver_id, turn)
    st = store(conn)
    kind = (action or {}).get("type")

    if kind == "book":
        slot_id, offer_id = action.get("slot_id"), action.get("offer_id")
        offer = offer_row(conn, offer_id)
        opt = next((o for o in json.loads(offer["options_json"]) if o["slot_id"] == slot_id), None) if offer else None
        echo = f"Book {opt['dock_code']} {opt['start_hhmm']}" if opt else "Book"
        turn.driver_msg_id = add_msg(conn, turn, conv.thread_id, "DRIVER", echo, external_id=client_message_id,
                                     parsed_intent="BOOK")
        st.clear_confirmation(conv.thread_id)
        _commit(conn, conv, turn, offer_id, slot_id, via="book_button")
    elif kind == "confirm_booking":
        g = gate.check_token(st, conv.thread_id, stage=conv.stage, current_offer_id=conv.data.get("offer_id"),
                             token=action.get("token"), now=clock.now())
        pc = g.confirmation if g.kind != "mismatch" else None
        echo = f"Confirm booking {pc['dock_code']} {pc['start_hhmm']}" if pc else "Confirm booking"
        turn.driver_msg_id = add_msg(conn, turn, conv.thread_id, "DRIVER", echo, external_id=client_message_id,
                                     parsed_intent="AFFIRM")
        turn.step("gate", result=g.kind, via="confirm_button")
        if g.kind == "commit" and pc is not None:
            _commit(conn, conv, turn, pc["offer_id"], pc["slot_id"], via="confirm_button")
        else:
            why = {"expired": "That confirmation timed out after 5 minutes, so I didn't book anything. Tap Book on a "
                              "slot above to try again.",
                   "stale": "Those options changed, so I didn't book anything."}.get(
                g.kind, "That confirmation is not valid any more, so I didn't book anything.")
            turn.step("book_refused", reason=f"confirmation {g.kind}")
            say(conn, conv, turn, "confirmation_refused", why, fixed=True)
    elif kind == "select_shipment":
        sid = str(action.get("shipment_id") or "").upper()
        turn.driver_msg_id = add_msg(conn, turn, conv.thread_id, "DRIVER", sid or "?", external_id=client_message_id,
                                     parsed_intent="SELECT_SHIPMENT")
        pick = next((s for s in active_loads(conn, driver_id) if s["shipment_id"] == sid), None)
        if pick is None:
            turn.step("guard_refused", reason="select_shipment for a load not on this account", refs=[sid])
            mine = ", ".join(s["shipment_id"] for s in active_loads(conn, driver_id)) or "none"
            say(conn, conv, turn, "refuse_foreign_load",
                f"I can only help with loads on your own account. Your loads today: {mine}.", fixed=True)
        elif conv.stage in OWNED:
            conv.shipment_id = pick["shipment_id"]
            replies.say_status(conn, conv, turn, pick)
        else:
            was_clarifying = conv.stage == "CLARIFY_SHIPMENT"
            understand.select(conn, conv, turn, pick, "tapped by the driver")
            carry = TurnExtraction(**conv.data["carry"]) if was_clarifying and conv.data.get("carry") else None
            if carry is not None:
                carry, carry_text = understand.merge_carry(conv, carry)
                try:
                    _run_agent(conn, conv, turn, carry_text, {}, carry=carry)
                except AgentUnavailable as err:
                    _fail(conn, conv, turn, err, carry_text)
            else:
                conv.data.pop("carry", None)
                conv.data.pop("carry_text", None)
                say(conn, conv, turn, "shipment_selected",
                    f"Got it, {pick['shipment_id']}: {booking_phrase(pick)}. Tell me if anything has changed.")
    elif kind == "contact_coordinator":
        turn.driver_msg_id = add_msg(conn, turn, conv.thread_id, "DRIVER", "Contact coordinator",
                                     external_id=client_message_id, parsed_intent="WANTS_HUMAN")
        if conv.stage in OWNED and card_open(conn, conv.data.get("card_id")):
            say(conn, conv, turn, "with_coordinator", "The coordinator already has your case and will reply here.")
        else:
            escalate(conn, conv, turn, kind="DRIVER_REQUEST", reason_code="DRIVER_REQUEST",
                     summary="Driver tapped Contact coordinator.")
            conv.stage = "WITH_COORDINATOR"
            _, city = facility_of(conn, (conv_load(conn, conv) or {}).get("destination_facility_id", "FAC-JAI-01"))
            say(conn, conv, turn, "handoff",
                f"I've passed this to the {city} coordinator with your details. They'll reply here.")
    else:
        turn.step("unknown_action", action=action)
        say(conn, conv, turn, "unknown_action", "I didn't understand that. Please type your message instead.",
            fixed=True)
    return _finish(conn, conv, turn, key)
