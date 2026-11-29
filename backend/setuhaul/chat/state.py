"""Conversation state of the driver chat: the Turn and Conv records, persistence through the ConversationStore,
shipment views, per-load facts, conversation start / stage sync and the TurnResult the web app renders.

Import direction (no cycles): db <- chat.history <- chat.store <- engine <- chat.state <- chat.writes <- {chat.replies,
chat.understand, chat.idle_offers} <- agent.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .. import clock, engine
from ..agents import AgentSet, gate
from ..db import dumps, row
from .store import ChatMessage, ConvState, store

log = logging.getLogger("setuhaul.agent")

STAGES = ("NEW", "CLARIFY_SHIPMENT", "CLARIFY_DELAY", "OFFERED", "PENDING_APPROVAL", "CONFIRMED",
          "WITH_COORDINATOR", "ESCALATED", "NO_SHIPMENT")
OWNED = ("WITH_COORDINATOR", "ESCALATED")          # a coordinator has the case
DUPLICATE_WINDOW = timedelta(minutes=5)
TRACE_DIR = Path(__file__).resolve().parent.parent.parent / "traces"
FAIL_TEXT = "I can't process that right now. The {city} coordinator has your message and will reply here."
CANCELLED_TEXT = "This load was cancelled by the customer. Nothing to rebook. Need the coordinator?"
NO_SHIPMENT_TEXT = "No active shipment today. If that's wrong, tap Contact coordinator."
SAFETY_TEXT = ("If anyone is hurt or in danger, call 112 now. I've alerted the coordinator, who will contact you. "
               "Nothing about your booking will change without them.")
_SENDER = {"DRIVER": "driver", "AGENT": "agent", "OPERATIONS": "operations", "WAREHOUSE": "operations",
           "SYSTEM": "system"}


@dataclass
class Turn:
    driver_id: str
    agents: AgentSet | None
    client_message_id: str | None
    mode: str = "openrouter"
    thread_id: str = ""
    new_ids: list[str] = field(default_factory=list)
    trace: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)
    driver_msg_id: str | None = None
    booked: bool = False
    reply: str | None = None        # the agent's own words for this turn's main message (until say() uses it)

    def step(self, name: str, **detail: Any) -> None:
        self.trace.append((name, {**detail, "ms": int((time.monotonic() - self.started) * 1000)}))


@dataclass
class Conv:
    thread_id: str
    driver_id: str
    stage: str
    shipment_id: str | None
    data: dict[str, Any]                                    # turn-owned; the sweep's keys and the confirmation are not here
    sweep: dict[str, Any] = field(default_factory=dict)     # as loaded: nudged_offer_id, nudged_at, stalled_card
    opened_at: str = ""

    @property
    def pending(self) -> str | None:
        return (self.data.get("pending") or {}).get("kind")


def new_id(prefix: str, nbytes: int) -> str:
    return prefix + secrets.token_hex(nbytes).upper()


def span(minutes: int) -> str:
    if minutes % 60 == 0:
        h = minutes // 60
        return f"{h} hour" + ("s" if h != 1 else "")
    return f"{minutes} minutes"


def at_time(hhmm: str) -> datetime:
    hh, mm = map(int, hhmm.split(":"))
    return clock.at_time(clock.now(), hh, mm)


# ------------------------------------------------------------------------------------------------
# Persistence: conversation state, messages, traces (through the ConversationStore; traces stay in SQLite)
# ------------------------------------------------------------------------------------------------

def load_conv(conn: sqlite3.Connection, driver_id: str) -> Conv | None:
    st = store(conn)
    tid = st.today_thread(driver_id, clock.iso(clock.now())[:10])
    s = st.load(tid) if tid else None
    if s is None:
        return None
    return Conv(s.thread_id, s.driver_id, s.stage, s.shipment_id, s.data, s.sweep, s.opened_at)


def save_conv(conn: sqlite3.Connection, conv: Conv) -> None:
    store(conn).save(ConvState(conv.thread_id, conv.driver_id, conv.stage, conv.shipment_id, conv.data, conv.sweep,
                               conv.opened_at))


def add_msg(conn: sqlite3.Connection, turn: Turn | None, thread_id: str, sender: str, text: str, *,
            kind: str = "text", payload: dict[str, Any] | None = None, external_id: str | None = None,
            is_duplicate: int = 0, parsed_intent: str | None = None, review: int = 0) -> str:
    """The one place a chat row is made: ChatMessage -> store.append -> SqliteChatHistory.add_messages."""
    msg_id = new_id("MSG-", 5)
    store(conn).append(ChatMessage(msg_id, thread_id, sender, text, clock.iso(clock.now()), kind, payload or {},
                                   sender_ref="setuhaul-agent" if sender == "AGENT" else None,
                                   external_id=external_id, is_duplicate=bool(is_duplicate),
                                   parsed_intent=parsed_intent, requires_review=bool(review)))
    if turn is not None:
        turn.new_ids.append(msg_id)
    return msg_id


def thread_messages(conn: sqlite3.Connection, thread_id: str) -> list[dict[str, Any]]:
    out = []
    for m in store(conn).messages(thread_id):
        msg: dict[str, Any] = {"id": m.id, "from": _SENDER.get(m.sender, "system"), "ts": m.ts,
                               "hhmm": clock.hhmm(m.ts), "kind": m.kind, "text": m.text}
        for k in ("options", "offer_id", "as_of_hhmm"):
            if k in m.payload:
                msg[k] = m.payload[k]
        out.append(msg)
    return out


def _trace_dir() -> Path:
    return Path(os.environ.get("SETUHAUL_TRACE_DIR", TRACE_DIR))


def write_traces(conn: sqlite3.Connection, turn: Turn) -> None:
    ts = clock.iso(clock.now())
    lines = []
    for step, detail in turn.trace:
        conn.execute("INSERT INTO agent_traces(thread_id, ts, step, detail_json) VALUES (?,?,?,?)",
                     (turn.thread_id or "-", ts, step, dumps(detail)))
        lines.append(dumps({"ts": ts, "thread_id": turn.thread_id, "driver_id": turn.driver_id,
                            "client_message_id": turn.client_message_id, "llm_mode": turn.mode,
                            "step": step, **detail}))
    try:
        d = _trace_dir()
        d.mkdir(parents=True, exist_ok=True)
        with open(d / f"{ts[:10]}.jsonl", "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError as exc:  # traces must never break a driver's turn
        log.warning("could not append trace file: %s", exc)


def facility_of(conn: sqlite3.Connection, facility_id: str) -> tuple[str, str]:
    f = row(conn, "SELECT facility_name, city FROM facilities WHERE facility_id=?", (facility_id,)) or {}
    name, city = f.get("facility_name", facility_id), f.get("city", "the warehouse")
    short = f"{city} DC" if "Distribution" in name else (f"{city} cross-dock" if "Cross" in name else name)
    return short, city


def route_text(conn: sqlite3.Connection, shp: dict[str, Any]) -> str:
    return f"{shp['origin_city']} → {facility_of(conn, shp['destination_facility_id'])[0]} · {shp['product_category']}"


def slot_text(a: dict[str, Any] | None) -> str | None:
    return f"{a['start_hhmm']}–{a['end_hhmm']}" if a else None


def booking_phrase(shp: dict[str, Any]) -> str:
    a, p = shp.get("appointment"), shp.get("pending_request")
    if a and a["status"] == "PENDING_CONFIRMATION":
        text = f"your request for {a['dock_code']} {slot_text(a)} is waiting for approval"
    elif a:
        text = f"you're booked at {a['dock_code']} {slot_text(a)}"
    else:
        text = "you have no slot booked right now"
    if p:
        text += f"; your request for {p['dock_code']} {slot_text(p)} is waiting for coordinator approval"
    return text


def own_loads(conn: sqlite3.Connection, driver_id: str) -> dict[str, dict[str, Any]]:
    """Every load on this driver's account (including closed ones), by shipment id and order reference."""
    out: dict[str, dict[str, Any]] = {}
    for s in engine.driver_shipments(conn, driver_id, include_inactive=True):
        out[s["shipment_id"].upper()] = s
        out[s["order_reference"].upper()] = s
    return out


def active_loads(conn: sqlite3.Connection, driver_id: str) -> list[dict[str, Any]]:
    return engine.driver_shipments(conn, driver_id)


def on_the_road(active: list[dict[str, Any]]) -> dict[str, Any] | None:
    """With several loads, the only one IN_TRANSIT is the truck the driver is driving now. A load already in
    the yard (WAITING / AT_GATE) or not yet started (ASSIGNED) can't be the one running late."""
    moving = [s for s in active if s["current_status"] == "IN_TRANSIT"]
    return moving[0] if len(active) > 1 and len(moving) == 1 else None


def conv_load(conn: sqlite3.Connection, conv: Conv) -> dict[str, Any] | None:
    return engine.load_shipment(conn, conv.shipment_id) if conv.shipment_id else None


def load_rows(conn: sqlite3.Connection, loads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"shipment_id": s["shipment_id"], "order_reference": s["order_reference"], "route": route_text(conn, s),
             "slot_text": (f"{s['appointment']['dock_code']} · {slot_text(s['appointment'])}"
                           if s.get("appointment") else None),
             "status": s["current_status"]} for s in loads]


def load_list_text(conn: sqlite3.Connection, loads: list[dict[str, Any]]) -> str:
    parts = []
    for s in loads:
        a = s.get("appointment")
        slot = f", {a['dock_code']} {a['start_hhmm']}" if a else ""
        parts.append(f"{s['order_reference']} ({s['origin_city']} → {facility_of(conn, s['destination_facility_id'])[0]}"
                     f"{slot})")
    return " or ".join(parts) if len(parts) <= 2 else ", ".join(parts)


def conv_facts(conv: Conv, sid: str | None = None) -> dict[str, Any]:
    sid = sid or conv.shipment_id
    assert sid, "facts need a load"
    return conv.data.setdefault("facts", {}).setdefault(sid, {})


def peek_facts(conv: Conv, sid: str) -> dict[str, Any]:
    return (conv.data.get("facts") or {}).get(sid) or {}


def latest_finish(conn: sqlite3.Connection, conv: Conv, shp: dict[str, Any]) -> tuple[datetime | str | None, bool]:
    """(latest finish, from_db): the conversation's answer ("none" = no limit) wins over the DB's."""
    lf = peek_facts(conv, shp["shipment_id"]).get("latest_finish")
    if lf == "none":
        return "none", False
    if lf:
        return clock.parse(lf), False
    db = engine.default_constraints(conn, shp).latest_finish
    return (db, True) if db else (None, False)


def create_conv(conn: sqlite3.Connection, driver_id: str, turn: Turn) -> Conv:
    d = row(conn, "SELECT driver_name FROM drivers WHERE driver_id=?", (driver_id,))
    if d is None:
        raise KeyError(f"unknown driver {driver_id}")
    first = d["driver_name"].split()[0]
    active = active_loads(conn, driver_id)
    thread_id = new_id("THR-", 4)
    ts = clock.iso(clock.now())
    road = on_the_road(active)
    sid = active[0]["shipment_id"] if len(active) == 1 else (road["shipment_id"] if road else None)
    conv = Conv(thread_id, driver_id, "NEW", sid, {"clarifications": 0, "first_hhmm": clock.hhmm(clock.now())},
                opened_at=ts)
    turn.thread_id = thread_id
    if len(active) == 1 or road is not None:
        shp = road or active[0]
        others = [s["shipment_id"] for s in active if s is not shp]
        switch = f" (Tap Switch load if this is about {', '.join(others)}.)" if others else ""
        text = (f"Hi {first}. {shp['shipment_id']} to {facility_of(conn, shp['destination_facility_id'])[0]}: "
                f"{booking_phrase(shp)}. If you're running late or need a different slot, tell me here.{switch}")
        conv.stage = "CONFIRMED" if shp.get("appointment") else "NEW"
    elif len(active) > 1:
        text = f"Hi {first}. You have {len(active)} loads today. Which one is this about?"
        conv.stage = "CLARIFY_SHIPMENT"
        conv.data["pending"] = {"kind": "shipment"}
    else:
        closed = engine.driver_shipments(conn, driver_id, include_inactive=True)
        cancelled = [s for s in closed if s["current_status"] == "CANCELLED"]
        conv.stage = "NO_SHIPMENT"
        if cancelled:
            conv.shipment_id = cancelled[-1]["shipment_id"]
            conv.data["cancelled"] = True
            text = CANCELLED_TEXT
        else:
            text = NO_SHIPMENT_TEXT
    store(conn).create(ConvState(thread_id, driver_id, conv.stage, conv.shipment_id, conv.data, opened_at=ts,
                                 updated_at=ts))
    # the greeting is code: no model is needed to state the booking the database holds
    add_msg(conn, turn, thread_id, "AGENT", text, kind="pick_load" if conv.stage == "CLARIFY_SHIPMENT" else "text")
    save_conv(conn, conv)
    turn.step("conversation_created", stage=conv.stage, shipment_id=conv.shipment_id, active=len(active))
    return conv


def open_conv(conn: sqlite3.Connection, driver_id: str, turn: Turn) -> Conv:
    conv = load_conv(conn, driver_id)
    if conv is None:
        return create_conv(conn, driver_id, turn)
    turn.thread_id = conv.thread_id
    sync_stage(conn, conv, turn)
    return conv


def card_open(conn: sqlite3.Connection, card_id: str | None) -> bool:
    if not card_id:
        return False
    r = row(conn, "SELECT status FROM coordinator_cards WHERE card_id=?", (card_id,))
    return bool(r and r["status"] == "OPEN")


def sync_stage(conn: sqlite3.Connection, conv: Conv, turn: Turn, *, persist: bool = True) -> None:
    """Bring the stage in line with facts the engine or a coordinator changed between turns. persist=False changes
    the in-memory Conv only (the read-only state call): no armed confirmation is cleared in the database."""
    before = conv.stage
    shp = conv_load(conn, conv)
    if conv.stage in OWNED and conv.data.get("card_id") and not card_open(conn, conv.data["card_id"]):
        conv.data.pop("card_id", None)
        conv.stage = "CONFIRMED" if shp and shp.get("appointment") else "NEW"
    elif conv.stage == "PENDING_APPROVAL" and shp is not None:
        a, p = shp.get("appointment"), shp.get("pending_request")
        if not p and not (a and a["status"] == "PENDING_CONFIRMATION"):
            conv.stage = "CONFIRMED" if a else "NEW"
    elif conv.stage == "CONFIRMED" and shp is not None and not shp.get("appointment") \
            and not shp.get("pending_request"):
        conv.stage = "NEW"
    if shp is not None and shp["current_status"] == "CANCELLED" and conv.stage != "NO_SHIPMENT":
        conv.stage, conv.data["cancelled"] = "NO_SHIPMENT", True
    if conv.stage != "OFFERED":
        if persist:
            clear_offer(conn, conv)
        else:
            conv.data.pop("offer_id", None)
    if conv.stage != before:
        turn.step("stage_synced", before=before, after=conv.stage)


_CHIPS: dict[str, list[str]] = {
    "NEW": ["Running late", "Show me slots", "Talk to coordinator"],
    "CONFIRMED": ["Running late", "Check my slot", "Talk to coordinator"],
    "OFFERED": ["Talk to coordinator"],
    "PENDING_APPROVAL": ["Check my slot"],
    "WITH_COORDINATOR": ["Check my slot"],
    "ESCALATED": ["Check my slot"],
    "NO_SHIPMENT": ["Contact coordinator"],
    "CLARIFY_SHIPMENT": [],
}


_PENDING_CHIPS = {"confirm_eta": ["Yes", "No"], "latest_finish": ["No time limit"],
                  "repair_or_total": ["Repair time", "Total delay"], "arrival": []}


def status_box(conv: Conv, shp: dict[str, Any] | None) -> str:
    if conv.data.get("cancelled"):
        return "CANCELLED"
    if conv.stage == "ESCALATED":
        return "ESCALATED"
    if conv.stage == "WITH_COORDINATOR":
        return "WITH COORDINATOR"
    if shp is None:
        return "NO BOOKING"
    a, p = shp.get("appointment"), shp.get("pending_request")
    if p or (a and a["status"] == "PENDING_CONFIRMATION"):
        return "PENDING"
    return "CONFIRMED" if a else "NO BOOKING"


def turn_result(conn: sqlite3.Connection, conv: Conv, turn: Turn) -> dict[str, Any]:
    shp = engine.load_shipment(conn, conv.shipment_id) if conv.shipment_id else None
    strip = None
    if shp is not None:
        a = shp.get("appointment") or shp.get("pending_request")
        strip = {"shipment_id": shp["shipment_id"], "route": route_text(conn, shp),
                 "dock_code": a["dock_code"] if a else None, "slot_text": slot_text(a),
                 "status": (a["status"] if a else shp["current_status"]),
                 "cancelled": shp["current_status"] == "CANCELLED"}
    active = active_loads(conn, conv.driver_id)
    pc = gate.public(store(conn), conv.thread_id, stage=conv.stage, current_offer_id=conv.data.get("offer_id"),
                     now=clock.now())
    chips = _PENDING_CHIPS.get(conv.pending or "", None) if conv.stage == "CLARIFY_DELAY" else None
    if pc is not None:
        chips = ["Yes", "No"]
    return {"thread_id": conv.thread_id, "stage": conv.stage, "messages": thread_messages(conn, conv.thread_id),
            "new_message_ids": list(turn.new_ids), "strip": strip,
            "shipments": load_rows(conn, active) if len(active) >= 2 else [],
            "chips": list(chips if chips is not None else _CHIPS.get(conv.stage, [])),
            "status_box": status_box(conv, shp),
            "active_offer_id": conv.data.get("offer_id") if conv.stage == "OFFERED" else None,
            "pending_confirmation": pc,
            "llm_mode": turn.mode}


def idem_key(driver_id: str, client_message_id: str | None) -> str | None:
    return f"turn:{driver_id}:{client_message_id}" if client_message_id else None


def replay(conn: sqlite3.Connection, key: str | None) -> dict[str, Any] | None:
    if not key:
        return None
    r = row(conn, "SELECT result_json FROM idempotency_keys WHERE key=?", (key,))
    return json.loads(r["result_json"]) if r else None


def clear_offer(conn: sqlite3.Connection, conv: Conv) -> None:
    """Forget the current offer and any armed confirmation."""
    conv.data.pop("offer_id", None)
    store(conn).clear_confirmation(conv.thread_id)


def offer_row(conn: sqlite3.Connection, offer_id: str | None) -> dict[str, Any] | None:
    return row(conn, "SELECT * FROM offer_log WHERE offer_id=?", (offer_id,)) if offer_id else None


def offer_options(conn: sqlite3.Connection, conv: Conv) -> list[dict[str, Any]]:
    if conv.stage != "OFFERED":
        return []
    r = offer_row(conn, conv.data.get("offer_id"))
    return json.loads(r["options_json"]) if r else []
