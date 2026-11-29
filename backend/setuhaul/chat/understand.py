"""Understanding the turn in code: what the agent's read_message means for this conversation (load selection, carried
delay, facts and the question that was asked), the validated limits the agent's tools accept, the tool session, the
read_message result the agent gets back, and the view the decision validator checks against. All time arithmetic
happens here."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from .. import clock, engine
from ..agents.decision import DecisionView
from ..agents.extraction import TurnExtraction
from ..agents.tools import ToolError, ToolSession, build_tools
from ..db import row
from ..engine import Constraints
from ..rules import regulated_match
from .replies import options_brief
from .state import (OWNED, Conv, Turn, active_loads, at_time, clear_offer, conv_facts, conv_load, offer_options,
                    on_the_road, own_loads, peek_facts, latest_finish, route_text, slot_text)
from .writes import CARD_KIND, escalate, log_offer, record_eta


def extract_context(conn: sqlite3.Connection, conv: Conv) -> dict[str, Any]:
    return {"now": clock.hhmm(clock.now()), "stage": conv.stage, "waiting_for": conv.pending,
            "options_on_screen": options_brief(offer_options(conn, conv)),
            "own_loads": [{"shipment_id": s["shipment_id"], "order_reference": s["order_reference"],
                           "status": s["current_status"]} for s in active_loads(conn, conv.driver_id)]}


_REF = re.compile(r"\b(SHP\s?-?\d{3,}|ORD-?\d{6}-?\d{3})\b", re.I)


def foreign_refs(conn: sqlite3.Connection, driver_id: str, text: str, dropped: list[dict]) -> list[str]:
    """Load ids / order references in the text that are not on this driver's account (M1). Pattern matching on
    ids is a guard, not language understanding: it catches what the model might pass over."""
    found = [re.sub(r"[\s-]", "", m.group(1).upper()) for m in _REF.finditer(text)]
    found = [f"ORD-{r[3:9]}-{r[9:]}" if r.startswith("ORD") else r for r in found]
    found += [str(d["value"]).upper() for d in dropped if d["field"] == "shipment_reference"]
    own = own_loads(conn, driver_id)
    return list(dict.fromkeys(r for r in found if r not in own))


def select(conn: sqlite3.Connection, conv: Conv, turn: Turn, shp: dict[str, Any], why: str) -> None:
    if conv.shipment_id != shp["shipment_id"]:
        conv.shipment_id = shp["shipment_id"]
        clear_offer(conn, conv)
        conv.data.pop("pending", None)
        if conv.stage in ("OFFERED", "CLARIFY_DELAY", "CLARIFY_SHIPMENT"):
            conv.stage = "CONFIRMED" if shp.get("appointment") else "NEW"
    elif conv.stage == "CLARIFY_SHIPMENT":
        conv.stage = "CONFIRMED" if shp.get("appointment") else "NEW"
        conv.data.pop("pending", None)
    turn.step("shipment_selected", shipment_id=shp["shipment_id"], why=why)


def merge_carry(conv: Conv, x: TurnExtraction) -> tuple[TurnExtraction, str]:
    """A delay told before the driver said which load ("late by 45 minutes" then "SHP1020") is applied now."""
    carry, carry_text = conv.data.pop("carry", None), conv.data.pop("carry_text", "")
    if not carry:
        return x, ""
    merged = dict(carry)
    for k, v in x.model_dump(exclude_defaults=True).items():
        if k not in ("intent", "shipment_reference", "shipment_index", "language"):
            merged[k] = v
    if x.intent not in ("SELECT_SHIPMENT", "OTHER", "AFFIRM"):
        merged["intent"] = x.intent
    return TurnExtraction(**merged), carry_text


def apply_selection(conn: sqlite3.Connection, conv: Conv, turn: Turn, x: TurnExtraction,
                     text: str) -> tuple[TurnExtraction, str]:
    """A validated own-load reference (or 'the first one' when asked) selects / switches the load. Code, not LLM."""
    if conv.stage in OWNED:
        return x, text
    active = active_loads(conn, conv.driver_id)
    pick = None
    if x.shipment_reference:
        pick = next((s for s in active if s["shipment_id"] == x.shipment_reference), None)
    elif conv.stage == "CLARIFY_SHIPMENT" and x.shipment_index and 1 <= x.shipment_index <= len(active):
        pick = active[x.shipment_index - 1]
    if pick is None:
        if conv.shipment_id is None:
            road = on_the_road(active)
            if len(active) == 1 or road is not None:
                pick = road or active[0]
                select(conn, conv, turn, pick, "only load" if len(active) == 1 else "only load in transit")
        return x, text
    was_clarifying = conv.stage == "CLARIFY_SHIPMENT"
    select(conn, conv, turn, pick, "named by the driver")
    if was_clarifying:
        merged, carry_text = merge_carry(conv, x)
        return merged, carry_text or text
    return x, text


def update_facts(conn: sqlite3.Connection, conv: Conv, turn: Turn, shp: dict[str, Any], x: TurnExtraction,
                  text: str) -> dict[str, Any]:
    """Deterministic reading of the validated extraction against the question that was asked. All arithmetic on
    times happens here, never in a model."""
    f = conv_facts(conv, shp["shipment_id"])
    p = conv.data.get("pending") or {}
    pk = p.get("kind")
    now = clock.now()
    notes: dict[str, Any] = {}
    if x.delay_reason:
        f["reason"] = x.delay_reason
    if x.latest_finish_time:
        f["latest_finish"] = clock.iso(at_time(x.latest_finish_time))
    elif x.no_finish_constraint or (pk == "latest_finish" and x.intent == "DENY"):
        f["latest_finish"] = "none"
    if pk == "latest_finish" and f.get("latest_finish"):
        conv.data.pop("pending", None)
    new_time = bool(x.arrival_time or x.arrives_in_minutes is not None or x.delay_minutes is not None)
    if pk == "confirm_eta" and not new_time:
        if x.intent == "AFFIRM":
            f["eta"] = p["eta"]
            f["confidence"] = "LOW" if p.get("approximate") or x.approximate else "MEDIUM"
            f.setdefault("report_text", p.get("text") or text)
            conv.data.pop("pending", None)
            notes["eta_confirmed"] = clock.hhmm(p["eta"])
        elif x.intent == "DENY":
            conv.data.pop("pending", None)
            notes["eta_rejected"] = True
    elif pk == "repair_or_total" and not x.arrival_time:
        if x.repair_or_total == "TOTAL":
            f["eta"] = clock.iso(now + timedelta(minutes=int(p["minutes"])))
            f["confidence"] = "LOW" if p.get("approximate") else "MEDIUM"
            f.setdefault("report_text", p.get("text") or text)
            conv.data.pop("pending", None)
        elif x.repair_or_total == "REPAIR":
            conv.data.pop("pending", None)
            notes["repair_only"] = True
    if x.arrival_time:
        eta = at_time(x.arrival_time)
        if eta < now - timedelta(minutes=15):
            notes["time_passed"] = x.arrival_time
        else:
            f["eta"], f["confidence"] = clock.iso(eta), "LOW" if x.approximate else "HIGH"
            f["report_text"] = text
            if pk in ("confirm_eta", "repair_or_total", "arrival"):
                conv.data.pop("pending", None)
    elif x.arrives_in_minutes is not None:
        eta = now + timedelta(minutes=x.arrives_in_minutes)
        conv.data["pending"] = {"kind": "confirm_eta", "eta": clock.iso(eta), "approximate": x.approximate,
                                "text": text, "how": "in", "minutes": x.arrives_in_minutes}
    elif x.delay_minutes is not None:
        if x.delay_is_repair_time:
            conv.data["pending"] = {"kind": "repair_or_total", "minutes": x.delay_minutes,
                                    "approximate": x.approximate, "text": text}
        else:
            eta = clock.parse(shp["original_eta_ts"]) + timedelta(minutes=x.delay_minutes)
            if eta < now:
                eta = now + timedelta(minutes=x.delay_minutes)
            conv.data["pending"] = {"kind": "confirm_eta", "eta": clock.iso(eta), "approximate": x.approximate,
                                    "text": text, "how": "late", "minutes": x.delay_minutes}
    if notes or f:
        turn.step("facts", shipment_id=shp["shipment_id"], facts={k: v for k, v in f.items() if k != "report_text"},
                  pending=conv.data.get("pending"), notes=notes)
    return notes


def match_option(options: list[dict[str, Any]], x: TurnExtraction) -> dict[str, Any] | None:
    if x.chosen_option_index and 1 <= x.chosen_option_index <= len(options):
        return options[x.chosen_option_index - 1]
    cands = options
    if x.chosen_dock:
        cands = [o for o in cands if o["dock_code"].upper() == x.chosen_dock.upper()]
    if x.chosen_time:
        cands = [o for o in cands if o["start_hhmm"] == x.chosen_time]
    if (x.chosen_dock or x.chosen_time) and len(cands) == 1:
        return cands[0]
    return None


def allowed_etas(conn: sqlite3.Connection, conv: Conv, shp: dict[str, Any]) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    if shp["eta_source"] != "ORIGINAL_PLAN" and clock.parse(shp["eta"]) >= clock.now() - timedelta(minutes=15):
        out[clock.hhmm(shp["eta"])] = (shp["eta_confidence"], "system")
    f = peek_facts(conv, shp["shipment_id"])
    if f.get("eta"):
        out[clock.hhmm(f["eta"])] = (f.get("confidence") or "HIGH", "driver")
    return out


def allowed_finishes(conn: sqlite3.Connection, conv: Conv, shp: dict[str, Any]) -> set[str]:
    lf, _ = latest_finish(conn, conv, shp)
    if lf == "none":
        return {"none"}
    return {clock.hhmm(lf)} if isinstance(lf, datetime) else set()


def context_view(conn: sqlite3.Connection, conv: Conv) -> dict[str, Any]:
    d = row(conn, "SELECT driver_name FROM drivers WHERE driver_id=?", (conv.driver_id,)) or {}
    loads = []
    for s in active_loads(conn, conv.driver_id):
        a = s.get("appointment")
        f = peek_facts(conv, s["shipment_id"])
        loads.append({"shipment_id": s["shipment_id"], "order_reference": s["order_reference"],
                      "route": route_text(conn, s), "status": s["current_status"], "priority": s["priority_code"],
                      "booking": f"{a['dock_code']} {slot_text(a)} ({a['status']})" if a else None,
                      "driver_eta": clock.hhmm(f["eta"]) if f.get("eta") else None})
    return {"driver_name": d.get("driver_name"), "loads": loads, "stage": conv.stage,
            "focus_shipment": conv.shipment_id, "pending_question": conv.pending,
            "current_offer": options_brief(offer_options(conn, conv))}


def regulated_reason(conn: sqlite3.Connection, conv: Conv, x: TurnExtraction) -> str | None:
    """Why this turn's load counts as regulated cargo (D12), or None. Code only: the focused load's product category
    against rules.yaml regulated_product_categories, or the driver saying the cargo is hazardous / regulated."""
    shp = conv_load(conn, conv)
    word = regulated_match(shp["product_category"]) if shp else None
    if word:
        return f"product category \"{shp['product_category']}\" is regulated cargo (matches \"{word}\")"
    if x.regulated_cargo_mentioned:
        return "the driver says the cargo is hazardous or regulated"
    return None


# Code backstops for two brief items a person must own ("A person approves or takes over"). The agent is told to
# escalate them, but these rules fire even when it does not, like SAFETY / CANCEL / regulated cargo.
# Matching words is a guard, not language understanding: the model's flag OR a phrase below is enough.
_PENALTY = re.compile(
    r"\b(penalt\w*|fined|a\s+fine|detention|demurrage|late\s+fee|extra\s+charges?|charged|deduct\w*|compensat\w*|refund"
    r"|jurmana|harjana|paise?\s+kat\w*|paisa\s+kat\w*)\b|जुर्माना|हर्जाना|कटौती", re.I)
_ON_SITE = re.compile(
    r"\b((i\s*'?\s*a?m|we\s*'?\s*re|already|now|standing|waiting|parked|reached)\s+(at|outside|near)\s+(the\s+)?"
    r"(gate|dock|warehouse)|reached\s+(the\s+)?(gate|dock|warehouse)|gate\s+(pe|par|par\s+hi)\s+(hoon|hu|hai|khada)"
    r"|unloading\s+(has\s+)?(started|now|going\s+on)|(started|am)\s+unloading)\b|गेट\s+पर", re.I)


def penalty_reason(x: TurnExtraction, text: str) -> str | None:
    """Why this turn is a penalty / compensation / customer-commitment question (a person answers it), or None."""
    if x.penalty_or_commitment_mentioned:
        return "the driver asks about a penalty, compensation or a customer commitment"
    m = _PENALTY.search(text or "")
    return f"the driver mentions \"{m.group(0)}\"" if m else None


def contradiction_reason(conn: sqlite3.Connection, conv: Conv, x: TurnExtraction, text: str) -> str | None:
    """The driver's claim against the system of record: says they are at the gate / a dock / unloading while the
    gate check-in (facility_checkins) says otherwise. None when they agree or nothing is claimed."""
    shp = conv_load(conn, conv)
    if shp is None:
        return None
    claim = x.claims_on_site or ("AT_GATE" if _ON_SITE.search(text or "") else None)
    if claim is None:
        return None
    ci = shp.get("checkin") or {}
    if not ci.get("gate_in_ts"):
        return (f"the driver says they are {'unloading' if claim == 'UNLOADING' else 'at the ' + claim[3:].lower()}"
                f", but {shp['shipment_id']} has no gate check-in")
    if claim in ("AT_DOCK", "UNLOADING") and not ci.get("dock_in_ts"):
        return (f"the driver says they are {'unloading' if claim == 'UNLOADING' else 'at a dock'}, but "
                f"{shp['shipment_id']} checked in at the gate at {clock.hhmm(ci['gate_in_ts'])} and has no dock-in")
    return None


def extra_net(conn: sqlite3.Connection, conv: Conv, x: TurnExtraction, text: str) -> tuple[str, str] | None:
    """(reason_code, why) for the penalty and contradictory-data backstops, or None. Not while a coordinator already
    owns the case (their card is open; the message reaches them anyway)."""
    if conv.stage in OWNED or x.intent == "SAFETY":
        return None
    why = penalty_reason(x, text)
    if why:
        return "PENALTY_OR_COMPENSATION", why
    why = contradiction_reason(conn, conv, x, text)
    return ("CONTRADICTORY_DATA", why) if why else None


def session(conn: sqlite3.Connection, conv: Conv, turn: Turn) -> ToolSession:
    own = {s["shipment_id"]: s for s in engine.driver_shipments(conn, conv.driver_id, include_inactive=True)}
    active = [s for s in own.values() if s["current_status"] not in engine.CLOSED_SHIPMENT]

    def finish_for(sid: str) -> datetime | str | None:
        return latest_finish(conn, conv, own[sid])[0]

    def on_search(shp: dict[str, Any], cons: Constraints, search: dict[str, Any], origin: str) -> str | None:
        if conv.shipment_id != shp["shipment_id"]:
            select(conn, conv, turn, shp, "searched by the agent")
        if origin == "driver":
            record_eta(conn, conv, turn, shp, cons.eta, cons.confidence)
        if not search["options"]:
            return None
        return log_offer(conn, conv, shp["shipment_id"], cons, search["options"], search["as_of"])

    def on_escalate(reason: str, summary: str, last: dict[str, Any] | None) -> dict[str, Any]:
        kind = CARD_KIND.get(reason, "DRIVER_REQUEST")
        return escalate(conn, conv, turn, kind=kind, reason_code=reason, summary=summary,
                         cons=last["cons"] if last else None, search=last["search"] if last else None)

    read_only = conv.stage in OWNED or conv.stage == "NO_SHIPMENT" or not active
    return ToolSession(conn=conn, driver_id=conv.driver_id, thread_id=conv.thread_id, now=clock.now(), own=own,
                       active_ids=[s["shipment_id"] for s in active],
                       allowed_etas={s["shipment_id"]: allowed_etas(conn, conv, s) for s in active},
                       allowed_finishes={s["shipment_id"]: allowed_finishes(conn, conv, s) for s in active},
                       finish_for=finish_for, context=lambda: context_view(conn, conv), on_search=on_search,
                       on_escalate=on_escalate, read_only=read_only)


def require_new_arrival(conv: Conv, session: ToolSession, x: TurnExtraction, shp: dict[str, Any] | None) -> None:
    """A delay report with no time ("Running late") means the stored arrival may be out of date: withhold it for this
    turn, so the driver is asked. An arrival the driver gave in this conversation still counts, as does the stored one
    for a slot request, an answer to an open question, or a finish-by answer."""
    if x.intent != "REPORT_DELAY" or conv.pending is not None or x.no_finish_constraint or x.latest_finish_time \
            or x.arrival_time or x.arrives_in_minutes is not None or x.delay_minutes is not None:
        return
    for sid in [shp["shipment_id"]] if shp else list(session.allowed_etas):
        etas = session.allowed_etas.get(sid, {})
        session.allowed_etas[sid] = {hhmm: v for hhmm, v in etas.items() if v[1] != "system"}


def read_result(conn: sqlite3.Connection, conv: Conv, session: ToolSession, x: TurnExtraction, text: str,
                notes: dict[str, Any], dropped: list[dict[str, Any]], slot_check: dict[str, Any] | None,
                booking_status: dict[str, Any] | None) -> dict[str, Any]:
    """The read_message tool result: the facts the agent may use this turn, the driver's loads, the check of the
    current slot against the arrival and, for a status question, the booking status (both done in code, so the agent
    normally needs no lookup round)."""
    shp = conv_load(conn, conv)
    facts: dict[str, Any] = {}
    if shp is not None:
        f = peek_facts(conv, shp["shipment_id"])
        lf, from_db = latest_finish(conn, conv, shp)
        a = shp.get("appointment")
        facts = {"arrival": clock.hhmm(f["eta"]) if f.get("eta") else None, "confidence": f.get("confidence"),
                 "latest_finish": "none" if lf == "none" else (clock.hhmm(lf) if lf else None),
                 "latest_finish_from_db": from_db, "asked_finish": bool(f.get("asked_finish")),
                 "booking": f"{a['dock_code']} {slot_text(a)} ({a['status']})" if a else None,
                 "priority": shp["priority_code"], "status": shp["current_status"]}
    regulated = regulated_reason(conn, conv, x) is not None
    facts["regulated_load"] = regulated
    net = extra_net(conn, conv, x, text)
    facts["penalty_question"] = bool(net and net[0] == "PENALTY_OR_COMPENSATION")
    facts["contradictory_data"] = net[1] if net and net[0] == "CONTRADICTORY_DATA" else None
    p = conv.data.get("pending") or {}
    return {"now": clock.hhmm(clock.now()), "stage": conv.stage,
            "extraction": x.model_dump(exclude_defaults=True), "dropped": dropped,
            "own_loads": [{"shipment_id": sid, "status": session.own[sid]["current_status"]}
                          for sid in session.active_ids],
            "focus_shipment": conv.shipment_id, "facts": facts, "pending_question": p.get("kind"),
            "proposed_eta": clock.hhmm(p["eta"]) if p.get("kind") == "confirm_eta" else None,
            "current_offer": options_brief(offer_options(conn, conv)),
            "allowed_etas": {sid: sorted(v) for sid, v in session.allowed_etas.items()},
            "allowed_finishes": {sid: sorted(v) for sid, v in session.allowed_finishes.items()},
            "coordinator_owns_case": conv.stage in OWNED, "notes": notes,
            "driver_context": context_view(conn, conv), "current_slot_check": slot_check,
            "booking_status": booking_status,
            "tools_available": "read-only" if session.read_only else "full"}


def slot_check_for(conv: Conv, session: ToolSession, x: TurnExtraction, notes: dict[str, Any],
                   shp: dict[str, Any] | None) -> dict[str, Any] | None:
    """check_current_slot for the arrival this turn established, run in code with the tool the agent has (it lands in
    session.checks like the agent's own call would). None when no check is called for: a coordinator owns the case,
    the load has no booking, a question (which load, confirm the arrival, repair or total) is still open, the message
    is not about the arrival, or no arrival is usable."""
    if shp is None or conv.stage in OWNED or session.read_only or not shp.get("appointment") \
            or shp["shipment_id"] not in session.active_ids:
        return None
    if conv.pending in ("confirm_eta", "repair_or_total", "shipment"):
        return None
    if not (x.intent in ("REPORT_DELAY", "ASK_OPTIONS") or notes.get("eta_confirmed")):
        return None
    allowed = session.allowed_etas.get(shp["shipment_id"]) or {}
    eta = next((e for e, (_, origin) in allowed.items() if origin == "driver"), None) or next(iter(allowed), None)
    if eta is None:
        return None
    tool = next(t for t in build_tools(session) if t.name == "check_current_slot")
    try:
        return tool.invoke({"shipment_id": shp["shipment_id"], "eta": eta, "confidence": allowed[eta][0]})
    except (ToolError, ValueError):
        return None


def booking_status_for(session: ToolSession, x: TurnExtraction, shp: dict[str, Any] | None) -> dict[str, Any] | None:
    """get_booking_status for a status question, run in code with the agent's own tool (it counts as the agent's
    read, which ANSWER_STATUS needs). None for any other message."""
    if x.intent != "CHECK_STATUS" or shp is None:
        return None
    tool = next(t for t in build_tools(session) if t.name == "get_booking_status")
    try:
        return tool.invoke({"shipment_id": shp["shipment_id"]})
    except (ToolError, ValueError):
        return None


def decision_view(conn: sqlite3.Connection, conv: Conv, turn: Turn, session: ToolSession,
                  x: TurnExtraction, extra: tuple[str, str] | None = None) -> DecisionView:
    """What the validator needs to know, built after the agent's tool calls. A load the agent used while the
    conversation had none becomes the conversation's load first (code selects, as the tools' own searches do)."""
    owned = conv.stage in OWNED
    if session.focus and session.focus != conv.shipment_id and session.focus in session.active_ids and not owned:
        select(conn, conv, turn, engine.load_shipment(conn, session.focus) or {}, "used by the agent")
    shp = conv_load(conn, conv)
    f = peek_facts(conv, shp["shipment_id"]) if shp else {}
    lf = latest_finish(conn, conv, shp)[0] if shp else None
    open_question = conv.pending if conv.pending in ("confirm_eta", "repair_or_total") else None
    searches = [s for s in session.searches if s["shipment_id"] == conv.shipment_id]
    regulated = not owned and regulated_reason(conn, conv, x) is not None
    nets_due = (x.intent == "SAFETY" or (x.intent in ("WANTS_HUMAN", "CANCEL") and not owned) or regulated
                or extra is not None or bool(searches and not searches[-1]["search"]["options"]))
    return DecisionView(
        focus=conv.shipment_id, own_ids=frozenset(session.own), active_ids=tuple(session.active_ids), owned=owned,
        no_shipment=conv.stage == "NO_SHIPMENT" or not session.active_ids, stage=conv.stage,
        open_question=open_question, driver_eta_known=bool(f.get("eta")), latest_finish_known=lf is not None,
        asked_finish=bool(f.get("asked_finish")), nets_due=nets_due, regulated=regulated)
