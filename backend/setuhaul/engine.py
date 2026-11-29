"""Scheduling engine: feasibility, ranking, booking, pending expiry, coordinator cards, escalation.

Pure Python over SQLite. No LLM and no HTTP here: the agent and the server call these functions,
and every state change goes through one guarded transaction on the caller's connection.

Booking transaction (eng review A1: appointments only, no hold table)
---------------------------------------------------------------------
book_slot(shipment_id, slot_id, cons, idem_key, actor_driver_id)
  ├─ idem_key seen? ───────────── yes ─► return the stored result (never a second write)
  ├─ shipment.driver_id == actor? ─ no ─► FORBIDDEN (M1)
  ├─ BEGIN IMMEDIATE ──────────── "database is locked" ─► BUSY (retryable, never stored)
  │    ├─ check_slot(...) from base tables + facility_rules (C1 weight, C2 dock events, R4)
  │    │     ├─ only OCCUPIED ─► ROLLBACK ─► SLOT_TAKEN + next ranked alternatives
  │    │     └─ anything else ─► ROLLBACK ─► INFEASIBLE(reason codes) + alternatives
  │    ├─ needs approval (RULE005, start >= last new start time)?
  │    │     yes ─► INSERT PENDING_CONFIRMATION (is_current=0 while an old current exists;
  │    │            the old booking stays current) + APPROVAL_REQUIRED card
  │    │     no  ─► old current ─► CANCELLED, is_current=0, RESCHEDULED_BY_DRIVER
  │    │            INSERT CONFIRMED, is_current=1, replaced_appointment_id = old
  │    ├─ UNIQUE ux_active_appointment_per_slot ─► ROLLBACK (old row restored) ─► SLOT_TAKEN
  │    ├─ event_log rows + idempotency row (same transaction)
  │    └─ COMMIT
  └─ result {status, appointment_id, replaced_appointment_id, slot, reasons, alternatives}

Move for a CRITICAL load (eng review P1, amended 2026-11-28: no separate card kind)
------------------------------------------------------------------------------------
A CRITICAL load is treated like any other driver while a feasible free slot exists (normal options, no card).
It reaches the coordinator only when no feasible slot exists (feasibility includes the latest finish), or when the
driver asks for a person / rejects options. Then escalate() opens the usual NO_FEASIBLE_SLOT / DRIVER_REQUEST card
and attaches the candidate list (nothing is booked: only the driver or a coordinator commits):
   ├─ reference = the truck's own booking if it still fits, else the best FREE feasible slot (or none)
   └─ candidates: every slot the truck physically fits after its ready time (and earlier than the reference; a free
      reference is itself a candidate), free AND booked. Per booked slot, flags:
        holder priority · unloading now (blocks) · at gate · starts in N min · moved today
        · holder pending · held by another CRITICAL load (blocks) · holder's best alternative or NONE (blocks)
        · minutes gained vs lost · fingerprint of the material facts
   The ticker (refresh_critical_cards) redraws the candidates of open cards when their signature changes.
decide_card(approve_move, candidate_slot_id, fingerprint)
   └─ BEGIN IMMEDIATE
        ├─ recompute the candidate; fingerprint differs ─► refresh card ─► REFUSED_STALE
        ├─ blocking flag (unloading, no alternative, other critical) ─► REFUSED
        ├─ truck's own booking (if any) ─► CANCELLED SWAP_BY_COORDINATOR
        ├─ holder   ─► CANCELLED MOVED_BY_COORDINATOR ─► INSERT holder at its alternative
        ├─ INSERT critical at the candidate (MANUAL_OVERRIDE)
        ├─ hard checks for both trucks; any failure or unique-index hit ─► ROLLBACK ─► REFUSED
        └─ notify both drivers, resolve card, COMMIT ─► COMMITTED
"""

from __future__ import annotations

import hashlib
import json
import secrets
import logging
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Iterable

from . import clock, db
from .chat.store import ChatMessage, store as chat_store
from .db import dumps, row, rows
from .rules import FacilityRules, load_facility_rules, weights

log = logging.getLogger("setuhaul.engine")

ACTIVE = ("PENDING_CONFIRMATION", "CONFIRMED", "IN_PROGRESS")
ACTIVE_SQL = "('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')"
CLOSED_SHIPMENT = ("COMPLETED", "CANCELLED")
BLOCKING_EVENTS = ("BREAKDOWN", "MAINTENANCE", "MANUAL_BLOCK")
ETA_PRECEDENCE = ("OPERATIONS_OVERRIDE", "WAREHOUSE_ESTIMATE", "DRIVER_DECLARED", "ORIGINAL_PLAN")
TIMING_CODES = frozenset({"SLOT_STARTED", "BEFORE_ETA", "AFTER_LATEST_FINISH", "OCCUPIED"})
PRIORITY_RANK = {"CRITICAL": 0, "HIGH": 1, "NORMAL": 2, "LOW": 3}
CARD_ACTIONS: dict[str, list[dict[str, Any]]] = {
    "APPROVAL_REQUIRED": [
        {"id": "reject", "label": "Reject", "primary": False},
        {"id": "approve", "label": "Approve", "primary": True},
    ],
    "BOOKING_INVALIDATED": [
        {"id": "keep", "label": "Handle manually", "primary": False},
        {"id": "rebook", "label": "Rebook best slot", "primary": True},
    ],
}
CARD_ACTIONS["STALLED_REQUEST"] = [
    {"id": "resolve", "label": "Mark handled", "primary": False},
    {"id": "reply", "label": "Reply to driver", "primary": True},
]
REPLY_ACTIONS = [
    {"id": "resolve", "label": "Mark resolved", "primary": False},
    {"id": "reply", "label": "Reply to driver", "primary": True},
]
# Cards of a CRITICAL load that carry a candidate list (payload.candidates) and can approve a move.
CRITICAL_CARD_KINDS = ("NO_FEASIBLE_SLOT", "DRIVER_REQUEST")
CRITICAL_ACTIONS = [
    {"id": "resolve", "label": "Mark resolved", "primary": False},
    {"id": "approve_move", "label": "Approve move", "primary": True},
    {"id": "reply", "label": "Reply to driver", "primary": False},
]
# Cards a coordinator can book the truck from ("Book for driver"); never SAFETY.
BOOK_CARD_KINDS = ("NO_FEASIBLE_SLOT", "DRIVER_REQUEST", "AGENT_FAILURE", "STALLED_REQUEST")
BOOK_ACTION = {"id": "book_for_driver", "label": "Book for driver", "primary": False}
DOCK_WORD = {"STANDARD": "standard", "REEFER": "reefer", "HEAVY": "heavy", "ANY": "any"}
EVENT_WORD = {"BREAKDOWN": "breakdown", "MAINTENANCE": "maintenance", "MANUAL_BLOCK": "manual block",
              "CAPACITY_REDUCTION": "capacity reduction", "REOPENED": "reopening"}


# --------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------

def _now(now: datetime | None) -> datetime:
    return now or clock.now()


def _new_id(prefix: str, nbytes: int) -> str:
    return prefix + secrets.token_hex(nbytes).upper()


def _kg(v: int) -> str:
    return f"{v:,} kg"


def _is_busy(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg)


_txn = db.txn      # kept as an alias: scheduler and the chat modules use engine._txn
_log = logging.getLogger(__name__)


def _rollback(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.execute("ROLLBACK")      # chat messages are rows in this transaction, so they roll back with it


def _meta(conn: sqlite3.Connection, key: str) -> str | None:
    r = row(conn, "SELECT value FROM meta WHERE key=?", (key,))
    return r["value"] if r else None


_SOURCE_WORD = {"GATE_CHECKIN": "checked in at gate", "OPERATIONS_OVERRIDE": "operations override",
                "WAREHOUSE_ESTIMATE": "warehouse estimate", "DRIVER_DECLARED": "driver's update",
                "ORIGINAL_PLAN": "original plan"}


# escalate(reason_code) -> plain wording on the coordinator card (title suffix and the leading warn flag). SAFETY and
# NO_FEASIBLE_SLOT keep their own titles and flags.
REASON_WORDS = {
    "AGENT_FAILURE": "the assistant could not process the message",
    "CANCEL_REQUEST": "driver asked to cancel",
    "CONTRADICTORY_DATA": "details don't match our records",
    "DRIVER_REQUEST": "driver asked for the coordinator",
    "OTHER": "driver needs a coordinator",
    "PENALTY_OR_COMPENSATION": "penalty or compensation question",
    "REGULATED_LOAD": "regulated load needs a coordinator",
}
HIGH_REASONS = {"REGULATED_LOAD", "CONTRADICTORY_DATA", "PENALTY_OR_COMPENSATION"}
_PRIORITY_RANK = {"LOW": 0, "NORMAL": 1, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}


def reason_flags(reason_code: str) -> list[dict[str, Any]]:
    """The leading warn flag that states why the case reached a coordinator (none for SAFETY / NO_FEASIBLE_SLOT)."""
    words = REASON_WORDS.get(reason_code)
    return [{"text": f"Reason: {words}", "warn": True}] if words else []


def _reason_flags(search: dict[str, Any], limit: int = 4) -> list[dict[str, Any]]:
    """One flag per distinct hard reason across the rejected slots, first example text, with a count."""
    seen: dict[str, tuple[str, int]] = {}
    for rej in search.get("rejected", []):
        for r in rej["reasons"]:
            text, n = seen.get(r["code"], (r["text"], 0))
            seen[r["code"]] = (text, n + 1)
    order = sorted(seen.items(), key=lambda kv: (kv[0] in TIMING_CODES, -kv[1][1]))
    return [{"text": f"{t} ({n} slots)" if n > 1 else t, "warn": True} for _, (t, n) in order[:limit]]


def _slot_label(dock_code: str, start: str) -> str:
    return f"{dock_code} {clock.hhmm(start)}"


# --------------------------------------------------------------------------------------------
# Constraints and shipments
# --------------------------------------------------------------------------------------------

@dataclass
class Constraints:
    eta: datetime
    confidence: str = "HIGH"
    latest_finish: datetime | None = None
    source: str = "ORIGINAL_PLAN"

    def to_json(self) -> dict[str, Any]:
        return {
            "eta": clock.iso(self.eta),
            "confidence": self.confidence,
            "latest_finish": clock.iso(self.latest_finish) if self.latest_finish else None,
            "source": self.source,
        }

    @staticmethod
    def from_json(d: dict[str, Any]) -> "Constraints":
        eta = d["eta"]
        lf = d.get("latest_finish")
        return Constraints(
            eta=clock.parse(eta) if isinstance(eta, str) else eta,
            confidence=d.get("confidence") or "HIGH",
            latest_finish=(clock.parse(lf) if isinstance(lf, str) else lf) if lf else None,
            source=d.get("source") or "ORIGINAL_PLAN",
        )


def _buffer_min(cons: Constraints) -> int:
    return int(weights()["eta_buffer_min"].get(cons.confidence, 0))


def _ready_at(cons: Constraints) -> datetime:
    return cons.eta + timedelta(minutes=_buffer_min(cons))


_APPT_SQL = f"""
SELECT a.appointment_id, a.shipment_id, a.slot_id, a.appointment_status AS status, a.booked_at,
       a.is_current, a.booking_source, a.replaced_appointment_id, sl.dock_id, dk.dock_code,
       sl.slot_start_ts AS start, sl.slot_end_ts AS end
FROM appointments a
JOIN appointment_slots sl ON sl.slot_id = a.slot_id
JOIN docks dk ON dk.dock_id = sl.dock_id
"""

_APPT_SHP_SQL = (_APPT_SQL.replace("SELECT a.appointment_id", "SELECT s.driver_id, s.destination_facility_id, "
                                                             "a.appointment_id", 1)
                 + " JOIN shipments s ON s.shipment_id = a.shipment_id")


def _appt_out(a: dict[str, Any] | None) -> dict[str, Any] | None:
    if a is None:
        return None
    a["start_hhmm"] = clock.hhmm(a["start"])
    a["end_hhmm"] = clock.hhmm(a["end"])
    return a


def _effective_eta(conn: sqlite3.Connection, shp: dict[str, Any],
                   checkin: dict[str, Any] | None) -> tuple[str, str, str]:
    """(eta, source, confidence): gate check-in fact > override > warehouse > driver > plan."""
    if checkin and checkin.get("gate_in_ts"):
        return checkin["gate_in_ts"], "GATE_CHECKIN", "HIGH"
    for source in ETA_PRECEDENCE:
        r = row(conn, "SELECT declared_eta_ts, confidence_code FROM eta_updates WHERE shipment_id=? "
                      "AND source_type=? ORDER BY created_at DESC, eta_update_id DESC LIMIT 1",
                (shp["shipment_id"], source))
        if r:
            return r["declared_eta_ts"], source, r["confidence_code"]
    return shp["original_eta_ts"], "ORIGINAL_PLAN", "HIGH"


def load_shipment(conn: sqlite3.Connection, shipment_id: str) -> dict[str, Any] | None:
    shp = row(conn, """
        SELECT s.*, s.destination_facility_id AS facility_id, d.driver_name, d.phone AS driver_phone,
               f.facility_name
        FROM shipments s
        JOIN drivers d ON d.driver_id = s.driver_id
        JOIN facilities f ON f.facility_id = s.destination_facility_id
        WHERE s.shipment_id = ?""", (shipment_id,))
    if shp is None:
        return None
    shp["appointment"] = _appt_out(row(
        conn, _APPT_SQL + f" WHERE a.shipment_id=? AND a.is_current=1 AND a.appointment_status IN {ACTIVE_SQL}",
        (shipment_id,)))
    shp["pending_request"] = _appt_out(row(
        conn, _APPT_SQL + " WHERE a.shipment_id=? AND a.is_current=0 "
                          "AND a.appointment_status='PENDING_CONFIRMATION' ORDER BY a.booked_at DESC LIMIT 1",
        (shipment_id,)))
    shp["checkin"] = row(conn, "SELECT gate_in_ts, dock_in_ts, unload_start_ts, unload_end_ts, queue_state, "
                               "queue_position, arrival_state FROM facility_checkins WHERE shipment_id=?",
                         (shipment_id,))
    eta, source, conf = _effective_eta(conn, shp, shp["checkin"])
    shp["eta"], shp["eta_source"], shp["eta_confidence"] = eta, source, conf
    shp["eta_hhmm"] = clock.hhmm(eta)
    return shp


def driver_shipments(conn: sqlite3.Connection, driver_id: str,
                     include_inactive: bool = False) -> list[dict[str, Any]]:
    ids = rows(conn, "SELECT shipment_id, current_status FROM shipments WHERE driver_id=? "
                     "ORDER BY original_eta_ts, shipment_id", (driver_id,))
    out = []
    for r in ids:
        if include_inactive or r["current_status"] not in CLOSED_SHIPMENT:
            shp = load_shipment(conn, r["shipment_id"])
            if shp:
                out.append(shp)
    return out


def default_constraints(conn: sqlite3.Connection, shipment: dict[str, Any]) -> Constraints:
    exc = row(conn, "SELECT latest_acceptable_ts FROM driver_exceptions WHERE shipment_id=? "
                    "AND exception_status NOT IN ('DUPLICATE','CANCELLED') "
                    "ORDER BY reported_at DESC, exception_id DESC LIMIT 1", (shipment["shipment_id"],))
    lf = exc["latest_acceptable_ts"] if exc else None
    return Constraints(eta=clock.parse(shipment["eta"]), confidence=shipment["eta_confidence"],
                       latest_finish=clock.parse(lf) if lf else None, source=shipment["eta_source"])


# --------------------------------------------------------------------------------------------
# Feasibility
# --------------------------------------------------------------------------------------------

@dataclass
class CheckResult:
    reasons: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    needs_approval: bool = False
    approval_reason: str | None = None
    approval_rule_id: str | None = None   # the facility_rules id behind the approval (audit; never shown)

    @property
    def ok(self) -> bool:
        return not self.reasons

    @property
    def codes(self) -> set[str]:
        return {r["code"] for r in self.reasons}

    @property
    def physical(self) -> list[dict[str, Any]]:
        return [r for r in self.reasons if r["code"] not in TIMING_CODES]

    def to_json(self) -> dict[str, Any]:
        return {"reasons": self.reasons, "warnings": self.warnings,
                "needs_approval": self.needs_approval, "approval_reason": self.approval_reason}


_SLOT_SQL = """
SELECT sl.slot_id, sl.facility_id, sl.dock_id, sl.slot_start_ts AS start, sl.slot_end_ts AS end,
       sl.slot_status, sl.block_reason, dk.dock_code, dk.dock_type, dk.supports_refrigerated,
       dk.max_vehicle_weight_kg AS max_kg, dk.dock_status
FROM appointment_slots sl JOIN docks dk ON dk.dock_id = sl.dock_id
"""


@dataclass
class _Ctx:
    """Per-facility facts loaded once for a batch of slot checks."""
    rules: FacilityRules
    events: dict[str, list[dict[str, Any]]]
    active: dict[str, dict[str, Any]]
    docks: list[dict[str, Any]]


def _load_ctx(conn: sqlite3.Connection, facility_id: str) -> _Ctx:
    events: dict[str, list[dict[str, Any]]] = {}
    for e in rows(conn, """SELECT e.* FROM dock_status_events e JOIN docks d ON d.dock_id = e.dock_id
                           WHERE d.facility_id=? ORDER BY e.event_start_ts""", (facility_id,)):
        events.setdefault(e["dock_id"], []).append(e)
    active = {a["slot_id"]: a for a in rows(conn, f"""
        SELECT a.appointment_id, a.slot_id, a.shipment_id, a.appointment_status AS status, s.priority_code
        FROM appointments a JOIN shipments s ON s.shipment_id = a.shipment_id
        JOIN appointment_slots sl ON sl.slot_id = a.slot_id
        WHERE sl.facility_id=? AND a.appointment_status IN {ACTIVE_SQL}""", (facility_id,))}
    docks = rows(conn, "SELECT dock_id, dock_code, dock_type, supports_refrigerated, "
                       "max_vehicle_weight_kg AS max_kg, dock_status FROM docks WHERE facility_id=? "
                       "ORDER BY dock_code", (facility_id,))
    return _Ctx(load_facility_rules(conn, facility_id), events, active, docks)


def _event_window(e: dict[str, Any], dock_events: list[dict[str, Any]]) -> tuple[datetime, datetime | None]:
    """A blocking event ends at its end time or at the first REOPENED event after it starts."""
    start = clock.parse(e["event_start_ts"])
    end = clock.parse(e["event_end_ts"]) if e["event_end_ts"] else None
    for r in dock_events:
        if r["event_type"] == "REOPENED":
            rs = clock.parse(r["event_start_ts"])
            if rs > start and (end is None or rs < end):
                end = rs
    return start, end


def _overlaps(a0: datetime, a1: datetime, b0: datetime, b1: datetime | None) -> bool:
    return a0 < (b1 or datetime.max.replace(tzinfo=a0.tzinfo)) and b0 < a1


def _dock_reasons(rules: FacilityRules, shp: dict[str, Any], dock: dict[str, Any]) -> list[dict[str, Any]]:
    """Checks that depend only on the truck and the dock (type, temperature, weight, status)."""
    out: list[dict[str, Any]] = []
    code, dtype = dock["dock_code"], dock["dock_type"]
    kg = int(shp["load_weight_kg"])
    if dock["dock_status"] != "ACTIVE":
        out.append({"code": "DOCK_INACTIVE",
                    "text": f"{code} is not in service right now ({dock['dock_status'].lower().replace('_', ' ')})."})
    needs_reefer = bool(shp["temperature_control_required"]) or shp["required_dock_type"] == "REEFER"
    if rules.reefer_requires_reefer_dock and needs_reefer and not (dtype == "REEFER" and dock["supports_refrigerated"]):
        out.append({"code": "REEFER_REQUIRED", "rule_id": rules.rule_ids.get("reefer_requires_reefer_dock"),
                    "text": f"This load needs a reefer dock; {code} is a {DOCK_WORD[dtype]} dock."})
    heavy_kg = rules.heavy_dock_above_kg
    if heavy_kg is not None and kg > heavy_kg and dtype != "HEAVY":
        out.append({"code": "HEAVY_REQUIRED", "rule_id": rules.rule_ids.get("heavy_dock_above_kg"),
                    "text": f"{_kg(kg)} needs a heavy dock (over {_kg(heavy_kg)}); "
                            f"{code} is a {DOCK_WORD[dtype]} dock."})
    req = shp["required_dock_type"]
    if req != "ANY" and req != dtype and not any(r["code"] in ("REEFER_REQUIRED", "HEAVY_REQUIRED") for r in out):
        out.append({"code": "DOCK_TYPE_MISMATCH",
                    "text": f"This load is planned for a {DOCK_WORD[req]} dock; {code} is a {DOCK_WORD[dtype]} dock."})
    if kg > int(dock["max_kg"]):
        out.append({"code": "WEIGHT_OVER_DOCK_LIMIT",
                    "text": f"{_kg(kg)} is over {code}'s {_kg(int(dock['max_kg']))} limit."})
    return out


def _check(ctx: _Ctx, shp: dict[str, Any], slot: dict[str, Any], cons: Constraints, now: datetime,
           ignore_occupancy: bool = False, ignore_appointment_ids: Iterable[str] = ()) -> CheckResult:
    res = CheckResult()
    rules = ctx.rules
    code = slot["dock_code"]
    s0, s1 = clock.parse(slot["start"]), clock.parse(slot["end"])
    label = f"{code} at {clock.hhmm(s0)}"

    if slot["facility_id"] != shp["destination_facility_id"]:
        res.reasons.append({"code": "FACILITY_MISMATCH",
                            "text": f"{label} is at a different facility from this load's destination."})
    if slot["slot_status"] != "OPEN":
        why = f" ({slot['block_reason']})" if slot["block_reason"] else ""
        res.reasons.append({"code": "SLOT_NOT_OPEN",
                            "text": f"{label} is {slot['slot_status'].lower()} for booking{why}."})
    res.reasons.extend(_dock_reasons(rules, shp, slot))

    dock_events = ctx.events.get(slot["dock_id"], [])
    for e in dock_events:
        if e["event_type"] not in BLOCKING_EVENTS and e["event_type"] != "CAPACITY_REDUCTION":
            continue
        e0, e1 = _event_window(e, dock_events)
        if not _overlaps(s0, s1, e0, e1):
            continue
        until = f"to {clock.hhmm(e1)}" if e1 else "with no end time yet"
        if e["event_type"] in BLOCKING_EVENTS:
            res.reasons.append({"code": "DOCK_EVENT", "event_id": e["dock_event_id"],
                                "text": f"{code} has a {EVENT_WORD[e['event_type']]} from {clock.hhmm(e0)} "
                                        f"{until} ({e['reason']})."})
        else:
            res.warnings.append({"code": "CAPACITY_REDUCTION", "event_id": e["dock_event_id"],
                                 "text": f"{code} is running slower than normal from {clock.hhmm(e0)} {until} "
                                         f"({e['reason']})."})

    day_open = clock.at_time(s0, *map(int, rules.open_hhmm.split(":")))
    day_close = clock.at_time(s0, *map(int, rules.close_hhmm.split(":")))
    if s0 < day_open or s1 > day_close:
        res.reasons.append({"code": "OUTSIDE_FACILITY_HOURS",
                            "text": f"{code} {clock.hhmm(s0)}–{clock.hhmm(s1)} runs outside facility hours "
                                    f"({rules.open_hhmm}–{rules.close_hhmm})."})

    if s0 < now:
        res.reasons.append({"code": "SLOT_STARTED", "text": f"{label} has already started."})
    ready = _ready_at(cons)
    if s0 < ready:
        extra = ""
        buf = _buffer_min(cons)
        if buf:
            extra = f" (arrival {clock.hhmm(cons.eta)} plus {buf} min because the time is approximate)"
        res.reasons.append({"code": "BEFORE_ETA",
                            "text": f"{label} starts before the truck can be ready at {clock.hhmm(ready)}{extra}."})
    if cons.latest_finish is not None:
        finish = s0 + timedelta(minutes=int(shp["expected_unload_min"]))
        if finish > cons.latest_finish:
            res.reasons.append({"code": "AFTER_LATEST_FINISH",
                                "text": f"Unloading at {label} would finish at {clock.hhmm(finish)}, after the "
                                        f"latest finish of {clock.hhmm(cons.latest_finish)}."})
    if not ignore_occupancy:
        holder = ctx.active.get(slot["slot_id"])
        if (holder and holder["shipment_id"] != shp["shipment_id"]
                and holder["appointment_id"] not in set(ignore_appointment_ids)):
            res.reasons.append({"code": "OCCUPIED", "holder_shipment_id": holder["shipment_id"],
                                "text": f"{label} is already booked by another truck."})

    if rules.last_new_start_hhmm:
        hh, mm = map(int, rules.last_new_start_hhmm.split(":"))
        if s0 >= clock.at_time(s0, hh, mm):
            res.needs_approval = True
            res.approval_rule_id = rules.rule_ids.get("last_new_start_hhmm")
            res.approval_reason = (f"Starts at or after {rules.last_new_start_hhmm}, the last normal start time; "
                                   f"the coordinator must approve it.")
    return res


def _slot(conn: sqlite3.Connection, slot_id: str) -> dict[str, Any] | None:
    return row(conn, _SLOT_SQL + " WHERE sl.slot_id=?", (slot_id,))


def check_slot(conn: sqlite3.Connection, shipment: dict[str, Any], slot: dict[str, Any] | str,
               cons: Constraints, *, now: datetime | None = None, ignore_occupancy: bool = False,
               ignore_appointment_ids: Iterable[str] = ()) -> CheckResult:
    sl = _slot(conn, slot) if isinstance(slot, str) else slot
    if sl is None:
        return CheckResult(reasons=[{"code": "SLOT_NOT_OPEN", "text": "That slot does not exist."}])
    ctx = _load_ctx(conn, sl["facility_id"])
    return _check(ctx, shipment, sl, cons, _now(now), ignore_occupancy, ignore_appointment_ids)


# --------------------------------------------------------------------------------------------
# Ranking (M3) and search
# --------------------------------------------------------------------------------------------

def _min_fit_kg(ctx: _Ctx, shp: dict[str, Any]) -> int | None:
    fits = [int(d["max_kg"]) for d in ctx.docks if not _dock_reasons(ctx.rules, shp, d)]
    return min(fits) if fits else None


def _option(ctx: _Ctx, shp: dict[str, Any], slot: dict[str, Any], cons: Constraints, chk: CheckResult,
            now: datetime, min_fit: int | None) -> dict[str, Any]:
    w = weights()
    r = w["ranking"]
    start = clock.parse(slot["start"])
    ready = max(_ready_at(cons), now)
    appt = shp.get("appointment")
    promised = clock.parse(appt["start"]) if appt else clock.parse(shp["original_eta_ts"])
    wait = max(0, clock.minutes(start - ready))
    late = max(0, clock.minutes(start - promised))
    items: list[tuple[str, float]] = []
    if wait:
        items.append((f"Waits {wait} min after ready", r["w_wait_per_min"] * wait))
    if late:
        items.append((f"{late} min later than the original plan", r["w_late_vs_original_per_min"] * late))
    if chk.warnings:
        items.append(("Dock running slower than normal", r["w_capacity_reduced"]))
    if min_fit is not None and int(slot["max_kg"]) > min_fit:
        items.append(("Uses a larger dock than this load needs", r["w_keep_big_dock"]))
    same_dock = bool(appt and appt["dock_id"] == slot["dock_id"])
    if same_dock:
        items.append(("Same dock as the current booking", r["w_same_dock_bonus"]))
    pri = shp["priority_code"]
    items.append((f"Priority {pri}", -r["w_priority"] * w["priority_weight"].get(pri, 0)))
    breakdown = [{"label": label, "value": round(float(v), 2)} for label, v in items]
    score = round(sum(b["value"] for b in breakdown), 2)

    why = "Starts as soon as you're ready" if wait == 0 else f"Starts {wait} min after you're ready"
    if same_dock:
        why += ", same dock as your booking"
    if chk.warnings:
        why += ", dock running slower than normal"
    if chk.needs_approval:
        why += ", needs coordinator approval"
    return {
        "slot_id": slot["slot_id"], "dock_id": slot["dock_id"], "dock_code": slot["dock_code"],
        "dock_type": slot["dock_type"], "start": slot["start"], "end": slot["end"],
        "start_hhmm": clock.hhmm(slot["start"]), "end_hhmm": clock.hhmm(slot["end"]),
        "score": score, "breakdown": breakdown, "needs_approval": chk.needs_approval,
        "approval_reason": chk.approval_reason, "warnings": chk.warnings, "why": why,
    }


def _search(conn: sqlite3.Connection, shp: dict[str, Any], cons: Constraints, now: datetime,
            limit: int | None, exclude_slot_ids: Iterable[str] = (),
            ignore_appointment_ids: Iterable[str] = ()) -> dict[str, Any]:
    ctx = _load_ctx(conn, shp["destination_facility_id"])
    min_fit = _min_fit_kg(ctx, shp)
    skip = set(exclude_slot_ids)
    if shp.get("appointment"):
        skip.add(shp["appointment"]["slot_id"])
    ignore = tuple(ignore_appointment_ids)
    options, rejected = [], []
    for slot in rows(conn, _SLOT_SQL + " WHERE sl.facility_id=? ORDER BY sl.slot_start_ts, dk.dock_code",
                     (shp["destination_facility_id"],)):
        if slot["slot_id"] in skip:
            continue
        chk = _check(ctx, shp, slot, cons, now, ignore_appointment_ids=ignore)
        if chk.ok:
            options.append(_option(ctx, shp, slot, cons, chk, now, min_fit))
        else:
            rejected.append({"slot_id": slot["slot_id"], "dock_code": slot["dock_code"],
                             "start_hhmm": clock.hhmm(slot["start"]), "reasons": chk.reasons})
    options.sort(key=lambda o: (o["score"], o["start"], o["dock_code"]))
    if limit is None:
        limit = int(weights()["max_options"])
    return {"as_of": clock.iso(now), "as_of_hhmm": clock.hhmm(now), "shipment_id": shp["shipment_id"],
            "constraints": cons.to_json(), "options": options[:limit] if limit else options,
            "total_feasible": len(options), "rejected": rejected}


def search_options(conn: sqlite3.Connection, shipment_id: str, cons: Constraints, *,
                   now: datetime | None = None, limit: int | None = None, exclude_slot_ids: Iterable[str] = (),
                   ignore_appointment_ids: Iterable[str] = ()) -> dict[str, Any]:
    shp = load_shipment(conn, shipment_id)
    if shp is None:
        return {"as_of": clock.iso(_now(now)), "options": [], "rejected": [], "shipment_id": shipment_id,
                "total_feasible": 0, "constraints": cons.to_json()}
    return _search(conn, shp, cons, _now(now), limit, exclude_slot_ids, ignore_appointment_ids)


# --------------------------------------------------------------------------------------------
# Events, notifications, cards
# --------------------------------------------------------------------------------------------

def record_event(conn: sqlite3.Connection, kind: str, facility_id: str | None, payload: dict[str, Any]) -> None:
    sim = 1 if _meta(conn, "sim") == "1" else 0
    with _txn(conn):
        conn.execute("INSERT INTO event_log(ts, kind, facility_id, sim, payload_json) VALUES (?,?,?,?,?)",
                     (clock.iso(clock.now()), kind, facility_id, sim, dumps(payload)))


def notify_driver(conn: sqlite3.Connection, shipment_id: str, text: str) -> dict[str, Any] | None:
    """Agent message into the driver's latest conversation for this load, else a queued WhatsApp."""
    shp = row(conn, "SELECT s.shipment_id, s.driver_id, s.destination_facility_id AS facility_id, d.phone "
                    "FROM shipments s JOIN drivers d ON d.driver_id = s.driver_id WHERE s.shipment_id=?",
              (shipment_id,))
    if shp is None:
        return None
    ts = clock.iso(clock.now())
    with _txn(conn):
        tid = chat_store(conn).latest_thread_for_shipment(shp["driver_id"], shipment_id)
        if tid:
            msg_id = _new_id("MSG-", 5)
            chat_store(conn).append(ChatMessage(msg_id, tid, "AGENT", text, ts, sender_ref="setuhaul-engine"))
            record_event(conn, "chat.message", shp["facility_id"],
                         {"driver_id": shp["driver_id"], "thread_id": tid, "message_id": msg_id,
                          "shipment_id": shipment_id, "text": f"Message to {shp['driver_id']}: {text}"})
            return {"channel": "CHAT", "thread_id": tid, "message_id": msg_id}
        appt = row(conn, f"SELECT appointment_id FROM appointments WHERE shipment_id=? AND is_current=1 "
                         f"AND appointment_status IN {ACTIVE_SQL}", (shipment_id,))
        om_id = _new_id("OM-", 4)
        conn.execute("INSERT INTO operational_messages(operational_message_id, shipment_id, appointment_id, channel, "
                     "sender_address, recipient_address, subject, message_body, sent_at, delivery_status) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (om_id, shipment_id, appt["appointment_id"] if appt else None, "WHATSAPP",
                      "setuhaul-delay-desk", shp["phone"], None, text, ts, "QUEUED"))
        record_event(conn, "chat.message", shp["facility_id"],
                     {"driver_id": shp["driver_id"], "shipment_id": shipment_id, "operational_message_id": om_id,
                      "channel": "WHATSAPP",
                      "text": f"WhatsApp queued to {shp['driver_id']}: {text}"})
        return {"channel": "WHATSAPP", "operational_message_id": om_id}


def _card_view(r: dict[str, Any]) -> dict[str, Any]:
    card = dict(r)
    card["payload"] = json.loads(card.pop("payload_json"))
    card["created_hhmm"] = clock.hhmm(card["created_at"])
    card["resolved_hhmm"] = clock.hhmm(card["resolved_at"]) if card.get("resolved_at") else None
    return card


CASE_MESSAGES = 12  # the last N messages of the conversation shown on a card


def _case_thread(conn: sqlite3.Connection, shp: dict[str, Any] | None, payload: dict[str, Any]) -> str | None:
    """The conversation a card belongs to: the one it names, else the driver's latest one about this load."""
    tid = payload.get("thread_id") or ((payload.get("handoff") or {}).get("transcript") or {}).get("thread_id")
    if tid or shp is None:
        return tid
    tid = chat_store(conn).latest_thread_for_shipment(shp["driver_id"], shp["shipment_id"])
    if tid:
        return tid
    r = row(conn, "SELECT thread_id FROM chat_threads WHERE shipment_id=? ORDER BY opened_at DESC LIMIT 1",
            (shp["shipment_id"],))
    return r["thread_id"] if r else None


def case_header(conn: sqlite3.Connection, card: dict[str, Any]) -> dict[str, Any] | None:
    """The facts every coordinator card carries, whatever its kind: the load and how critical it is (separate from
    the card's own urgency), the driver and their phone, what the driver last said, the arrival and latest finish the
    system worked with, the current booking, what was checked, the suggested action and the recent conversation.
    Built when the card is read, so the conversation and booking are current; the escalation's handoff_json stays
    the snapshot taken at hand-off time. Facility-wide cards (no load, no driver) have none."""
    p = card["payload"]
    handoff = p.get("handoff") or {}
    shp = load_shipment(conn, card["shipment_id"]) if card.get("shipment_id") else None
    driver_id = shp["driver_id"] if shp else handoff.get("driver_id")
    if shp is None and not driver_id:
        return None
    d = row(conn, "SELECT driver_id, driver_name, phone FROM drivers WHERE driver_id=?", (driver_id,)) or {}
    tid = _case_thread(conn, shp, p)
    msgs = chat_store(conn).messages(tid) if tid else []
    said = next((m for m in reversed(msgs) if m.sender == "DRIVER" and not m.is_duplicate), None)

    out: dict[str, Any] = {
        "driver": {"driver_id": driver_id, "name": d.get("driver_name"), "phone": d.get("phone")},
        "thread_id": tid,
        "said": {"text": said.text, "hhmm": clock.hhmm(said.ts)} if said else None,
        "messages": [{"from": m.sender.lower(), "hhmm": clock.hhmm(m.ts), "text": m.text}
                     for m in msgs[-CASE_MESSAGES:]],
        "message_count": len(msgs),
        "reason_code": p.get("reason_code") or handoff.get("reason_code"),
        "suggested": handoff.get("suggested_action"),
    }
    if shp is None:
        return out | {"load": None, "asked": None, "booking": None, "checked": None}

    stored = p.get("constraints") or handoff.get("constraints")   # the no-slot card keeps them in its handoff
    cons = Constraints.from_json(stored) if stored else default_constraints(conn, shp)
    a = shp["appointment"]
    ci = shp.get("checkin") or {}
    search = {"options": handoff.get("options_found"), "rejected": handoff.get("slots_checked")} \
        if "slots_checked" in handoff else None
    out.update({
        "load": {"shipment_id": shp["shipment_id"], "priority": shp["priority_code"],
                 "product": shp["product_category"], "load_kg": shp["load_weight_kg"],
                 "dock_type": shp["required_dock_type"], "customer": shp["customer_name"],
                 "order_reference": shp["order_reference"], "status": shp["current_status"],
                 "at_gate": bool(ci.get("gate_in_ts")), "at_dock": bool(ci.get("dock_in_ts"))},
        "asked": {"arrival_hhmm": clock.hhmm(cons.eta), "source": _SOURCE_WORD.get(cons.source, cons.source),
                  "confidence": cons.confidence,
                  "latest_finish_hhmm": clock.hhmm(cons.latest_finish) if cons.latest_finish else None},
        "booking": ({"dock_code": a["dock_code"], "start_hhmm": a["start_hhmm"], "end_hhmm": a["end_hhmm"],
                     "status": a["status"]} if a else None),
        "checked": ({"options": len(search["options"] or []), "slots_rejected": len(search["rejected"] or []),
                     "reasons": [f["text"] for f in _reason_flags(search, limit=3)]} if search else None),
    })
    return out


def _with_case(conn: sqlite3.Connection, card: dict[str, Any]) -> dict[str, Any]:
    try:
        card["case"] = case_header(conn, card)
    except Exception:  # noqa: BLE001 - a header that cannot be built never hides the card itself
        log.exception("case header failed for %s", card.get("card_id"))
        card["case"] = None
    try:
        _add_book_options(conn, card)
    except Exception:  # noqa: BLE001 - booking help never hides the card itself
        log.exception("book options failed for %s", card.get("card_id"))
    return card


def _get_card(conn: sqlite3.Connection, card_id: str) -> dict[str, Any] | None:
    r = row(conn, "SELECT * FROM coordinator_cards WHERE card_id=?", (card_id,))
    return _with_case(conn, _card_view(r)) if r else None


def open_card(conn: sqlite3.Connection, *, kind: str, priority: str, facility_id: str, shipment_id: str | None,
              title: str, payload: dict[str, Any], appointment_id: str | None = None,
              escalation_id: str | None = None) -> dict[str, Any]:
    payload = dict(payload)
    payload.setdefault("actions", CARD_ACTIONS.get(kind, REPLY_ACTIONS))
    with _txn(conn):
        last = row(conn, "SELECT MAX(CAST(SUBSTR(slip_no, 4) AS INTEGER)) AS n FROM coordinator_cards")
        slip = f"SH-{(last['n'] or 240) + 1:04d}"
        card_id = _new_id("CARD-", 4)
        ts = clock.iso(clock.now())
        conn.execute("INSERT INTO coordinator_cards(card_id, slip_no, kind, priority_code, facility_id, shipment_id, "
                     "appointment_id, escalation_id, title, payload_json, status, created_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (card_id, slip, kind, priority, facility_id, shipment_id, appointment_id, escalation_id,
                      title, dumps(payload), "OPEN", ts))
        record_event(conn, "card.opened", facility_id,
                     {"card_id": card_id, "slip_no": slip, "kind": kind, "priority": priority,
                      "shipment_id": shipment_id, "text": f"{slip} opened: {title}"})
        card = _get_card(conn, card_id)
    assert card is not None
    return card


def _update_card_payload(conn: sqlite3.Connection, card_id: str, payload: dict[str, Any]) -> None:
    conn.execute("UPDATE coordinator_cards SET payload_json=? WHERE card_id=?", (dumps(payload), card_id))


def _resolve_card(conn: sqlite3.Connection, card: dict[str, Any], resolution: str) -> None:
    conn.execute("UPDATE coordinator_cards SET status='RESOLVED', resolution=?, resolved_at=? "
                 "WHERE card_id=? AND status='OPEN'", (resolution, clock.iso(clock.now()), card["card_id"]))
    if card.get("escalation_id"):
        conn.execute("UPDATE escalations SET status='RESOLVED', resolved_at=? WHERE escalation_id=? "
                     "AND status='OPEN'", (clock.iso(clock.now()), card["escalation_id"]))
    record_event(conn, "card.resolved", card["facility_id"],
                 {"card_id": card["card_id"], "slip_no": card["slip_no"], "kind": card["kind"],
                  "shipment_id": card.get("shipment_id"), "resolution": resolution,
                  "text": f"{card['slip_no']} resolved: {resolution}"})


def resolve_stalled_cards(conn: sqlite3.Connection, thread_id: str, resolution: str) -> list[str]:
    """Resolve every open STALLED_REQUEST card of one driver conversation (card.resolved is emitted)."""
    done: list[str] = []
    with _txn(conn):
        for r in rows(conn, "SELECT * FROM coordinator_cards WHERE kind='STALLED_REQUEST' AND status='OPEN'"):
            card = _card_view(r)
            if card["payload"].get("thread_id") == thread_id:
                _resolve_card(conn, card, resolution)
                done.append(card["card_id"])
    return done


def _resolve_cards_for_appt(conn: sqlite3.Connection, appointment_id: str, resolution: str) -> None:
    for r in rows(conn, "SELECT * FROM coordinator_cards WHERE appointment_id=? AND status='OPEN' "
                        "AND kind='APPROVAL_REQUIRED'", (appointment_id,)):
        _resolve_card(conn, _card_view(r), resolution)


def list_cards(conn: sqlite3.Connection, facility_id: str, *, include_resolved: int = 10) -> list[dict[str, Any]]:
    open_cards = [_with_case(conn, _card_view(r)) for r in rows(
        conn, "SELECT * FROM coordinator_cards WHERE facility_id=? AND status='OPEN'", (facility_id,))]
    open_cards.sort(key=lambda c: (PRIORITY_RANK.get(c["priority_code"], 9), c["created_at"], c["slip_no"]))
    resolved = [_card_view(r) for r in rows(
        conn, "SELECT * FROM coordinator_cards WHERE facility_id=? AND status='RESOLVED' "
              "ORDER BY resolved_at DESC, slip_no DESC LIMIT ?", (facility_id, include_resolved))]
    return open_cards + resolved


# --------------------------------------------------------------------------------------------
# Appointment writes
# --------------------------------------------------------------------------------------------

def _cancel_row(conn: sqlite3.Connection, appointment_id: str, reason: str, now: datetime) -> None:
    ts = clock.iso(now)
    conn.execute("UPDATE appointments SET appointment_status='CANCELLED', is_current=0, cancelled_at=?, "
                 "cancellation_reason=?, updated_at=? WHERE appointment_id=?", (ts, reason, ts, appointment_id))


def _insert_appt(conn: sqlite3.Connection, *, shipment_id: str, slot_id: str, status: str, source: str,
                 is_current: int, replaced: str | None, now: datetime, confirmation_ref: str | None = None) -> str:
    appt_id = _new_id("APT", 4)
    ts = clock.iso(now)
    conn.execute("INSERT INTO appointments(appointment_id, shipment_id, slot_id, appointment_status, booking_source, "
                 "is_current, booked_at, confirmed_at, replaced_appointment_id, warehouse_confirmation_ref, "
                 "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (appt_id, shipment_id, slot_id, status, source, is_current, ts,
                  ts if status == "CONFIRMED" else None, replaced, confirmation_ref, ts))
    return appt_id


def _supersede_pending(conn: sqlite3.Connection, shipment_id: str, now: datetime) -> None:
    """A new request replaces any earlier, still-pending reschedule request for the same load."""
    for p in rows(conn, "SELECT appointment_id FROM appointments WHERE shipment_id=? AND is_current=0 "
                        "AND appointment_status='PENDING_CONFIRMATION'", (shipment_id,)):
        _cancel_row(conn, p["appointment_id"], "SUPERSEDED_BY_NEW_REQUEST", now)
        _resolve_cards_for_appt(conn, p["appointment_id"], "Superseded by a newer request")


def _idem_get(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    r = row(conn, "SELECT result_json FROM idempotency_keys WHERE key=?", (key,))
    return json.loads(r["result_json"]) if r else None


def _idem_put(conn: sqlite3.Connection, key: str, result: dict[str, Any]) -> None:
    conn.execute("INSERT OR IGNORE INTO idempotency_keys(key, result_json, created_at) VALUES (?,?,?)",
                 (key, dumps(result), clock.iso(clock.now())))


def _slot_out(slot: dict[str, Any] | None) -> dict[str, Any] | None:
    if slot is None:
        return None
    return {"slot_id": slot["slot_id"], "dock_code": slot["dock_code"], "start": slot["start"], "end": slot["end"],
            "start_hhmm": clock.hhmm(slot["start"]), "end_hhmm": clock.hhmm(slot["end"])}


def _result(status: str, shipment_id: str, slot: dict[str, Any] | None, summary: str, *,
            appointment_id: str | None = None, replaced: str | None = None,
            reasons: list[dict[str, Any]] | None = None, alternatives: list[dict[str, Any]] | None = None,
            ) -> dict[str, Any]:
    return {"status": status, "shipment_id": shipment_id, "appointment_id": appointment_id,
            "replaced_appointment_id": replaced, "slot": _slot_out(slot), "reasons": reasons or [],
            "alternatives": alternatives or [], "summary": summary}


def book_slot(conn: sqlite3.Connection, *, shipment_id: str, slot_id: str, cons: Constraints,
              idem_key: str | None = None, actor_driver_id: str | None = None, source: str = "DRIVER_CHAT",
              now: datetime | None = None, skip_feasibility: bool = False) -> dict[str, Any]:
    now = _now(now)
    key = f"book:{idem_key}" if idem_key else None
    if key and (stored := _idem_get(conn, key)) is not None:
        return {**stored, "replayed": True}

    shp = load_shipment(conn, shipment_id)
    if shp is None or (actor_driver_id is not None and shp["driver_id"] != actor_driver_id):
        if actor_driver_id is not None:
            return _result("FORBIDDEN", shipment_id, None, "This load is not on your account.",
                           reasons=[{"code": "FORBIDDEN", "text": "This load is not on your account."}])
        return _result("INFEASIBLE", shipment_id, None, "That load was not found.",
                       reasons=[{"code": "UNKNOWN_SHIPMENT", "text": "That load was not found."}])
    if shp["current_status"] in CLOSED_SHIPMENT:
        text = f"{shipment_id} is {shp['current_status'].lower()}; there is nothing to book."
        return _result("INFEASIBLE", shipment_id, None, text,
                       reasons=[{"code": "SHIPMENT_CLOSED", "text": text}])

    reason_for_old = "MOVED_BY_COORDINATOR" if source == "MANUAL_OVERRIDE" else "RESCHEDULED_BY_DRIVER"
    outcome: dict[str, Any] | None = None
    failed: tuple[str, dict[str, Any] | None, list[dict[str, Any]]] | None = None
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if _is_busy(exc):
            return _result("BUSY", shipment_id, None, "The booking system is busy. Please try again in a moment.")
        raise
    try:
        if key and (stored := _idem_get(conn, key)) is not None:
            _rollback(conn)
            return {**stored, "replayed": True}
        shp = load_shipment(conn, shipment_id)
        assert shp is not None
        slot = _slot(conn, slot_id)
        cur = shp["appointment"]
        if slot is None:
            _rollback(conn)
            return _result("INFEASIBLE", shipment_id, None, "That slot does not exist.",
                           reasons=[{"code": "SLOT_NOT_OPEN", "text": "That slot does not exist."}])
        label = f"{slot['dock_code']} at {clock.hhmm(slot['start'])}"
        if cur and cur["slot_id"] == slot_id:
            _rollback(conn)
            return _result("ALREADY_BOOKED", shipment_id, slot, f"You already have {label}.",
                           appointment_id=cur["appointment_id"])
        if cur and cur["status"] == "IN_PROGRESS":
            text = "This truck is already unloading, so its booking can't be moved."
            _rollback(conn)
            return _result("INFEASIBLE", shipment_id, slot, text, reasons=[{"code": "UNLOADING_NOW", "text": text}])

        chk = CheckResult() if skip_feasibility else check_slot(conn, shp, slot, cons, now=now)
        if not chk.ok:
            status = "SLOT_TAKEN" if chk.codes == {"OCCUPIED"} else "INFEASIBLE"
            _rollback(conn)
            failed = (status, slot, chk.reasons)
        else:
            # A pending (unconfirmed) current request never blocks a new one: it is replaced.
            old_confirmed = cur if cur and cur["status"] != "PENDING_CONFIRMATION" else None
            replaced = cur["appointment_id"] if cur else None
            _supersede_pending(conn, shipment_id, now)
            if cur and cur["status"] == "PENDING_CONFIRMATION":
                _cancel_row(conn, cur["appointment_id"], reason_for_old, now)
                _resolve_cards_for_appt(conn, cur["appointment_id"], "Replaced by a new booking")
            ev_base = {"shipment_id": shipment_id, "driver_id": shp["driver_id"], "slot_id": slot_id,
                       "dock_code": slot["dock_code"], "start_hhmm": clock.hhmm(slot["start"]), "source": source}
            if chk.needs_approval:
                appt_id = _insert_appt(conn, shipment_id=shipment_id, slot_id=slot_id, status="PENDING_CONFIRMATION",
                                       source=source, is_current=0 if old_confirmed else 1, replaced=replaced,
                                       now=now)
                keep = (f" You keep {old_confirmed['dock_code']} at {old_confirmed['start_hhmm']} until then."
                        if old_confirmed else "")
                summary = f"Requested {label}. {chk.approval_reason}{keep}"
                open_card(conn, kind="APPROVAL_REQUIRED", priority="NORMAL",
                          facility_id=shp["destination_facility_id"], shipment_id=shipment_id,
                          appointment_id=appt_id,
                          title=f"{shipment_id} asks for {label}: needs approval",
                          payload={"facts": f"{shp['product_category']}, {_kg(int(shp['load_weight_kg']))}, "
                                            f"{shp['priority_code']} priority. Asks for {label}.{keep}",
                                   "flags": [{"text": chk.approval_reason, "warn": True}],
                                   "focus_slot_ids": [slot_id],
                                   "details": {"shipment_id": shipment_id, "slot": _slot_out(slot),
                                               "keeps": old_confirmed["appointment_id"] if old_confirmed else None},
                                   "constraints": cons.to_json()})
                record_event(conn, "appointment.pending", shp["destination_facility_id"],
                             {**ev_base, "appointment_id": appt_id,
                              "text": f"{shipment_id} requested {label} (needs approval)"})
                outcome = _result("PENDING_APPROVAL", shipment_id, slot, summary, appointment_id=appt_id,
                                  replaced=replaced, reasons=[], alternatives=[])
            else:
                if old_confirmed:
                    _cancel_row(conn, old_confirmed["appointment_id"], reason_for_old, now)
                    record_event(conn, "appointment.cancelled", shp["destination_facility_id"],
                                 {**ev_base, "appointment_id": old_confirmed["appointment_id"],
                                  "slot_id": old_confirmed["slot_id"], "dock_code": old_confirmed["dock_code"],
                                  "start_hhmm": old_confirmed["start_hhmm"], "reason": reason_for_old,
                                  "text": f"{shipment_id} released {old_confirmed['dock_code']} "
                                          f"{old_confirmed['start_hhmm']}"})
                appt_id = _insert_appt(conn, shipment_id=shipment_id, slot_id=slot_id, status="CONFIRMED",
                                       source=source, is_current=1, replaced=replaced, now=now)
                released = (f" Your earlier {old_confirmed['dock_code']} {old_confirmed['start_hhmm']} slot is "
                            f"released." if old_confirmed else "")
                record_event(conn, "appointment.booked", shp["destination_facility_id"],
                             {**ev_base, "appointment_id": appt_id, "replaced_appointment_id": replaced,
                              "text": f"{shipment_id} booked {label}"})
                outcome = _result("BOOKED", shipment_id, slot,
                                  f"Booked: {slot['dock_code']} at {clock.hhmm(slot['start'])}–"
                                  f"{clock.hhmm(slot['end'])}.{released}",
                                  appointment_id=appt_id, replaced=replaced)
            if key:
                _idem_put(conn, key, outcome)
            conn.execute("COMMIT")
            return outcome
    except sqlite3.IntegrityError as exc:
        _rollback(conn)
        if "slot_id" not in str(exc):
            raise
        failed = ("SLOT_TAKEN", _slot(conn, slot_id), [{"code": "OCCUPIED", "text": "Already booked by another truck."}])
    except sqlite3.OperationalError as exc:
        _rollback(conn)
        if _is_busy(exc):
            return _result("BUSY", shipment_id, None, "The booking system is busy. Please try again in a moment.")
        raise
    except BaseException:
        _rollback(conn)
        raise

    assert failed is not None
    status, slot, reasons = failed
    label = f"{slot['dock_code']} at {clock.hhmm(slot['start'])}" if slot else "That slot"
    if status == "SLOT_TAKEN":
        summary = f"{label} was booked by another truck a moment ago."
    else:
        summary = f"{label} doesn't fit this load: {reasons[0]['text']}"
    alts = search_options(conn, shipment_id, cons, now=now, limit=int(weights()["alternatives_on_taken"]),
                          exclude_slot_ids=(slot_id,))["options"]
    result = _result(status, shipment_id, slot, summary, reasons=reasons, alternatives=alts)
    if key:
        try:
            _idem_put(conn, key, result)
        except sqlite3.OperationalError as exc:
            if not _is_busy(exc):
                raise
    return result


def cancel_appointment(conn: sqlite3.Connection, appointment_id: str, reason: str, *,
                       actor_driver_id: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    now = _now(now)
    with _txn(conn):
        a = row(conn, _APPT_SHP_SQL + " WHERE a.appointment_id=?", (appointment_id,))
        if a is None:
            return {"status": "NOT_FOUND", "appointment_id": appointment_id}
        if actor_driver_id is not None and a["driver_id"] != actor_driver_id:
            return {"status": "FORBIDDEN", "appointment_id": appointment_id}
        if a["status"] not in ("PENDING_CONFIRMATION", "CONFIRMED"):
            return {"status": "NOT_ACTIVE", "appointment_id": appointment_id,
                    "summary": f"That booking is {a['status'].lower().replace('_', ' ')} and can't be cancelled."}
        _cancel_row(conn, appointment_id, reason, now)
        _resolve_cards_for_appt(conn, appointment_id, "Booking cancelled")
        label = _slot_label(a["dock_code"], a["start"])
        record_event(conn, "appointment.cancelled", a["destination_facility_id"],
                     {"appointment_id": appointment_id, "shipment_id": a["shipment_id"], "driver_id": a["driver_id"],
                      "slot_id": a["slot_id"], "dock_code": a["dock_code"], "start_hhmm": clock.hhmm(a["start"]),
                      "reason": reason, "text": f"{a['shipment_id']} cancelled {label} ({reason})"})
    return {"status": "CANCELLED", "appointment_id": appointment_id, "shipment_id": a["shipment_id"],
            "summary": f"Cancelled {label}."}


def expire_pending(conn: sqlite3.Connection, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Expire unconfirmed requests. Only an explicit approval confirms; messages never do (OM004)."""
    now = _now(now)
    w = weights()
    after_booked = timedelta(minutes=int(w["pending_confirmation_expiry_min"]))
    before_start = timedelta(minutes=int(w["pending_expiry_before_start_min"]))
    expired: list[dict[str, Any]] = []
    with _txn(conn):
        pend = rows(conn, _APPT_SHP_SQL + " WHERE a.appointment_status='PENDING_CONFIRMATION' "
                                          "ORDER BY a.booked_at")
        for p in pend:
            deadline = min(clock.parse(p["booked_at"]) + after_booked, clock.parse(p["start"]) - before_start)
            if now < deadline:
                continue
            _cancel_row(conn, p["appointment_id"], "CONFIRMATION_EXPIRED", now)
            _resolve_cards_for_appt(conn, p["appointment_id"], "Expired without confirmation")
            label = f"{p['dock_code']} at {clock.hhmm(p['start'])}"
            kept = row(conn, _APPT_SQL + f" WHERE a.shipment_id=? AND a.is_current=1 "
                                        f"AND a.appointment_status IN {ACTIVE_SQL}", (p["shipment_id"],))
            if kept:
                text = (f"Your request for {label} was not confirmed in time, so it has lapsed. You keep "
                        f"{kept['dock_code']} at {clock.hhmm(kept['start'])}.")
            else:
                text = (f"Your request for {label} was not confirmed in time, so it has lapsed. "
                        f"Reply here and I'll find you another slot.")
            notify_driver(conn, p["shipment_id"], text)
            record_event(conn, "appointment.expired", p["destination_facility_id"],
                         {"appointment_id": p["appointment_id"], "shipment_id": p["shipment_id"],
                          "driver_id": p["driver_id"], "slot_id": p["slot_id"], "dock_code": p["dock_code"],
                          "start_hhmm": clock.hhmm(p["start"]), "deadline": clock.iso(deadline),
                          "text": f"{p['shipment_id']} request for {label} expired (no confirmation by "
                                  f"{clock.hhmm(deadline)})"})
            expired.append({"appointment_id": p["appointment_id"], "shipment_id": p["shipment_id"],
                            "slot_id": p["slot_id"], "deadline": clock.iso(deadline),
                            "kept_appointment_id": kept["appointment_id"] if kept else None})
    return expired


def _pending_card_cons(conn: sqlite3.Connection, appointment_id: str) -> Constraints | None:
    r = row(conn, "SELECT payload_json FROM coordinator_cards WHERE appointment_id=? AND kind='APPROVAL_REQUIRED' "
                  "ORDER BY created_at DESC LIMIT 1", (appointment_id,))
    if r is None:
        return None
    c = json.loads(r["payload_json"]).get("constraints")
    return Constraints.from_json(c) if c else None


def approve_pending(conn: sqlite3.Connection, appointment_id: str, *, coordinator_id: str,
                    now: datetime | None = None) -> dict[str, Any]:
    now = _now(now)
    with _txn(conn):
        p = row(conn, _APPT_SQL + " WHERE a.appointment_id=?", (appointment_id,))
        if p is None:
            return {"status": "NOT_FOUND", "appointment_id": appointment_id}
        if p["status"] != "PENDING_CONFIRMATION":
            return {"status": "REFUSED", "appointment_id": appointment_id,
                    "reason": f"This request is already {p['status'].lower().replace('_', ' ')}."}
        shp = load_shipment(conn, p["shipment_id"])
        assert shp is not None
        cons = _pending_card_cons(conn, appointment_id) or default_constraints(conn, shp)
        chk = check_slot(conn, shp, p["slot_id"], cons, now=now)
        if not chk.ok:
            return {"status": "REFUSED", "appointment_id": appointment_id, "reasons": chk.reasons,
                    "reason": "Not approved: " + chk.reasons[0]["text"]}
        old = shp["appointment"] if shp["appointment"] and shp["appointment"]["appointment_id"] != appointment_id \
            else None
        if old:
            _cancel_row(conn, old["appointment_id"], "RESCHEDULED_BY_DRIVER", now)
        ts = clock.iso(now)
        conn.execute("UPDATE appointments SET appointment_status='CONFIRMED', is_current=1, confirmed_at=?, "
                     "warehouse_confirmation_ref=?, updated_at=?, replaced_appointment_id="
                     "COALESCE(replaced_appointment_id, ?) WHERE appointment_id=?",
                     (ts, coordinator_id, ts, old["appointment_id"] if old else None, appointment_id))
        _resolve_cards_for_appt(conn, appointment_id, f"Approved by {coordinator_id}")
        label = f"{p['dock_code']} at {clock.hhmm(p['start'])}"
        released = f" Your earlier {old['dock_code']} {old['start_hhmm']} slot is released." if old else ""
        notify_driver(conn, p["shipment_id"], f"Confirmed: {label}–{clock.hhmm(p['end'])}.{released}")
        record_event(conn, "appointment.approved", shp["destination_facility_id"],
                     {"appointment_id": appointment_id, "shipment_id": p["shipment_id"], "driver_id": shp["driver_id"],
                      "slot_id": p["slot_id"], "dock_code": p["dock_code"], "start_hhmm": clock.hhmm(p["start"]),
                      "replaced_appointment_id": old["appointment_id"] if old else None,
                      "text": f"{coordinator_id} approved {p['shipment_id']} on {label}"})
    return {"status": "COMMITTED", "appointment_id": appointment_id,
            "replaced_appointment_id": old["appointment_id"] if old else None}


def reject_pending(conn: sqlite3.Connection, appointment_id: str, *, coordinator_id: str,
                   now: datetime | None = None) -> dict[str, Any]:
    now = _now(now)
    with _txn(conn):
        p = row(conn, _APPT_SQL + " WHERE a.appointment_id=?", (appointment_id,))
        if p is None:
            return {"status": "NOT_FOUND", "appointment_id": appointment_id}
        if p["status"] != "PENDING_CONFIRMATION":
            return {"status": "REFUSED", "appointment_id": appointment_id,
                    "reason": f"This request is already {p['status'].lower().replace('_', ' ')}."}
        shp = load_shipment(conn, p["shipment_id"])
        assert shp is not None
        ts = clock.iso(now)
        conn.execute("UPDATE appointments SET appointment_status='REJECTED', is_current=0, cancelled_at=?, "
                     "cancellation_reason='REJECTED_BY_COORDINATOR', updated_at=? WHERE appointment_id=?",
                     (ts, ts, appointment_id))
        _resolve_cards_for_appt(conn, appointment_id, f"Rejected by {coordinator_id}")
        label = f"{p['dock_code']} at {clock.hhmm(p['start'])}"
        kept = shp["appointment"] if shp["appointment"] and shp["appointment"]["appointment_id"] != appointment_id \
            else None
        tail = (f" You keep {kept['dock_code']} at {kept['start_hhmm']}." if kept
                else " Reply here and I'll find you another slot.")
        notify_driver(conn, p["shipment_id"], f"The coordinator could not approve {label}.{tail}")
        record_event(conn, "appointment.rejected", shp["destination_facility_id"],
                     {"appointment_id": appointment_id, "shipment_id": p["shipment_id"], "driver_id": shp["driver_id"],
                      "slot_id": p["slot_id"], "dock_code": p["dock_code"], "start_hhmm": clock.hhmm(p["start"]),
                      "text": f"{coordinator_id} rejected {p['shipment_id']} on {label}"})
    return {"status": "COMMITTED", "appointment_id": appointment_id,
            "kept_appointment_id": kept["appointment_id"] if kept else None}


# --------------------------------------------------------------------------------------------
# Escalation
# --------------------------------------------------------------------------------------------

def _suggest_action(shp: dict[str, Any], search: dict[str, Any]) -> str:
    if search.get("options"):
        o = search["options"][0]
        return f"Offer {o['dock_code']} at {o['start_hhmm']} to the driver, or call them to agree a time."
    codes = {r["code"] for rej in search.get("rejected", []) for r in rej["reasons"]}
    if "DOCK_EVENT" in codes and (shp["temperature_control_required"] or shp["required_dock_type"] == "REEFER"):
        return ("No reefer dock is free after the arrival today. Ask the warehouse to approve an after-hours "
                "reefer start or book the reefer dock first thing tomorrow (08:00).")
    return "No compatible slot today. Call the driver to agree a time tomorrow, or approve an after-hours start."


def escalate(conn: sqlite3.Connection, *, reason_code: str, shipment_id: str, driver_id: str,
             thread_id: str | None, cons: Constraints | None, search: dict[str, Any] | None, summary: str,
             transcript: list[dict[str, Any]] | None, suggested_action: str | None,
             card_kind: str = "NO_FEASIBLE_SLOT", priority: str | None = None) -> dict[str, Any]:
    shp = load_shipment(conn, shipment_id)
    if shp is None:
        raise KeyError(f"unknown shipment {shipment_id}")
    cons = cons or default_constraints(conn, shp)
    if search is None:
        search = search_options(conn, shipment_id, cons)
    if transcript is None and thread_id:
        transcript = chat_store(conn).transcript(thread_id)
    suggested = suggested_action or _suggest_action(shp, search)
    appt = shp["appointment"]
    handoff = {
        "reason_code": reason_code,
        "shipment": {"shipment_id": shipment_id, "order_reference": shp["order_reference"],
                     "customer": shp["customer_name"], "product": shp["product_category"],
                     "load_kg": shp["load_weight_kg"], "required_dock_type": shp["required_dock_type"],
                     "temperature_control": bool(shp["temperature_control_required"]),
                     "priority": shp["priority_code"], "status": shp["current_status"],
                     "expected_unload_min": shp["expected_unload_min"]},
        "driver": {"driver_id": driver_id, "name": shp["driver_name"], "phone": shp["driver_phone"]},
        "contact_phone": shp["driver_phone"],
        "current_appointment": ({"appointment_id": appt["appointment_id"], "slot_id": appt["slot_id"],
                                 "dock_code": appt["dock_code"], "start_hhmm": appt["start_hhmm"],
                                 "end_hhmm": appt["end_hhmm"], "status": appt["status"]} if appt else None),
        "revised_eta": {"eta": cons.to_json()["eta"], "eta_hhmm": clock.hhmm(cons.eta), "source": cons.source,
                        "confidence": cons.confidence},
        "constraints": cons.to_json(),
        "options_found": search.get("options", []),
        "slots_checked": search.get("rejected", []),
        "checked_as_of": search.get("as_of"),
        "summary": summary,
        "transcript": {"thread_id": thread_id, "messages": transcript or []},
        "suggested_action": suggested,
    }
    esc_id = _new_id("ESC-", 4)
    priority = priority or ("CRITICAL" if card_kind == "SAFETY" or shp["priority_code"] == "CRITICAL" else "HIGH")
    if reason_code in HIGH_REASONS and _PRIORITY_RANK.get(priority, 0) < _PRIORITY_RANK["HIGH"]:
        priority = "HIGH"
    title_by_kind = {
        "NO_FEASIBLE_SLOT": f"{shipment_id} · no compatible slot after {clock.hhmm(cons.eta)}",
        "SAFETY": f"{shipment_id} · safety concern from the driver",
    }
    title = title_by_kind.get(card_kind) or f"{shipment_id} · {REASON_WORDS.get(reason_code, reason_code)}"
    with _txn(conn):
        conn.execute("INSERT INTO escalations(escalation_id, shipment_id, driver_id, thread_id, reason_code, "
                     "handoff_json, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (esc_id, shipment_id, driver_id, thread_id, reason_code, dumps(handoff), "OPEN",
                      clock.iso(clock.now())))
        payload = {"facts": f"{summary} {shp['product_category']}, "
                            f"{_kg(int(shp['load_weight_kg']))}, {shp['priority_code']} priority. "
                            f"Ready {clock.hhmm(cons.eta)} ({_SOURCE_WORD.get(cons.source, cons.source)}, "
                            f"{cons.confidence.lower()} confidence). Driver {shp['driver_name']}, "
                            f"{shp['driver_phone']}.",
                   "reason_code": reason_code,
                   "flags": reason_flags(reason_code) + _reason_flags(search)
                            + [{"text": f"Suggested: {suggested}"}],
                   "focus_slot_ids": [appt["slot_id"]] if appt else [],
                   "thread_id": thread_id, "handoff": handoff}
        if shp["priority_code"] == "CRITICAL" and card_kind in CRITICAL_CARD_KINDS:
            # A critical load reaches the coordinator with the berths it could take (free and booked); nothing books.
            fields = _critical_card_fields(conn, shp, cons, clock.now())
            if not fields["candidates"]:
                payload["flags"].append({"text": "No berth fits this truck after its ready time.", "warn": True})
            elif not any(c["approvable"] for c in fields["candidates"]):
                payload["flags"].append({"text": "Every berth is blocked by a hard check.", "warn": True})
            payload.update({**fields, "focus_slot_ids": list(dict.fromkeys(
                payload["focus_slot_ids"] + fields["focus_slot_ids"])), "actions": CRITICAL_ACTIONS})
        card = open_card(conn, kind=card_kind, priority=priority, facility_id=shp["destination_facility_id"],
                         shipment_id=shipment_id, escalation_id=esc_id, title=title, payload=payload)
    return {"escalation_id": esc_id, "card": card, "handoff": handoff}


# --------------------------------------------------------------------------------------------
# CRITICAL requests and swaps (P1)
# --------------------------------------------------------------------------------------------

def _holder_facts(conn: sqlite3.Connection, slot_id: str) -> dict[str, Any] | None:
    return row(conn, f"""
        SELECT a.appointment_id, a.shipment_id, a.appointment_status AS status, a.replaced_appointment_id,
               s.priority_code, s.driver_id, s.product_category, s.load_weight_kg,
               fc.gate_in_ts, fc.dock_in_ts, fc.unload_end_ts
        FROM appointments a JOIN shipments s ON s.shipment_id = a.shipment_id
        LEFT JOIN facility_checkins fc ON fc.shipment_id = a.shipment_id
        WHERE a.slot_id=? AND a.appointment_status IN {ACTIVE_SQL}""", (slot_id,))


def _moved_today(conn: sqlite3.Connection, shipment_id: str, now: datetime) -> bool:
    day = clock.iso(now)[:10]
    r = row(conn, "SELECT COUNT(*) AS n FROM appointments WHERE shipment_id=? AND appointment_status='CANCELLED' "
                  "AND SUBSTR(COALESCE(cancelled_at, updated_at), 1, 10)=?", (shipment_id, day))
    return bool(r and r["n"])


def _fingerprint(facts: dict[str, Any]) -> str:
    return hashlib.sha1(dumps(facts).encode()).hexdigest()[:16]


_PHYSICAL_CODES = frozenset({"DOCK_TYPE_MISMATCH", "REEFER_REQUIRED", "HEAVY_REQUIRED", "WEIGHT_OVER_DOCK_LIMIT",
                             "DOCK_INACTIVE", "FACILITY_MISMATCH"})
_PAST_CODES = frozenset({"SLOT_STARTED", "BEFORE_ETA"})
_BLOCKED_CODES = frozenset({"DOCK_EVENT", "SLOT_NOT_OPEN"})
_LATE_CODES = frozenset({"AFTER_LATEST_FINISH", "OUTSIDE_FACILITY_HOURS"})


def _no_alternative_text(hid: str, cons: "Constraints", search: dict[str, Any]) -> str:
    """Why a holder has nowhere to go, so the coordinator can tell a full dock from a tight deadline. Counts the
    slots the holder could physically use after its ready time, by what rules each out (late, taken, blocked)."""
    lf = clock.hhmm(cons.latest_finish) if cons.latest_finish else None
    late = taken = blocked = other = 0
    for rej in search.get("rejected", []):
        codes = {r["code"] for r in rej["reasons"]}
        if codes & _PHYSICAL_CODES or codes & _PAST_CODES:
            continue
        if codes & _LATE_CODES:
            late += 1
        elif "OCCUPIED" in codes:
            taken += 1
        elif codes & _BLOCKED_CODES:
            blocked += 1
        else:
            other += 1
    head = f"{hid} has no other slot that fits today: ready {clock.hhmm(cons.eta)}"
    head += f", must finish by {lf}" if lf else ""
    n = late + taken + blocked + other
    if n == 0:
        return f"{head}; no compatible dock has a slot after that."
    parts = [f"{taken} taken" if taken else "", f"{blocked} on a blocked dock" if blocked else "",
             (f"{late} end after {lf}" if lf else f"{late} outside facility hours") if late else "",
             f"{other} ruled out by another rule" if other else ""]
    return f"{head}; of the {n} compatible slots after that, " + ", ".join(x for x in parts if x) + "."


def _candidates(conn: sqlite3.Connection, shp: dict[str, Any], cons: Constraints, now: datetime,
                fallback: dict[str, Any] | None) -> list[dict[str, Any]]:
    w = weights()
    soon = int(w["critical_starts_soon_min"])
    ctx = _load_ctx(conn, shp["destination_facility_id"])
    fb_start = clock.parse(fallback["start"]) if fallback else None
    fb_id = fallback.get("appointment_id") if fallback else None
    # A reference that is only the best free option (nothing booked) is itself a candidate: approving it is how the
    # coordinator books the critical truck there. A reference that is the truck's own booking is not.
    free_ref = bool(fallback) and not fb_id
    out: list[dict[str, Any]] = []
    for slot in rows(conn, _SLOT_SQL + " WHERE sl.facility_id=? ORDER BY sl.slot_start_ts, dk.dock_code",
                     (shp["destination_facility_id"],)):
        is_ref = bool(fallback) and slot["slot_id"] == fallback["slot_id"]
        if is_ref and not free_ref:
            continue
        start = clock.parse(slot["start"])
        if fb_start is not None and start >= fb_start and not is_ref:
            continue
        chk = _check(ctx, shp, slot, cons, now, ignore_occupancy=True)
        if not chk.ok:
            continue
        holder = _holder_facts(conn, slot["slot_id"])
        if holder and holder["shipment_id"] == shp["shipment_id"]:
            continue
        flags: list[dict[str, str]] = []
        gained = clock.minutes(fb_start - start) if fb_start else None
        alt: dict[str, Any] | None = None
        lost: int | None = None
        starts_in = clock.minutes(start - now)
        if holder:
            hid = holder["shipment_id"]
            hp = holder["priority_code"]
            level = "warn" if PRIORITY_RANK.get(hp, 9) <= PRIORITY_RANK.get(shp["priority_code"], 9) else "info"
            flags.append({"code": "HOLDER_PRIORITY", "level": level, "text": f"Booked by {hid} ({hp} priority)"})
            if hp == "CRITICAL":
                flags.append({"code": "HOLDER_CRITICAL", "level": "block", "text": "Held by another critical load"})
            if holder["status"] == "IN_PROGRESS" or (holder["dock_in_ts"] and not holder["unload_end_ts"]):
                flags.append({"code": "UNLOADING", "level": "block", "text": f"{hid} is unloading now"})
            elif holder["gate_in_ts"]:
                flags.append({"code": "AT_GATE", "level": "warn",
                              "text": f"{hid} checked in at the gate {clock.hhmm(holder['gate_in_ts'])}"})
            if starts_in < soon:
                flags.append({"code": "STARTS_SOON", "level": "warn", "text": f"Starts in {starts_in} min"})
            if _moved_today(conn, hid, now):
                flags.append({"code": "MOVED_TODAY", "level": "warn", "text": f"{hid} was already moved today"})
            if holder["status"] == "PENDING_CONFIRMATION":
                flags.append({"code": "HOLDER_PENDING", "level": "info", "text": f"{hid}'s booking is still pending"})
            hshp = load_shipment(conn, hid)
            assert hshp is not None
            hcons = default_constraints(conn, hshp)
            hsearch = _search(conn, hshp, hcons, now, 1,
                              exclude_slot_ids=(slot["slot_id"],),
                              ignore_appointment_ids=(fb_id,) if fb_id else ())
            if hsearch["options"]:
                o = hsearch["options"][0]
                alt = {k: o[k] for k in ("slot_id", "dock_code", "start", "end", "start_hhmm", "end_hhmm")}
                lost = clock.minutes(clock.parse(o["start"]) - start)
                flags.append({"code": "HOLDER_ALTERNATIVE", "level": "info",
                              "text": f"{hid} can move to {o['dock_code']} {o['start_hhmm']} "
                                      f"({lost:+d} min for them)"})
            else:
                flags.append({"code": "NO_ALTERNATIVE", "level": "block",
                              "text": _no_alternative_text(hid, hcons, hsearch)})
        for f in flags:
            f["warn"] = f["level"] in ("warn", "block")
        blocks = [f for f in flags if f["level"] == "block"]
        facts = {"slot_id": slot["slot_id"], "free": holder is None, "fallback": fb_id,
                 "eta": cons.to_json()["eta"],
                 "holder": ({k: holder[k] for k in ("appointment_id", "shipment_id", "status", "gate_in_ts",
                                                    "dock_in_ts", "unload_end_ts")} if holder else None),
                 "alt": alt["slot_id"] if alt else None}
        out.append({
            "slot_id": slot["slot_id"], "dock_code": slot["dock_code"], "start": slot["start"], "end": slot["end"],
            "start_hhmm": clock.hhmm(slot["start"]), "end_hhmm": clock.hhmm(slot["end"]),
            "free": holder is None, "starts_in_min": starts_in, "minutes_gained": gained, "minutes_lost": lost,
            "holder": ({"shipment_id": holder["shipment_id"], "appointment_id": holder["appointment_id"],
                        "status": _holder_status(holder["status"]), "priority": holder["priority_code"],
                        "driver_id": holder["driver_id"], "product": holder["product_category"],
                        "load_kg": holder["load_weight_kg"]} if holder else None),
            "holder_alternative": alt, "flags": flags, "warnings": chk.warnings,
            "needs_approval": chk.needs_approval,
            "approvable": not blocks,
            "not_approvable_reason": blocks[0]["text"] if blocks else None,
            "fingerprint": _fingerprint(facts),
        })
    return out


def _critical_reference(conn: sqlite3.Connection, shp: dict[str, Any], cons: Constraints,
                        now: datetime) -> dict[str, Any] | None:
    """What a CRITICAL card's candidates are measured against, without booking anything: the truck's own
    booking if it still fits, else the best free option (preferring one that needs no approval)."""
    cur = shp["appointment"]
    if cur and cur["status"] != "PENDING_CONFIRMATION" and check_slot(conn, shp, cur["slot_id"], cons, now=now).ok:
        return {**cur, "kind": "CURRENT_BOOKING"}
    opts = _search(conn, shp, cons, now, 0)["options"]
    free = [o for o in opts if not o["needs_approval"]] or opts
    if not free:
        return None
    o = free[0]
    return {"kind": "FREE_OPTION", "appointment_id": None, "status": None,
            **{k: o[k] for k in ("slot_id", "dock_code", "start", "end", "start_hhmm", "end_hhmm")}}


def critical_candidates(conn: sqlite3.Connection, shipment_id: str, cons: Constraints, *,
                        now: datetime | None = None) -> list[dict[str, Any]]:
    now = _now(now)
    shp = load_shipment(conn, shipment_id)
    if shp is None:
        return []
    return _candidates(conn, shp, cons, now, _critical_reference(conn, shp, cons, now))


def _critical_fields(shp: dict[str, Any], cons: Constraints, ref: dict[str, Any] | None,
                     candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """The candidate-list fields a CRITICAL load's NO_FEASIBLE_SLOT / DRIVER_REQUEST card carries, merged into
    the card's payload (on open, on a ticker redraw and on a stale refusal)."""
    booked = ref if ref and ref.get("appointment_id") else None
    return {
        "focus_slot_ids": [c["slot_id"] for c in candidates if not ref or c["slot_id"] != ref["slot_id"]]
        + ([ref["slot_id"]] if ref else []),
        "fallback_slot_id": ref["slot_id"] if ref else None,
        "reference": ({k: ref.get(k) for k in ("kind", "appointment_id", "slot_id", "dock_code", "start_hhmm",
                                                "end_hhmm", "status")} if ref else None),
        "fallback": ({"appointment_id": booked["appointment_id"], "slot_id": booked["slot_id"],
                      "dock_code": booked["dock_code"], "start_hhmm": booked["start_hhmm"],
                      "end_hhmm": booked["end_hhmm"], "status": booked["status"]} if booked else None),
        "constraints": cons.to_json(),
        "candidates": candidates,
        "signature": _critical_signature(ref, candidates),
        "checked_as_of": clock.iso(clock.now()),
    }


def _critical_signature(ref: dict[str, Any] | None, candidates: list[dict[str, Any]]) -> str:
    """What a coordinator would see change on the card: the reference slot and each candidate's material facts."""
    return dumps({"ref": [ref.get("slot_id"), ref.get("appointment_id")] if ref else None,
                  "cands": [[c["slot_id"], c["fingerprint"], c["approvable"]] for c in candidates]})


def _critical_card_fields(conn: sqlite3.Connection, shp: dict[str, Any], cons: Constraints,
                          now: datetime) -> dict[str, Any]:
    ref = _critical_reference(conn, shp, cons, now)
    return _critical_fields(shp, cons, ref, _candidates(conn, shp, cons, now, ref))


def refresh_critical_cards(conn: sqlite3.Connection, facility_id: str, *,
                           now: datetime | None = None) -> list[str]:
    """Ticker: redraw the candidates of every open critical NO_FEASIBLE_SLOT / DRIVER_REQUEST card whose picture
    changed since it was drawn (another truck booked or released a slot, a dock event, time passing into the
    freeze window). Uses the constraints the card was built with. Books nothing and opens no card. Returns the
    refreshed card ids."""
    now = _now(now)
    done: list[str] = []
    for r in rows(conn, "SELECT * FROM coordinator_cards WHERE facility_id=? AND status='OPEN' "
                        "AND kind IN ('NO_FEASIBLE_SLOT','DRIVER_REQUEST')", (facility_id,)):
        card = _card_view(r)
        p = card["payload"]
        if "candidates" not in p:
            continue
        shp = load_shipment(conn, card["shipment_id"]) if card.get("shipment_id") else None
        if shp is None or shp["current_status"] in CLOSED_SHIPMENT:
            continue
        cons = Constraints.from_json(p["constraints"]) if p.get("constraints") else default_constraints(conn, shp)
        fields = _critical_card_fields(conn, shp, cons, now)
        if fields["signature"] == p.get("signature"):
            continue
        with _txn(conn):
            _update_card_payload(conn, card["card_id"], {**p, **fields})
            record_event(conn, "card.updated", facility_id,
                         {"card_id": card["card_id"], "shipment_id": shp["shipment_id"],
                          "text": f"{card['slip_no']} refreshed for {shp['shipment_id']}: berths changed"})
        done.append(card["card_id"])
    return done


def _stale_reason(old: dict[str, Any] | None, new: dict[str, Any] | None, label: str) -> str:
    if new is None:
        return f"Not committed: {label} no longer fits this truck."
    changes: list[str] = []
    old_codes = {f["code"]: f for f in (old or {}).get("flags", [])}
    oh, nh = (old or {}).get("holder"), new.get("holder")
    if (oh or {}).get("appointment_id") != (nh or {}).get("appointment_id"):
        changes.append(f"{label} is now booked by {nh['shipment_id']}" if nh else f"{label} is now free")
    for f in new["flags"]:
        if f["code"] in ("AT_GATE", "UNLOADING", "NO_ALTERNATIVE", "MOVED_TODAY") and f["code"] not in old_codes:
            changes.append(f["text"])
    oa, na = (old or {}).get("holder_alternative"), new.get("holder_alternative")
    if oa and na and oa["slot_id"] != na["slot_id"]:
        changes.append(f"{nh['shipment_id'] if nh else 'The holder'}'s best alternative is now "
                       f"{na['dock_code']} {na['start_hhmm']}")
    if not changes:
        changes.append(f"the situation on {label} changed since this card was prepared")
    return "Not committed: " + "; ".join(changes)


def _execute_swap(conn: sqlite3.Connection, card: dict[str, Any], candidate_slot_id: str, fingerprint: str | None,
                  coordinator_id: str, now: datetime) -> dict[str, Any]:
    payload = card["payload"]
    old_cand = next((c for c in payload.get("candidates", []) if c["slot_id"] == candidate_slot_id), None)
    conn.execute("BEGIN IMMEDIATE")
    try:
        shp = load_shipment(conn, card["shipment_id"])
        assert shp is not None
        cons = Constraints.from_json(payload["constraints"])
        fallback = shp["appointment"]  # the truck's own booking, released if the move commits
        ref = _critical_reference(conn, shp, cons, now)
        cands = _candidates(conn, shp, cons, now, ref)
        new_cand = next((c for c in cands if c["slot_id"] == candidate_slot_id), None)
        label = (f"{new_cand['dock_code']} {new_cand['start_hhmm']}" if new_cand
                 else f"{old_cand['dock_code']} {old_cand['start_hhmm']}" if old_cand else candidate_slot_id)
        if new_cand is None or new_cand["fingerprint"] != fingerprint:
            new_payload = {**payload, **_critical_fields(shp, cons, ref, cands)}
            reason = _stale_reason(old_cand, new_cand, label)
            new_payload["last_refusal"] = reason
            _update_card_payload(conn, card["card_id"], new_payload)
            record_event(conn, "card.updated", card["facility_id"],
                         {"card_id": card["card_id"], "shipment_id": card["shipment_id"], "text": reason})
            conn.execute("COMMIT")
            return {"status": "REFUSED_STALE", "reason": reason, "card": _get_card(conn, card["card_id"])}
        blocks = [f for f in new_cand["flags"] if f["level"] == "block"]
        if blocks:
            _rollback(conn)
            return {"status": "REFUSED", "reason": "Not committed: " + blocks[0]["text"] + ".",
                    "card": _get_card(conn, card["card_id"])}

        holder = new_cand["holder"]
        alt = new_cand["holder_alternative"]
        slot = _slot(conn, candidate_slot_id)
        assert slot is not None
        # Hard rules for every truck that moves, against the state after the other moves.
        ignore_for_critical = (holder["appointment_id"],) if holder else ()
        chk = check_slot(conn, shp, slot, cons, now=now, ignore_appointment_ids=ignore_for_critical)
        failures = list(chk.reasons)
        hshp = None
        if holder:
            hshp = load_shipment(conn, holder["shipment_id"])
            assert hshp is not None and alt is not None
            hchk = check_slot(conn, hshp, alt["slot_id"], default_constraints(conn, hshp), now=now,
                              ignore_appointment_ids=(fallback["appointment_id"],) if fallback else ())
            failures += hchk.reasons
        if failures:
            _rollback(conn)
            return {"status": "REFUSED", "reason": "Not committed: " + failures[0]["text"],
                    "card": _get_card(conn, card["card_id"])}

        if fallback:
            _cancel_row(conn, fallback["appointment_id"], "SWAP_BY_COORDINATOR", now)
        holder_new = None
        if holder and hshp is not None and alt is not None:
            _cancel_row(conn, holder["appointment_id"], "MOVED_BY_COORDINATOR", now)
            holder_new = _insert_appt(conn, shipment_id=holder["shipment_id"], slot_id=alt["slot_id"],
                                      status="CONFIRMED", source="MANUAL_OVERRIDE", is_current=1,
                                      replaced=holder["appointment_id"], now=now, confirmation_ref=coordinator_id)
        critical_new = _insert_appt(conn, shipment_id=shp["shipment_id"], slot_id=candidate_slot_id,
                                    status="CONFIRMED", source="MANUAL_OVERRIDE", is_current=1,
                                    replaced=fallback["appointment_id"] if fallback else None, now=now,
                                    confirmation_ref=coordinator_id)
        fb_text = f" Your {fallback['dock_code']} {fallback['start_hhmm']} slot is released." if fallback else ""
        notify_driver(conn, shp["shipment_id"],
                      f"Good news: the coordinator moved you to {slot['dock_code']} at {clock.hhmm(slot['start'])}–"
                      f"{clock.hhmm(slot['end'])}.{fb_text}")
        if holder and alt:
            notify_driver(conn, holder["shipment_id"],
                          f"The Jaipur coordinator moved your booking from {slot['dock_code']} "
                          f"{clock.hhmm(slot['start'])} to {alt['dock_code']} {alt['start_hhmm']}–{alt['end_hhmm']} "
                          f"to make room for an urgent load. Sorry for the change; your new slot is confirmed.")
        resolution = (f"{coordinator_id} moved {shp['shipment_id']} to {label}"
                      + (f" and {holder['shipment_id']} to {alt['dock_code']} {alt['start_hhmm']}" if holder and alt
                         else ""))
        record_event(conn, "swap.committed", card["facility_id"],
                     {"card_id": card["card_id"], "shipment_id": shp["shipment_id"], "driver_id": shp["driver_id"],
                      "appointment_id": critical_new, "slot_id": candidate_slot_id,
                      "holder_shipment_id": holder["shipment_id"] if holder else None,
                      "holder_driver_id": holder["driver_id"] if holder else None,
                      "holder_appointment_id": holder_new, "holder_slot_id": alt["slot_id"] if alt else None,
                      "released_appointment_id": fallback["appointment_id"] if fallback else None,
                      "text": resolution})
        if holder and alt and hshp is not None:
            record_event(conn, "appointment.moved", card["facility_id"],
                         {"appointment_id": holder_new, "shipment_id": holder["shipment_id"],
                          "driver_id": holder["driver_id"], "slot_id": alt["slot_id"], "dock_code": alt["dock_code"],
                          "start_hhmm": alt["start_hhmm"], "replaced_appointment_id": holder["appointment_id"],
                          "text": f"{holder['shipment_id']} moved to {alt['dock_code']} {alt['start_hhmm']}"})
        _resolve_card(conn, card, resolution)
        conn.execute("COMMIT")
    except sqlite3.IntegrityError as exc:
        _rollback(conn)
        return {"status": "REFUSED", "reason": f"Not committed: another booking landed on the same slot ({exc}).",
                "card": _get_card(conn, card["card_id"])}
    except BaseException:
        _rollback(conn)
        raise
    return {"status": "COMMITTED", "appointment_id": critical_new, "holder_appointment_id": holder_new,
            "reason": resolution, "card": _get_card(conn, card["card_id"])}


def _book_constraints(conn: sqlite3.Connection, card: dict[str, Any], shp: dict[str, Any], *,
                      ignore_finish: bool = False) -> Constraints:
    """The constraints the card's search used (payload, else the hand-off's, else the load's defaults). With
    ignore_finish only the driver's finish-by is dropped; every hard check still applies."""
    p = card["payload"]
    stored = p.get("constraints") or (p.get("handoff") or {}).get("constraints")
    cons = Constraints.from_json(stored) if stored else default_constraints(conn, shp)
    return replace(cons, latest_finish=None) if ignore_finish else cons


def _book_option_view(o: dict[str, Any]) -> dict[str, Any]:
    flags = [{"text": w["text"], "warn": True} for w in o["warnings"]]
    if o["needs_approval"]:
        flags.append({"text": o["approval_reason"] or "Needs approval", "warn": True})
    return {"slot_id": o["slot_id"], "dock_code": o["dock_code"], "start_hhmm": o["start_hhmm"],
            "end_hhmm": o["end_hhmm"], "needs_approval": o["needs_approval"], "flags": flags}


def book_options(conn: sqlite3.Connection, card: dict[str, Any], *, ignore_finish: bool = False,
                 now: datetime | None = None) -> dict[str, Any] | None:
    """Fresh slots the card's truck can use now (None when the card has no load or is a kind that cannot book)."""
    if card["kind"] not in BOOK_CARD_KINDS or not card.get("shipment_id"):
        return None
    shp = load_shipment(conn, card["shipment_id"])
    if shp is None or shp["current_status"] in CLOSED_SHIPMENT:
        return None
    cons = _book_constraints(conn, card, shp, ignore_finish=ignore_finish)
    res = search_options(conn, shp["shipment_id"], cons, now=now)
    return {"ignore_finish": ignore_finish, "as_of": res["as_of"], "as_of_hhmm": res["as_of_hhmm"],
            "constraints": res["constraints"], "options": [_book_option_view(o) for o in res["options"]]}


def _add_book_options(conn: sqlite3.Connection, card: dict[str, Any]) -> None:
    """Read-time: an open non-critical card that can book carries fresh book_options and the action (not stored)."""
    p = card["payload"]
    if card["status"] != "OPEN" or "candidates" in p:
        return
    res = book_options(conn, card)
    if res is None:
        return
    p["book_options"] = res["options"]
    p["book_as_of_hhmm"] = res["as_of_hhmm"]
    if not any(a["id"] == "book_for_driver" for a in p.get("actions", [])):
        p["actions"] = [*p.get("actions", []), BOOK_ACTION]


def _book_for_driver(conn: sqlite3.Connection, card: dict[str, Any], slot_id: str | None, ignore_finish: bool,
                     coordinator_id: str, now: datetime) -> dict[str, Any]:
    """A coordinator books this card's truck (only this load) on a slot it can use now. Same path as the driver's
    own booking (book_slot: every hard check, BEGIN IMMEDIATE, unique indexes). Only the driver's finish-by can be
    waived, and only when the coordinator says the driver agreed. A slot that needs approval (RULE005) is refused:
    the coordinator books it through the normal request-and-approve path, never around it."""
    def refuse(reason: str) -> dict[str, Any]:
        fresh = _get_card(conn, card["card_id"]) or card
        opts = book_options(conn, fresh, ignore_finish=ignore_finish, now=now)
        return {"status": "REFUSED", "reason": reason, "card": fresh,
                "book_options": opts["options"] if opts else []}

    if not slot_id:
        return refuse("Pick a slot first.")
    shp = load_shipment(conn, card["shipment_id"]) if card.get("shipment_id") else None
    if shp is None or shp["current_status"] in CLOSED_SHIPMENT:
        return refuse("There is no open load to book on this card.")
    cons = _book_constraints(conn, card, shp, ignore_finish=ignore_finish)
    slot = _slot(conn, slot_id)
    if slot is None or slot["facility_id"] != card["facility_id"]:
        return refuse("That slot does not exist at this facility.")
    chk = check_slot(conn, shp, slot, cons, now=now)
    if chk.ok and chk.needs_approval:
        return refuse(f"Not booked: {chk.approval_reason or 'this slot needs approval'}.")
    idem = f"coord:{card['card_id']}:{slot_id}:{int(ignore_finish)}"
    res = book_slot(conn, shipment_id=shp["shipment_id"], slot_id=slot_id, cons=cons, idem_key=idem,
                    source="MANUAL_OVERRIDE", now=now)
    if res["status"] != "BOOKED":
        if not res.get("replayed"):
            with _txn(conn):   # a refusal is not remembered: the slot may be free again on the next try
                conn.execute("DELETE FROM idempotency_keys WHERE key=?", (f"book:{idem}",))
        if res["status"] == "PENDING_APPROVAL":  # raced into the approval band: its own card handles it
            return {"status": "PENDING_APPROVAL", "reason": res["summary"], "card": _get_card(conn, card["card_id"])}
        return refuse("Not booked: " + res["summary"])
    s = res["slot"]
    if not res.get("replayed"):
        with _txn(conn):
            agreed = " (finish time agreed with the coordinator)" if ignore_finish else ""
            notify_driver(conn, shp["shipment_id"],
                          f"The coordinator booked you on {s['dock_code']} {s['start_hhmm']}–{s['end_hhmm']}.{agreed}")
            tid = _case_thread(conn, shp, card["payload"])
            st = chat_store(conn).load(tid) if tid else None
            if st is not None and st.driver_id == shp["driver_id"]:
                st.stage = "CONFIRMED"
                st.data.pop("offer_id", None)
                chat_store(conn).clear_confirmation(tid)
                chat_store(conn).save(st)
            _resolve_card(conn, card, f"{coordinator_id} booked {shp['shipment_id']} on {s['dock_code']} "
                                      f"{s['start_hhmm']}")
    return {"status": "COMMITTED", "appointment_id": res["appointment_id"], "slot": s,
            "reason": f"{coordinator_id} booked {shp['shipment_id']} on {s['dock_code']} {s['start_hhmm']}",
            "card": _get_card(conn, card["card_id"])}


def _reply_thread(conn: sqlite3.Connection, card: dict[str, Any]) -> str | None:
    tid = card["payload"].get("thread_id")
    if not tid and card.get("escalation_id"):
        e = row(conn, "SELECT thread_id FROM escalations WHERE escalation_id=?", (card["escalation_id"],))
        tid = e["thread_id"] if e else None
    if not tid and card.get("shipment_id"):
        t = row(conn, "SELECT thread_id FROM chat_threads WHERE shipment_id=? ORDER BY opened_at DESC LIMIT 1",
                (card["shipment_id"],))
        tid = t["thread_id"] if t else None
    return tid


def decide_card(conn: sqlite3.Connection, card_id: str, *, action: str, coordinator_id: str, facility_id: str,
                candidate_slot_id: str | None = None, fingerprint: str | None = None, text: str | None = None,
                move_ids: list[str] | None = None, slot_id: str | None = None, ignore_finish: bool = False,
                now: datetime | None = None) -> dict[str, Any]:
    now = _now(now)
    card = _get_card(conn, card_id)
    if card is None:
        return {"status": "NOT_FOUND", "reason": "That card does not exist."}
    if card["facility_id"] != facility_id:
        return {"status": "FORBIDDEN", "reason": "That card belongs to another facility."}
    if card["status"] != "OPEN":
        return {"status": "REFUSED", "reason": f"{card['slip_no']} is already resolved.", "card": card}
    kind = card["kind"]

    if kind == "REPLAN_PROPOSAL":
        from . import scheduler  # facility scheduler; imported here because it imports this module
        return scheduler.decide_plan_card(conn, card, action=action, coordinator_id=coordinator_id,
                                          move_ids=move_ids, now=now)

    if kind in CRITICAL_CARD_KINDS and action == "approve_move":
        if "candidates" not in card["payload"]:
            return {"status": "REFUSED", "reason": "This card has no berths to move to.", "card": card}
        if not candidate_slot_id or not fingerprint:
            return {"status": "REFUSED", "reason": "Pick a slot on the card first.", "card": card}
        return _execute_swap(conn, card, candidate_slot_id, fingerprint, coordinator_id, now)

    elif kind == "APPROVAL_REQUIRED" and action in ("approve", "reject"):
        if not card.get("appointment_id"):
            return {"status": "REFUSED", "reason": "This card has no booking attached.", "card": card}
        fn = approve_pending if action == "approve" else reject_pending
        res = fn(conn, card["appointment_id"], coordinator_id=coordinator_id, now=now)
        if res["status"] == "NOT_FOUND":
            return {"status": "NOT_FOUND", "reason": "The booking on this card no longer exists.", "card": card}
        return {**res, "card": _get_card(conn, card_id)}

    elif kind == "BOOKING_INVALIDATED" and action in ("rebook", "keep"):
        if action == "keep":
            with _txn(conn):
                _resolve_card(conn, card, f"{coordinator_id} is handling this booking manually")
            return {"status": "COMMITTED", "card": _get_card(conn, card_id)}
        shp = load_shipment(conn, card["shipment_id"])
        if shp is None:
            return {"status": "NOT_FOUND", "reason": "The load on this card no longer exists.", "card": card}
        cons = default_constraints(conn, shp)
        opts = search_options(conn, shp["shipment_id"], cons, now=now, limit=0)["options"]
        opts = [o for o in opts if not o["needs_approval"]]
        if not opts:
            return {"status": "REFUSED", "reason": "Not committed: no compatible free slot is left today.",
                    "card": card}
        res = book_slot(conn, shipment_id=shp["shipment_id"], slot_id=opts[0]["slot_id"], cons=cons,
                        source="MANUAL_OVERRIDE", now=now)
        if res["status"] != "BOOKED":
            return {"status": "REFUSED", "reason": "Not committed: " + res["summary"], "card": card}
        with _txn(conn):
            s = res["slot"]
            notify_driver(conn, shp["shipment_id"],
                          f"Your earlier slot can't be used because of a dock problem. The coordinator booked you on "
                          f"{s['dock_code']} at {s['start_hhmm']}–{s['end_hhmm']}.")
            _resolve_card(conn, card, f"{coordinator_id} rebooked {shp['shipment_id']} on {s['dock_code']} "
                                      f"{s['start_hhmm']}")
        return {"status": "COMMITTED", "appointment_id": res["appointment_id"], "card": _get_card(conn, card_id)}

    elif kind in BOOK_CARD_KINDS and action == "book_for_driver":
        return _book_for_driver(conn, card, slot_id, bool(ignore_finish), coordinator_id, now)

    elif kind in ("NO_FEASIBLE_SLOT", "AGENT_FAILURE", "SAFETY", "DRIVER_REQUEST", "STALLED_REQUEST") \
            and action in ("reply", "resolve"):
        if action == "resolve":
            with _txn(conn):
                _resolve_card(conn, card, f"Resolved by {coordinator_id}")
            return {"status": "COMMITTED", "card": _get_card(conn, card_id)}
        if not text or not text.strip():
            return {"status": "REFUSED", "reason": "Write a reply first.", "card": card}
        tid = _reply_thread(conn, card)
        thread = row(conn, "SELECT driver_id FROM chat_threads WHERE thread_id=?", (tid,)) if tid else None
        with _txn(conn):
            if thread is not None:
                msg_id = _new_id("MSG-", 5)
                chat_store(conn).append(ChatMessage(msg_id, tid, "OPERATIONS", text.strip(), clock.iso(now),
                                                    sender_ref=coordinator_id))
                record_event(conn, "chat.message", card["facility_id"],
                             {"driver_id": thread["driver_id"], "thread_id": tid,
                              "message_id": msg_id, "shipment_id": card.get("shipment_id"),
                              "text": f"{coordinator_id} replied on {card['slip_no']}: {text.strip()}"})
            elif card.get("shipment_id"):
                notify_driver(conn, card["shipment_id"], text.strip())
            else:
                return {"status": "REFUSED", "reason": "There is no driver conversation to reply to.", "card": card}
        return {"status": "COMMITTED", "card": _get_card(conn, card_id)}

    return {"status": "REFUSED", "reason": f"'{action}' is not an action for this card.", "card": card}


# --------------------------------------------------------------------------------------------
# Invalidated bookings, board, log, bootstrap, integrity
# --------------------------------------------------------------------------------------------

def detect_invalidated(conn: sqlite3.Connection, facility_id: str, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """CONFIRMED bookings whose dock now has a blocking event, truck not yet docked: one card each."""
    now = _now(now)
    ctx = _load_ctx(conn, facility_id)
    opened: list[dict[str, Any]] = []
    appts = rows(conn, _APPT_SQL + " LEFT JOIN facility_checkins fc ON fc.shipment_id = a.shipment_id "
                                   "WHERE sl.facility_id=? AND a.appointment_status='CONFIRMED' AND a.is_current=1 "
                                   "AND fc.dock_in_ts IS NULL ORDER BY sl.slot_start_ts", (facility_id,))
    for a in appts:
        if row(conn, "SELECT 1 AS x FROM coordinator_cards WHERE kind='BOOKING_INVALIDATED' AND appointment_id=?",
               (a["appointment_id"],)):
            continue
        shp = load_shipment(conn, a["shipment_id"])
        slot = _slot(conn, a["slot_id"])
        assert shp is not None and slot is not None
        cons = default_constraints(conn, shp)
        chk = _check(ctx, shp, slot, cons, now, ignore_occupancy=True)
        events = [r for r in chk.reasons if r["code"] == "DOCK_EVENT"]
        if not events:
            continue
        label = f"{a['dock_code']} {clock.hhmm(a['start'])}"
        search = _search(conn, shp, cons, now, 1)
        with _txn(conn):
            card = open_card(conn, kind="BOOKING_INVALIDATED", priority="HIGH", facility_id=facility_id,
                             shipment_id=a["shipment_id"], appointment_id=a["appointment_id"],
                             title=f"{a['shipment_id']} · {label} can't be used: {events[0]['text']}",
                             payload={"facts": f"{shp['product_category']}, {_kg(int(shp['load_weight_kg']))}, "
                                               f"{shp['priority_code']} priority, booked on {label}. "
                                               + (f"Best free slot now: {search['options'][0]['dock_code']} "
                                                  f"{search['options'][0]['start_hhmm']}." if search["options"]
                                                  else "No free compatible slot is left today."),
                                      "flags": [{"text": r["text"], "warn": True} for r in chk.physical],
                                      "focus_slot_ids": [a["slot_id"]] + ([search["options"][0]["slot_id"]]
                                                                         if search["options"] else []),
                                      "details": {"shipment_id": a["shipment_id"],
                                                  "appointment_id": a["appointment_id"], "slot": _slot_out(slot)},
                                      "suggested": search["options"][0] if search["options"] else None,
                                      "constraints": cons.to_json()})
            notify_driver(conn, a["shipment_id"],
                          f"Your {label} slot is affected: {events[0]['text']} The coordinator is arranging a new "
                          f"dock for you and will confirm here.")
            record_event(conn, "appointment.invalidated", facility_id,
                         {"appointment_id": a["appointment_id"], "shipment_id": a["shipment_id"],
                          "driver_id": shp["driver_id"], "slot_id": a["slot_id"], "card_id": card["card_id"],
                          "text": f"{a['shipment_id']} booking on {label} invalidated by a dock event"})
        opened.append(card)
    return opened


def _holder_status(status: str) -> str:
    return {"IN_PROGRESS": "in_progress", "CONFIRMED": "confirmed", "PENDING_CONFIRMATION": "pending",
            "COMPLETED": "completed", "CANCELLED": "cancelled", "NO_SHOW": "no_show",
            "REJECTED": "cancelled"}[status]


def board(conn: sqlite3.Connection, facility_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    now = _now(now)
    f = row(conn, "SELECT facility_id, facility_name, open_time, close_time FROM facilities WHERE facility_id=?",
            (facility_id,))
    if f is None:
        raise KeyError(f"unknown facility {facility_id}")
    ctx = _load_ctx(conn, facility_id)
    docks = []
    for d in ctx.docks:
        active_event = None
        for e in ctx.events.get(d["dock_id"], []):
            if e["event_type"] in BLOCKING_EVENTS:
                e0, e1 = _event_window(e, ctx.events[d["dock_id"]])
                if e0 <= now and (e1 is None or now < e1):
                    active_event = {"event_type": e["event_type"], "until_hhmm": clock.hhmm(e1) if e1 else None,
                                    "reason": e["reason"]}
        docks.append({"dock_id": d["dock_id"], "code": d["dock_code"], "type": d["dock_type"],
                      "max_kg": d["max_kg"], "status": d["dock_status"], "event": active_event})

    by_slot: dict[str, list[dict[str, Any]]] = {}
    for a in rows(conn, """SELECT a.appointment_id, a.slot_id, a.shipment_id, a.appointment_status, a.updated_at,
                                  s.priority_code, s.product_category, s.load_weight_kg, s.required_dock_type
                           FROM appointments a JOIN shipments s ON s.shipment_id = a.shipment_id
                           JOIN appointment_slots sl ON sl.slot_id = a.slot_id
                           WHERE sl.facility_id=? ORDER BY a.updated_at DESC""", (facility_id,)):
        by_slot.setdefault(a["slot_id"], []).append(a)

    def pick(appts: list[dict[str, Any]]) -> dict[str, Any] | None:
        for group in (ACTIVE, ("COMPLETED",), ("CANCELLED", "NO_SHOW", "REJECTED")):
            for a in appts:
                if a["appointment_status"] in group:
                    return a
        return None

    slots = []
    for s in rows(conn, _SLOT_SQL + " WHERE sl.facility_id=? ORDER BY dk.dock_code, sl.slot_start_ts", (facility_id,)):
        h = pick(by_slot.get(s["slot_id"], []))
        slots.append({"slot_id": s["slot_id"], "dock_code": s["dock_code"], "start": s["start"], "end": s["end"],
                      "start_hhmm": clock.hhmm(s["start"]), "end_hhmm": clock.hhmm(s["end"]),
                      "slot_status": s["slot_status"], "block_reason": s["block_reason"],
                      "holder": ({"shipment_id": h["shipment_id"], "appointment_id": h["appointment_id"],
                                  "status": _holder_status(h["appointment_status"]), "priority": h["priority_code"],
                                  "product": h["product_category"], "load_kg": h["load_weight_kg"],
                                  "dock_type": DOCK_WORD[h["required_dock_type"]]}
                                 if h else None)})

    dock_events = [{"dock_code": d["dock_code"], "event_type": e["event_type"], "start": e["event_start_ts"],
                    "end": e["event_end_ts"], "start_hhmm": clock.hhmm(e["event_start_ts"]),
                    "end_hhmm": clock.hhmm(e["event_end_ts"]) if e["event_end_ts"] else None, "reason": e["reason"]}
                   for d in ctx.docks for e in ctx.events.get(d["dock_id"], [])]

    waitlist = []
    for r in rows(conn, f"""SELECT s.shipment_id FROM shipments s
                            WHERE s.destination_facility_id=? AND s.current_status NOT IN ('COMPLETED','CANCELLED')
                              AND NOT EXISTS (SELECT 1 FROM appointments a WHERE a.shipment_id = s.shipment_id
                                              AND a.is_current=1 AND a.appointment_status IN {ACTIVE_SQL})
                            ORDER BY s.shipment_id""", (facility_id,)):
        shp = load_shipment(conn, r["shipment_id"])
        assert shp is not None
        dock_word = DOCK_WORD[shp["required_dock_type"]].capitalize()
        if shp["checkin"] and shp["checkin"].get("gate_in_ts"):
            note = f"At the gate since {clock.hhmm(shp['checkin']['gate_in_ts'])}"
        elif shp["pending_request"]:
            note = "Waiting for approval"
        else:
            last = row(conn, "SELECT cancellation_reason, appointment_status FROM appointments WHERE shipment_id=? "
                             "ORDER BY updated_at DESC LIMIT 1", (shp["shipment_id"],))
            note = {"CONFIRMATION_EXPIRED": "Request lapsed without confirmation",
                    "REJECTED_BY_COORDINATOR": "Request not approved"}.get(
                (last or {}).get("cancellation_reason") or "", "Needs a slot")
            if last and last["appointment_status"] == "NO_SHOW":
                note = "Missed its slot"
        waitlist.append({"shipment_id": shp["shipment_id"], "priority": shp["priority_code"],
                         "load": f"{dock_word} · {_kg(int(shp['load_weight_kg']))}", "eta_hhmm": shp["eta_hhmm"],
                         "note": note})

    return {"facility": {"id": f["facility_id"], "name": f["facility_name"], "open": f["open_time"],
                         "close": f["close_time"]},
            "day": f"{now.strftime('%a')} {now.day} {now.strftime('%b')}", "now": clock.iso(now),
            "now_hhmm": clock.hhmm(now), "docks": docks, "slots": slots, "dock_events": dock_events,
            "waitlist": waitlist}


def log(conn: sqlite3.Connection, facility_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    out = []
    for r in rows(conn, "SELECT event_id, ts, kind, sim, payload_json FROM event_log "
                        "WHERE facility_id=? OR facility_id IS NULL ORDER BY event_id DESC LIMIT ?",
                  (facility_id, limit)):
        payload = json.loads(r["payload_json"])
        out.append({"event_id": r["event_id"], "ts": r["ts"], "hhmm": clock.hhmm(r["ts"]), "kind": r["kind"],
                    "sim": bool(r["sim"]), "text": payload.get("text") or r["kind"]})
    return out


def bootstrap(conn: sqlite3.Connection, *, now: datetime | None = None) -> dict[str, Any]:
    """One-time start-of-demo pass over the seeded state. Safe to call again (no second effect)."""
    now = _now(now)
    if _meta(conn, "bootstrapped"):
        return {"already": True, "bootstrapped_at": _meta(conn, "bootstrapped")}
    summary: dict[str, Any] = {"already": False, "expired": [], "invalidated": [], "escalated": []}
    summary["expired"] = [e["appointment_id"] for e in expire_pending(conn, now=now)]
    for f in rows(conn, "SELECT facility_id FROM facilities WHERE active_flag=1 ORDER BY facility_id"):
        summary["invalidated"] += [c["card_id"] for c in detect_invalidated(conn, f["facility_id"], now=now)]

    for exc in rows(conn, "SELECT * FROM driver_exceptions WHERE exception_status='ESCALATED' "
                          "AND shipment_id IS NOT NULL ORDER BY reported_at"):
        if row(conn, "SELECT 1 AS x FROM coordinator_cards WHERE shipment_id=? AND status='OPEN'",
               (exc["shipment_id"],)):
            continue
        shp = load_shipment(conn, exc["shipment_id"])
        if shp is None:
            continue
        cons = default_constraints(conn, shp)
        search = search_options(conn, exc["shipment_id"], cons, now=now)
        res = escalate(conn, reason_code="NO_FEASIBLE_SLOT" if not search["options"] else "DRIVER_ESCALATED",
                       shipment_id=exc["shipment_id"], driver_id=exc["driver_id"], thread_id=exc["thread_id"],
                       cons=cons, search=search, summary=exc["description"], transcript=None, suggested_action=None)
        summary["escalated"].append({"shipment_id": exc["shipment_id"], "escalation_id": res["escalation_id"],
                                     "card_id": res["card"]["card_id"]})

    with _txn(conn):
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('bootstrapped', ?)", (clock.iso(now),))
    return summary


def integrity_report(conn: sqlite3.Connection) -> dict[str, Any]:
    multi_slot = rows(conn, f"SELECT slot_id, COUNT(*) AS n FROM appointments WHERE appointment_status IN {ACTIVE_SQL} "
                            f"GROUP BY slot_id HAVING COUNT(*) > 1")
    multi_ship = rows(conn, f"SELECT shipment_id, COUNT(*) AS n FROM appointments WHERE is_current=1 "
                            f"AND appointment_status IN {ACTIVE_SQL} GROUP BY shipment_id HAVING COUNT(*) > 1")
    return {"slots_with_multiple_active": len(multi_slot), "shipments_with_multiple_current": len(multi_ship),
            "double_bookings": len(multi_slot), "details": {"slots": multi_slot, "shipments": multi_ship},
            "ok": not multi_slot and not multi_ship}
