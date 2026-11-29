"""Idle-offer sweep (ticker): nudge the driver, then alert the coordinator. Never holds capacity. No model.
The sweep writes only the sweep-owned fields (store.set_sweep_fields), so a driver turn that is waiting on a model
cannot overwrite them and the sweep cannot overwrite the turn."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from .. import clock, engine
from ..engine import Constraints
from ..rules import weights
from .state import Conv, Turn, add_msg, offer_row, write_traces
from .store import store


_UNREACHABLE = ("BEFORE_ETA", "SLOT_STARTED", "AFTER_LATEST_FINISH")


def _stalled_card(conn: sqlite3.Connection, conv: Conv, shp: dict[str, Any], offer: dict[str, Any],
                  options: list[dict[str, Any]], cur: dict[str, Any], why: str, minutes: int,
                  nudge_hhmm: str | None) -> dict[str, Any]:
    cons = Constraints.from_json(json.loads(offer["constraints_json"]))
    sid = shp["shipment_id"]
    shown = ", ".join(f"{o['dock_code']} {o['start_hhmm']}" for o in options)
    facts = (f"Driver {shp['driver_name']}, {shp['driver_phone']}. Reported ETA {clock.hhmm(cons.eta)} "
             f"({cons.confidence.lower()} confidence). Current slot {cur['dock_code']} {cur['start_hhmm']}–"
             f"{cur['end_hhmm']}: {why}. Options shown as of {clock.hhmm(offer['as_of'])}: {shown}. "
             f"{minutes} min since the offer; "
             + (f"nudge sent at {nudge_hhmm}." if nudge_hhmm else "no nudge sent yet."))
    flags = [{"text": f"Current slot not usable: {why}", "warn": True},
             {"text": f"Nudge sent {nudge_hhmm}" if nudge_hhmm else "No nudge sent yet", "warn": not nudge_hhmm}]
    return engine.open_card(
        conn, kind="STALLED_REQUEST", priority=shp["priority_code"], facility_id=shp["destination_facility_id"],
        shipment_id=sid, title=f"{sid} was shown options and has not booked",
        payload={"facts": facts, "flags": flags, "thread_id": conv.thread_id, "offer_id": offer["offer_id"],
                 "focus_slot_ids": [cur["slot_id"]] + [o["slot_id"] for o in options]})


def _sweep_one(conn: sqlite3.Connection, thread_id: str, now: datetime, nudge_min: int,
               alert_min: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    s = store(conn).load(thread_id)
    if s is None or s.stage != "OFFERED":
        return out
    conv = Conv(s.thread_id, s.driver_id, s.stage, s.shipment_id, s.data, s.sweep, s.opened_at)
    st = store(conn)
    offer = offer_row(conn, conv.data.get("offer_id"))
    shp = engine.load_shipment(conn, conv.shipment_id) if conv.shipment_id else None
    if offer is None or shp is None:
        return out
    offer_id, facility = offer["offer_id"], shp["destination_facility_id"]
    age = int((now - clock.parse(offer["as_of"])).total_seconds() // 60)
    turn = Turn(driver_id=conv.driver_id, agents=None, client_message_id=None, mode="sweep", thread_id=conv.thread_id)
    fields: dict[str, Any] = {}               # the sweep's own fields, written at the end

    if age >= nudge_min and conv.sweep.get("nudged_offer_id") != offer_id:
        text = (f"These options are as of {clock.hhmm(offer['as_of'])} and may go to other trucks. "
                f"Tap Book, or tell me if anything changed.")
        msg_id = add_msg(conn, turn, conv.thread_id, "AGENT", text)
        engine.record_event(conn, "chat.message", facility,
                            {"driver_id": conv.driver_id, "thread_id": conv.thread_id, "message_id": msg_id,
                             "shipment_id": shp["shipment_id"], "text": f"Message to {conv.driver_id}: {text}"})
        fields["nudged_offer_id"], fields["nudged_at"] = offer_id, clock.iso(now)
        turn.step("nudge", offer_id=offer_id, minutes_since_offer=age, message_id=msg_id)
        out.append({"type": "nudge", "thread_id": conv.thread_id, "shipment_id": shp["shipment_id"],
                    "offer_id": offer_id, "message_id": msg_id})

    cur = shp.get("appointment")
    stalled = conv.sweep.get("stalled_card") or {}
    if cur and stalled.get("offer_id") != offer_id:
        cons = Constraints.from_json(json.loads(offer["constraints_json"]))
        chk = engine.check_slot(conn, shp, cur["slot_id"], cons, now=now)
        bad = [x for x in chk.reasons if x["code"] in _UNREACHABLE]
        until = int((clock.parse(cur["start"]) - now).total_seconds() // 60) if cur.get("start") else None
        why = bad[0]["text"].rstrip(".") if bad else None
        if why is None and until is not None and until <= alert_min:
            why = f"it starts in {max(until, 0)} min and the driver has not booked"
        if why:
            if stalled.get("card_id"):  # an older offer's card: this episode replaces it
                engine.resolve_stalled_cards(conn, conv.thread_id, "Driver was shown new options")
            sent = {**conv.sweep, **fields}
            nudge_at = sent.get("nudged_at") if sent.get("nudged_offer_id") == offer_id else None
            card = _stalled_card(conn, conv, shp, offer, json.loads(offer["options_json"]), cur, why, age,
                                 clock.hhmm(nudge_at) if nudge_at else None)
            fields["stalled_card"] = {"card_id": card["card_id"], "offer_id": offer_id}
            turn.step("stalled_card", card_id=card["card_id"], slip_no=card["slip_no"], offer_id=offer_id, reason=why)
            out.append({"type": "card", "thread_id": conv.thread_id, "shipment_id": shp["shipment_id"],
                        "offer_id": offer_id, "card_id": card["card_id"], "slip_no": card["slip_no"]})
    
    if fields:
        st.set_sweep_fields(conv.thread_id, fields)
        write_traces(conn, turn)
    return out


def sweep_idle_offers(conn: sqlite3.Connection, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Ticker step. For each conversation sitting in OFFERED: one chat nudge per offer once its as_of is
    offer_nudge_after_min old, and one STALLED_REQUEST coordinator card per offer when the current slot can no
    longer be used (BEFORE_ETA / SLOT_STARTED / AFTER_LATEST_FINISH) or starts within
    unbooked_alert_before_start_min. Idempotent: repeated sweeps add nothing."""
    now = now or clock.now()
    w = weights()
    nudge_min = int(w.get("offer_nudge_after_min", 10))
    alert_min = int(w.get("unbooked_alert_before_start_min", 30))
    out: list[dict[str, Any]] = []
    for thread_id in store(conn).offered_threads():
        with engine._txn(conn):
            out.extend(_sweep_one(conn, thread_id, now, nudge_min, alert_min))
    return out
