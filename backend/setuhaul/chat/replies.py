"""Replies: one builder per agent decision (BUILDERS) and one per ask field (ASK_BUILDERS). A builder only words
the outcome the decision already fixed: it writes the code draft (the minimal safe template), uses the agent's own
reply for the turn's main message when it passes the guard (reply_guard.check_reply; otherwise the draft goes out),
and updates the stage. It decides nothing and cannot book. Every other message of a turn is the template.

  decision          builder        what it says
  KEEP_CURRENT      keep           the current slot still fits the driver's arrival
  OFFER_OPTIONS     offer          the options from this turn's search (shown, never booked)
  ASK_DRIVER + ask  ask            ASK_BUILDERS[ask]: shipment, arrival, confirm_eta, repair_or_total, latest_finish,
                                   option_choice
  ANSWER_STATUS     status         the booking as the database holds it
  ESCALATED         handoff        the coordinator has the case (safety / no slot / generic wording)
  NO_ACTION         acknowledge    an acknowledgement fitted to the current stage
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable

from .. import clock, engine
from ..agents.assistant import TurnReport
from ..agents.decision import Verdict
from ..agents.extraction import TurnExtraction
from ..agents.reply_guard import check_reply
from ..engine import Constraints
from .state import (CANCELLED_TEXT, NO_SHIPMENT_TEXT, OWNED, SAFETY_TEXT, Conv, Turn, active_loads, add_msg,
                    booking_phrase, clear_offer, conv_facts, conv_load, facility_of, latest_finish, load_list_text,
                    offer_options, peek_facts, route_text, slot_text, span)
from .store import store
from .writes import exception_status, no_slot_text, record_eta


log = logging.getLogger("setuhaul.agent")


def reply_facts(conn: sqlite3.Connection, conv: Conv, turn: Turn, shp: dict[str, Any] | None,
                 extra: dict[str, Any] | None) -> dict[str, Any]:
    a = shp.get("appointment") if shp else None
    facts: dict[str, Any] = {
        "now": clock.hhmm(clock.now()), "stage": conv.stage,
        "shipment": ({"shipment_id": shp["shipment_id"], "order_reference": shp["order_reference"],
                      "route": route_text(conn, shp), "status": shp["current_status"],
                      "booking": f"{a['dock_code']} {slot_text(a)} ({a['status']})" if a else None}
                     if shp else None),
        # true only when code committed a booking in this turn: the one fact that lets a reply say "booked".
        # An existing booking does not count (failures-log F6): "D4 12:00 is booked" passed while D4 10:00 was held.
        "booking_committed": turn.booked,
    }
    if shp:
        facts["facility"], facts["city"] = facility_of(conn, shp["destination_facility_id"])
    facts.update(extra or {})
    return facts


def say(conn: sqlite3.Connection, conv: Conv, turn: Turn, situation: str, draft: str, *, kind: str = "text",
         payload: dict[str, Any] | None = None, extra: dict[str, Any] | None = None, fixed: bool = False,
         examples: frozenset[str] = frozenset()) -> str:
    """Store one agent message. The code draft is the text, unless the agent wrote a reply for this turn (turn.reply,
    used once, by the first non-fixed message) that passes the guard against this message's facts. fixed=True
    (safety, refusals, failures) sends the code text unchanged. `examples` are illustrative values in the draft
    (e.g. the 12:30 in "a time like 12:30") that the agent's reply may drop."""
    text = draft
    if not fixed and turn.reply is not None:
        candidate, turn.reply = turn.reply.strip(), None
        error = check_reply(candidate, reply_facts(conn, conv, turn, conv_load(conn, conv), extra), draft,
                            examples=examples) \
            if candidate else "the agent wrote no reply"
        if error is None:
            text = candidate
            turn.step("communicate", situation=situation, used="model", rejected=[])
        else:
            log.warning("agent reply rejected: %s", error)
            turn.step("communicate", situation=situation, used="template", rejected=[error], reply=candidate[:200])
    intent = situation.upper() if kind == "text" else None      # options / pick_load rows get theirs from the kind
    return add_msg(conn, turn, conv.thread_id, "AGENT", text, kind=kind, payload=payload, parsed_intent=intent)


def options_brief(options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"n": i + 1, "dock_code": o["dock_code"], "start_hhmm": o["start_hhmm"], "end_hhmm": o["end_hhmm"],
             "needs_approval": o.get("needs_approval", False)} for i, o in enumerate(options)]


def show_offer(conn: sqlite3.Connection, conv: Conv, turn: Turn, offer_id: str, options: list[dict[str, Any]],
                as_of: str, lead: str) -> None:
    say(conn, conv, turn, "offer", lead, kind="options",
         payload={"options": options, "offer_id": offer_id, "as_of_hhmm": clock.hhmm(as_of)},
         extra={"options": options_brief(options), "as_of": clock.hhmm(as_of),
                "note": "Options are not booked. The driver taps Book or confirms."})
    conv.stage = "OFFERED"
    conv.data["offer_id"] = offer_id
    store(conn).clear_confirmation(conv.thread_id)
    conv.data.pop("pending", None)
    conv.data["offers"] = conv.data.get("offers", 0) + 1
    exception_status(conn, conv, "SLOT_OPTIONS_SHARED")
    turn.step("offered", offer_id=offer_id, options=[f"{o['dock_code']} {o['start_hhmm']}" for o in options])


def eta_text(cons: Constraints) -> str:
    return clock.hhmm(cons.eta) + (" (your gate check-in)" if cons.source == "GATE_CHECKIN" else "")


def approx(cons: Constraints) -> str:
    return " I've allowed 30 extra minutes because the time is approximate." if cons.confidence == "LOW" else ""

# ------------------------------------------------------------------------------------------------
# Builders
# ------------------------------------------------------------------------------------------------

@dataclass
class ReplyCtx:
    conn: sqlite3.Connection
    conv: Conv
    turn: Turn
    x: TurnExtraction
    report: TurnReport
    verdict: Verdict
    notes: dict[str, Any]
    esc: dict[str, Any] | None
    last: dict[str, Any] | None          # the last search of the turn (the handoff wording uses it)


def keep(c: ReplyCtx) -> None:
    conn, conv, turn = c.conn, c.conv, c.turn
    shp = conv_load(conn, conv)
    assert shp is not None and c.verdict.fit is not None
    fit = c.verdict.fit
    cur = shp["appointment"]
    cons: Constraints = fit["cons"]
    if fit.get("origin") == "driver":
        record_eta(conn, conv, turn, shp, cons.eta, cons.confidence)
    held = f"{cur['dock_code']} {slot_text(cur)}"
    conv.stage = "PENDING_APPROVAL" if cur["status"] == "PENDING_CONFIRMATION" else "CONFIRMED"
    conv.data.pop("pending", None)
    clear_offer(conn, conv)
    say(conn, conv, turn, "keep_current",
        f"Thanks. With arrival at {eta_text(cons)}, your {held} slot still works, so you keep it.{approx(cons)}",
        extra={"arrival": clock.hhmm(cons.eta)})
    exception_status(conn, conv, "RESOLVED" if conv.stage == "CONFIRMED" else "WAITING_CONFIRMATION")
    turn.step("kept_current", slot_id=cur["slot_id"])


def offer(c: ReplyCtx) -> None:
    conn, conv, turn = c.conn, c.conv, c.turn
    shp = conv_load(conn, conv)
    last = c.verdict.search
    assert shp is not None and last is not None
    cons: Constraints = last["cons"]
    search = last["search"]
    f = conv_facts(conv, shp["shipment_id"])
    cur = shp.get("appointment")
    _, from_db = latest_finish(conn, conv, shp)
    if cur and not f.get("said_slot_lost"):
        lead = f"Your {cur['dock_code']} {cur['start_hhmm']} slot won't work with arrival at {eta_text(cons)}. "
    else:
        lead = f"Arrival at {eta_text(cons)}. "
    if from_db and cons.latest_finish is not None:
        lead += f"I've kept your finish-by time of {clock.hhmm(cons.latest_finish)}. "
    elif cons.latest_finish is not None:
        lead += f"Unloading finishes by {clock.hhmm(cons.latest_finish)}. "
    lead += approx(cons).strip() + (" " if approx(cons) else "")
    n = len(search["options"])
    lead += "This slot fits:" if n == 1 else f"These {n} slots fit:"
    show_offer(conn, conv, turn, last["offer_id"], search["options"], search["as_of"], lead.strip())


def ask(c: ReplyCtx) -> None:
    ask_field = c.report.ask
    assert ask_field is not None
    if ask_field != "shipment" and conv_load(c.conn, c.conv) is None:
        acknowledge(c)                       # nothing to ask about: the validator keeps this from happening
        return
    ASK_BUILDERS[ask_field](c)


def _asking(c: ReplyCtx) -> None:
    c.conv.data["clarifications"] = c.conv.data.get("clarifications", 0) + 1


def ask_shipment(c: ReplyCtx) -> None:
    conn, conv, turn = c.conn, c.conv, c.turn
    active = active_loads(conn, conv.driver_id)
    conv.stage = "CLARIFY_SHIPMENT"
    conv.data["pending"] = {"kind": "shipment"}
    _asking(c)
    say(conn, conv, turn, "ask_shipment", f"You have {len(active)} loads today. Which one is this about: "
                                          f"{load_list_text(conn, active)}?", kind="pick_load",
        extra={"own_loads": [{"shipment_id": s["shipment_id"], "order_reference": s["order_reference"],
                              "booking": (f"{s['appointment']['dock_code']} {s['appointment']['start_hhmm']}"
                                          if s.get("appointment") else None)} for s in active]})
    turn.step("ask", what="shipment")


def ask_option_choice(c: ReplyCtx) -> None:
    _asking(c)
    say(c.conn, c.conv, c.turn, "ask_option", "Which one? Tap Book on a slot above, or say the option number.")
    c.turn.step("ask", what="option_choice")


def _clarify(c: ReplyCtx, need: str, draft: str, extra: dict[str, Any],
             examples: frozenset[str] = frozenset()) -> None:
    say(c.conn, c.conv, c.turn, f"ask_{need}", draft, extra=extra, examples=examples)
    c.turn.step("ask", what=need)


def ask_arrival(c: ReplyCtx) -> None:
    conn, conv = c.conn, c.conv
    shp = conv_load(conn, conv)
    assert shp is not None
    fac, _ = facility_of(conn, shp["destination_facility_id"])
    _asking(c)
    clear_offer(conn, conv)
    conv.stage = "CLARIFY_DELAY"
    prefix = ""
    if c.notes.get("time_passed"):
        prefix = f"It's already {clock.hhmm(clock.now())}, so {c.notes['time_passed']} has passed. "
    elif c.notes.get("repair_only"):
        prefix = "Thanks. After the repair, "
    elif c.notes.get("eta_rejected"):
        prefix = "Okay. "
    question = f"when do you expect to reach {fac}?" if prefix.endswith(", ") else \
        f"When do you expect to reach {fac}?"
    conv.data["pending"] = {"kind": "arrival"}
    _clarify(c, "arrival", f"{prefix}{question} A time like 12:30 or a delay like \"1 hour late\" both work.", {},
             examples=frozenset({"12:30"}))


def ask_confirm_eta(c: ReplyCtx) -> None:
    conn, conv = c.conn, c.conv
    shp = conv_load(conn, conv)
    assert shp is not None
    fac, _ = facility_of(conn, shp["destination_facility_id"])
    p = conv.data.get("pending") or {}
    _asking(c)
    clear_offer(conn, conv)
    conv.stage = "CLARIFY_DELAY"
    hh = clock.hhmm(p["eta"])
    if p.get("how") == "late":
        draft = f"Just to check: {span(int(p['minutes']))} late means you reach {fac} at about {hh}. Is that right?"
    else:
        draft = f"Just to check: you'll reach {fac} at about {hh}. Is that right?"
    _clarify(c, "confirm_eta", draft, {"proposed_arrival": hh})


def ask_repair_or_total(c: ReplyCtx) -> None:
    conn, conv = c.conn, c.conv
    p = conv.data.get("pending") or {}
    _asking(c)
    clear_offer(conn, conv)
    conv.stage = "CLARIFY_DELAY"
    _clarify(c, "repair_or_total", f"Is {span(int(p['minutes']))} the repair or the total delay?",
             {"minutes": p["minutes"]})


def ask_latest_finish(c: ReplyCtx) -> None:
    conn, conv = c.conn, c.conv
    shp = conv_load(conn, conv)
    assert shp is not None
    f = conv_facts(conv, shp["shipment_id"])
    _asking(c)
    clear_offer(conn, conv)
    conv.stage = "CLARIFY_DELAY"
    cur = shp.get("appointment")
    eta = clock.hhmm(f["eta"]) if f.get("eta") else None
    lead = (f"Your {cur['dock_code']} {cur['start_hhmm']} slot won't work with arrival at {eta}. " if cur and eta
            else f"Got it, arrival at {eta}. " if eta else "")
    f["asked_finish"] = True
    f["said_slot_lost"] = bool(cur and eta)
    conv.data["pending"] = {"kind": "latest_finish"}
    _clarify(c, "latest_finish", lead + "Is there a time unloading must be finished by, for example for your next "
                                        "pickup?", {"arrival": eta})


ASK_BUILDERS: dict[str, Callable[[ReplyCtx], None]] = {
    "shipment": ask_shipment, "arrival": ask_arrival, "confirm_eta": ask_confirm_eta,
    "repair_or_total": ask_repair_or_total, "latest_finish": ask_latest_finish, "option_choice": ask_option_choice}


def status(c: ReplyCtx) -> None:
    say_status(c.conn, c.conv, c.turn, conv_load(c.conn, c.conv))


def say_status(conn: sqlite3.Connection, conv: Conv, turn: Turn, shp: dict[str, Any] | None) -> None:
    if shp is None:
        say(conn, conv, turn, "no_shipment", NO_SHIPMENT_TEXT)
        return
    if conv.data.get("cancelled"):
        say(conn, conv, turn, "cancelled", CANCELLED_TEXT)
        return
    text = f"{shp['shipment_id']}: {booking_phrase(shp)}."
    f = peek_facts(conv, shp["shipment_id"])
    if f.get("eta"):
        text += f" I have your arrival as {clock.hhmm(f['eta'])}."
    if conv.stage == "OFFERED":
        text += " The options above are still open."
    elif conv.stage in OWNED:
        text += " The coordinator has your case and will reply here."
    say(conn, conv, turn, "status", text)


def handoff(c: ReplyCtx) -> None:
    conn, conv, turn, esc, last = c.conn, c.conv, c.turn, c.esc, c.last
    assert esc is not None
    shp = conv_load(conn, conv)
    _, city = facility_of(conn, shp["destination_facility_id"] if shp else "FAC-JAI-01")
    if esc["kind"] == "SAFETY":
        conv.stage = "ESCALATED"
        say(conn, conv, turn, "safety", SAFETY_TEXT, fixed=True)
    elif esc["kind"] == "NO_FEASIBLE_SLOT" and shp is not None:
        conv.stage = "ESCALATED"
        cons = last["cons"] if last else engine.default_constraints(conn, shp)
        search = last["search"] if last else engine.search_options(conn, shp["shipment_id"], cons)
        say(conn, conv, turn, "escalated_no_slot", no_slot_text(conn, shp, cons, search),
            extra={"slip_no": esc["slip_no"]})
    else:
        conv.stage = "WITH_COORDINATOR"
        tail = {"PENALTY_OR_COMPENSATION": " I can't answer questions about charges or compensation, so the "
                                           "coordinator will.",
                "CONTRADICTORY_DATA": " Our records don't match what you told me yet, so they'll check it with you.",
                }.get(esc.get("reason_code") or "", "")
        if c.x.intent == "CANCEL":
            tail = " I haven't cancelled anything; they'll confirm with you."
        say(conn, conv, turn, "handoff", f"I've passed this to the {city} coordinator with your details. "
                                         f"They'll reply here.{tail}", extra={"slip_no": esc["slip_no"]})


def acknowledge(c: ReplyCtx) -> None:
    """NO_ACTION: nothing changed and nothing must be asked. Words an acknowledgement for the current stage."""
    conn, conv, turn, x, notes = c.conn, c.conv, c.turn, c.x, c.notes
    shp = conv_load(conn, conv)
    cancelled = bool(conv.data.get("cancelled"))
    if shp is None:
        conv.stage = "NO_SHIPMENT"
        say(conn, conv, turn, "no_shipment", CANCELLED_TEXT if cancelled else NO_SHIPMENT_TEXT)
    elif conv.stage == "NO_SHIPMENT":
        say(conn, conv, turn, "cancelled" if cancelled else "no_shipment",
            CANCELLED_TEXT if cancelled else NO_SHIPMENT_TEXT)
    elif conv.stage in OWNED:
        if notes.get("eta_updated_for_coordinator"):
            draft = (f"Thanks, I've updated your arrival to {notes['eta_updated_for_coordinator']} for the "
                     f"coordinator. They'll reply here.")
        else:
            if turn.driver_msg_id:
                store(conn).update_message(conv.thread_id, turn.driver_msg_id, requires_review=True)
            draft = "The coordinator has your message and will reply here."
        say(conn, conv, turn, "with_coordinator", draft)
    elif conv.stage == "OFFERED":
        if notes.get("confirmation_expired"):
            draft = ("That confirmation timed out after 5 minutes, so I didn't book anything. Tap Book on a slot "
                     "above, or tell me the option again.")
        elif x.intent == "BOOK":
            draft = "Which one? Tap Book on a slot above, or say the option number."
        elif x.intent == "DENY":
            draft = "Okay. If none of these work, tap Talk to coordinator, or tell me a different arrival time."
        else:
            draft = "Tap Book on the slot you want, or tell me if your arrival time changes."
        # The offer is still on screen, so a question about it ("compare 1 and 2") may name what it shows.
        facts = peek_facts(conv, shp["shipment_id"])
        finish_by, _ = latest_finish(conn, conv, shp)
        say(conn, conv, turn, "offer_open", draft,
            extra={"options": options_brief(offer_options(conn, conv)),
                   "arrival": clock.hhmm(facts["eta"]) if facts.get("eta") else None,
                   "finish_by": clock.hhmm(finish_by) if finish_by not in (None, "none") else None})
    elif x.intent == "ON_TIME":
        phrase = booking_phrase(shp)
        say(conn, conv, turn, "on_time", f"Thanks. {phrase[0].upper()}{phrase[1:]}.")
    else:
        say(conn, conv, turn, "generic", "Tell me your new arrival time (for example \"reaching 12:30\") or say "
                                         "\"show me slots\", and I'll check the dock schedule.",
            examples=frozenset({"12:30"}))


BUILDERS: dict[str, Callable[[ReplyCtx], None]] = {
    "KEEP_CURRENT": keep, "OFFER_OPTIONS": offer, "ASK_DRIVER": ask,
    "ANSWER_STATUS": status, "ESCALATED": handoff, "NO_ACTION": acknowledge}
