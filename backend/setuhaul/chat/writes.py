"""Writes that never touch capacity: ETA rows, driver exceptions, the offer log, escalation cards, stalled-card
cleanup. Nothing in here can book, cancel or approve; the only booking path is agents/gate.commit_booking."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from .. import clock, engine
from ..db import dumps, row
from ..engine import Constraints
from .state import (Conv, Turn, active_loads, clear_offer, conv_facts, conv_load, facility_of, new_id, OWNED,
                    peek_facts, thread_messages)
from .store import store

_REASON_CODES = {"TRAFFIC", "BREAKDOWN", "WEATHER", "LATE_DEPARTURE", "LOADING_DELAY", "ROUTE_ISSUE", "OTHER"}
_EXC_TYPE = {"TRAFFIC": "TRAFFIC", "BREAKDOWN": "BREAKDOWN", "WEATHER": "WEATHER"}
_PHYSICAL = {"FACILITY_MISMATCH", "REEFER_REQUIRED", "HEAVY_REQUIRED", "DOCK_TYPE_MISMATCH",
             "WEIGHT_OVER_DOCK_LIMIT", "DOCK_INACTIVE"}
# escalate(reason_code) -> coordinator card kind. Every other reason is a DRIVER_REQUEST card (the kind list is a
# database CHECK); the card's title, reason_code and leading flag (engine.REASON_WORDS) carry the real reason.
CARD_KIND = {"SAFETY": "SAFETY", "NO_FEASIBLE_SLOT": "NO_FEASIBLE_SLOT"}


def upsert_exception(conn: sqlite3.Connection, conv: Conv, shp: dict[str, Any], status: str,
                      text: str | None = None) -> None:
    f = peek_facts(conv, shp["shipment_id"])
    key = f"{conv.driver_id}-{shp['shipment_id']}-{clock.iso(clock.now())[:10].replace('-', '')}-" \
          f"{conv.data.get('first_hhmm', '0000').replace(':', '')}"
    eta = f.get("eta")
    lf = f.get("latest_finish")
    delay = max(0, clock.minutes(clock.parse(eta) - clock.parse(shp["original_eta_ts"]))) if eta else None
    sev = {"CRITICAL": "CRITICAL", "HIGH": "HIGH"}.get(shp["priority_code"], "MEDIUM")
    existing = row(conn, "SELECT exception_id, latest_acceptable_ts FROM driver_exceptions WHERE dedupe_key=?", (key,))
    # A value the driver has not given is "unknown", not "cleared": keep the limits the database already holds
    # (the seeded SHP1012 13:30 finish). Only an explicit "no limit" answer ("none") empties the finish limit.
    prior = existing or row(conn, "SELECT latest_acceptable_ts, earliest_acceptable_ts FROM driver_exceptions "
                                  "WHERE shipment_id=? AND exception_status NOT IN ('DUPLICATE','CANCELLED') "
                                  "ORDER BY reported_at DESC, exception_id DESC LIMIT 1", (shp["shipment_id"],)) or {}
    latest = None if lf == "none" else (lf or prior.get("latest_acceptable_ts"))
    if existing:
        conn.execute("UPDATE driver_exceptions SET declared_eta_ts=COALESCE(?, declared_eta_ts), "
                     "reported_delay_min=COALESCE(?, reported_delay_min), latest_acceptable_ts=?, "
                     "exception_status=? WHERE exception_id=?",
                     (eta, delay, latest, status, existing["exception_id"]))
        return
    conn.execute("INSERT INTO driver_exceptions(exception_id, shipment_id, driver_id, thread_id, exception_type, "
                 "reported_at, reported_delay_min, declared_eta_ts, earliest_acceptable_ts, latest_acceptable_ts, "
                 "severity_code, exception_status, description, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (new_id("EXC-", 4), shp["shipment_id"], conv.driver_id, conv.thread_id,
                  _EXC_TYPE.get(f.get("reason") or "", "DELAY"), clock.iso(clock.now()), delay, eta,
                  eta or prior.get("earliest_acceptable_ts"), latest, sev, status,
                  f"Reported in SetuHaul chat: {(text or f.get('report_text') or '')[:200]}", key))


def exception_status(conn: sqlite3.Connection, conv: Conv, status: str) -> None:
    shp = conv_load(conn, conv)
    if shp is not None and peek_facts(conv, shp["shipment_id"]).get("eta_written"):
        upsert_exception(conn, conv, shp, status)


def record_eta(conn: sqlite3.Connection, conv: Conv, turn: Turn, shp: dict[str, Any], eta: datetime,
                confidence: str) -> None:
    """The driver's ETA as a DRIVER_DECLARED row (+ exception upsert, eta.updated event). Not a capacity write.
    Called from a validated search_options call (tools.py) and, while a coordinator owns the case, for a new
    arrival time the driver states. Written once per distinct (time, confidence)."""
    f = conv_facts(conv, shp["shipment_id"])
    stamp = f"{clock.iso(eta)}|{confidence}"
    if f.get("eta_written") == stamp:
        return
    f["eta"], f["confidence"], f["eta_written"] = clock.iso(eta), confidence, stamp
    note = (f.get("report_text") or "")[:200]
    conn.execute("INSERT INTO eta_updates(eta_update_id, shipment_id, source_type, reported_by_driver_id, "
                 "declared_eta_ts, confidence_code, delay_reason_code, note, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (new_id("ETA-", 4), shp["shipment_id"], "DRIVER_DECLARED", conv.driver_id, clock.iso(eta), confidence,
                  f.get("reason") if f.get("reason") in _REASON_CODES else None, note, clock.iso(clock.now())))
    if turn.driver_msg_id:
        store(conn).update_message(conv.thread_id, turn.driver_msg_id, extracted_eta=clock.iso(eta))
    upsert_exception(conn, conv, shp, "NEEDS_INFORMATION", note)
    engine.record_event(conn, "eta.updated", shp["destination_facility_id"],
                        {"shipment_id": shp["shipment_id"], "driver_id": conv.driver_id, "eta": clock.iso(eta),
                         "confidence": confidence,
                         "text": f"{shp['shipment_id']} driver ETA {clock.hhmm(eta)} ({confidence.lower()})"})
    turn.step("eta_written", eta=clock.iso(eta), confidence=confidence)


def log_offer(conn: sqlite3.Connection, conv: Conv, sid: str, cons: Constraints, options: list[dict[str, Any]],
               as_of: str | None = None) -> str:
    """offer_log row: what a later Book tap is validated against. Reserves nothing (D5)."""
    offer_id = new_id("OFR-", 5)
    conn.execute("INSERT INTO offer_log(offer_id, thread_id, shipment_id, options_json, constraints_json, as_of) "
                 "VALUES (?,?,?,?,?,?)", (offer_id, conv.thread_id, sid, dumps(options), dumps(cons.to_json()),
                                          as_of or clock.iso(clock.now())))
    return offer_id


def escalate(conn: sqlite3.Connection, conv: Conv, turn: Turn, *, kind: str, reason_code: str, summary: str,
              cons: Constraints | None = None, search: dict[str, Any] | None = None) -> dict[str, Any]:
    ensure_quiet_shipment(conn, conv)
    shp = conv_load(conn, conv)
    if turn.driver_msg_id:
        store(conn).update_message(conv.thread_id, turn.driver_msg_id, requires_review=True)
    if shp is not None:
        res = engine.escalate(conn, reason_code=reason_code, shipment_id=shp["shipment_id"], driver_id=conv.driver_id,
                              thread_id=conv.thread_id, cons=cons, search=search, summary=summary, transcript=None,
                              suggested_action=None, card_kind=kind)
        card = res["card"]
        exception_status(conn, conv, "ESCALATED")
    else:
        # No load to attach (driver has none today, or has not said which one): a card without a shipment.
        owned = engine.driver_shipments(conn, conv.driver_id, include_inactive=True)
        facility = owned[-1]["destination_facility_id"] if owned else "FAC-JAI-01"
        d = row(conn, "SELECT driver_name, phone FROM drivers WHERE driver_id=?", (conv.driver_id,)) or {}
        transcript = [{"from": m["from"], "ts": m["ts"], "text": m["text"]} for m in thread_messages(conn, conv.thread_id)]
        card = engine.open_card(conn, kind=kind, priority="CRITICAL" if kind == "SAFETY" else "HIGH",
                                facility_id=facility, shipment_id=None,
                                title=f"{conv.driver_id} · {engine.REASON_WORDS.get(reason_code, summary[:60])}",
                                payload={"facts": f"{summary} Driver {d.get('driver_name')}, {d.get('phone')}.",
                                         "reason_code": reason_code, "flags": engine.reason_flags(reason_code),
                                         "thread_id": conv.thread_id,
                                         "handoff": {"reason_code": reason_code, "driver_id": conv.driver_id,
                                                     "contact_phone": d.get("phone"), "summary": summary,
                                                     "transcript": {"thread_id": conv.thread_id,
                                                                    "messages": transcript}}})
        res = {"card": card, "escalation_id": None}
    conv.data["card_id"] = card["card_id"]
    clear_offer(conn, conv)
    conv.data.pop("pending", None)
    turn.step("escalated", kind=kind, reason_code=reason_code, card_id=card["card_id"],
              slip_no=card["slip_no"], escalation_id=res.get("escalation_id"))
    return {"kind": kind, "reason_code": reason_code, "card_id": card["card_id"], "slip_no": card["slip_no"]}


def ensure_quiet_shipment(conn: sqlite3.Connection, conv: Conv) -> None:
    """Attach the driver's only active load before escalating, without asking anything."""
    if conv.shipment_id is None:
        active = active_loads(conn, conv.driver_id)
        if len(active) == 1:
            conv.shipment_id = active[0]["shipment_id"]


def no_slot_text(conn: sqlite3.Connection, shp: dict[str, Any], cons: Constraints,
                  search: dict[str, Any]) -> str:
    _, city = facility_of(conn, shp["destination_facility_id"])
    needs_reefer = bool(shp["temperature_control_required"]) or shp["required_dock_type"] == "REEFER"
    kind = "reefer" if needs_reefer else ("heavy" if shp["required_dock_type"] == "HEAVY" else "compatible")
    when = clock.hhmm(cons.eta)
    detail = ""
    seen: set[str] = set()
    for rej in search.get("rejected", []):
        codes = {r["code"] for r in rej["reasons"]}
        if codes & _PHYSICAL:
            continue
        for r in rej["reasons"]:
            if r["code"] == "DOCK_EVENT" and r.get("event_id") and r["event_id"] not in seen:
                seen.add(r["event_id"])
                e = row(conn, "SELECT e.event_type, e.event_end_ts, d.dock_code FROM dock_status_events e "
                              "JOIN docks d ON d.dock_id = e.dock_id WHERE e.dock_event_id=?", (r["event_id"],))
                if e and not detail:
                    word = {"MAINTENANCE": "under maintenance", "BREAKDOWN": "broken down",
                            "MANUAL_BLOCK": "blocked"}.get(e["event_type"], "unavailable")
                    until = f" until {clock.hhmm(e['event_end_ts'])}" if e["event_end_ts"] else ""
                    detail = f"; {e['dock_code']} is {word}{until}"
    finish = f" that lets you finish by {clock.hhmm(cons.latest_finish)}" if cons.latest_finish is not None else ""
    return (f"No {kind} dock is free after your {when} arrival today{finish}{detail}. I've passed this to the "
            f"{city} coordinator with your details, and they'll message you.")


def close_stalled_card(conn: sqlite3.Connection, conv: Conv, turn: Turn) -> None:
    """The driver is no longer sitting on options: close the coordinator's STALLED_REQUEST card."""
    # Checks the cards table, not conv.data: the ticker may have opened a card while this turn was running.
    if conv.stage not in ("CONFIRMED", "PENDING_APPROVAL", "WITH_COORDINATOR", "ESCALATED"):
        return
    shp = conv_load(conn, conv)
    cur = shp.get("appointment") if shp else None
    where = f"{cur['dock_code']} {cur['start_hhmm']}" if cur else "a slot"
    if conv.stage in OWNED:
        text = "Driver moved to the coordinator conversation"
    elif any(name == "book" for name, _ in turn.trace):
        text = f"Driver booked {where}" + (" (awaiting approval)" if conv.stage == "PENDING_APPROVAL" else "")
    else:
        text = f"Driver's slot works again: {where}"
    ids = engine.resolve_stalled_cards(conn, conv.thread_id, text)
    store(conn).set_sweep_fields(conv.thread_id, {"stalled_card": None})
    if ids:
        turn.step("stalled_card_resolved", card_ids=ids, resolution=text)
