"""The agent's tool registry. Read tools plus `escalate`; nothing here can book, cancel or approve.

Every tool is a LangChain StructuredTool with a pydantic args schema, built per turn as a closure over a ToolSession:
the driver id, thread and conversation come from the signed-in session, never from the model (M1). Arguments are
validated twice: by the schema (types, HH:MM, enums) and by the tool (the load must be the driver's own; eta and
latest_finish must be values the driver gave or the system holds). A rejected call raises ToolError, which the
agent returns to the model as an error message.

Side effects, none of which touch capacity (appointments):
  search_options  records the driver's ETA (eta_updates DRIVER_DECLARED, driver_exceptions upsert, eta.updated event)
                  and, when there are options, the offer (offer_log) so a later Book tap can be validated against it.
  escalate        opens the coordinator card and escalation record (once per turn).
Both are delegated to orchestrator callbacks (on_search / on_escalate) so this module never imports the booking path.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Literal, Optional

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, field_validator

from .. import clock, engine, scheduler
from ..db import row
from ..engine import Constraints
from .extraction import _hhmm

TOOL_NAMES = ("get_driver_context", "get_shipment", "check_current_slot", "search_options", "get_booking_status",
              "facility_plan_hint", "escalate")
WRITE_TOOLS = ("escalate",)                      # the only write; it opens a card, it never books
COORDINATOR_TOOLS = ("get_driver_context", "get_shipment", "get_booking_status", "facility_plan_hint", "escalate")
MAX_OPTIONS_SHOWN = 6

ReasonCode = Literal["SAFETY", "DRIVER_REQUEST", "CANCEL_REQUEST", "NO_FEASIBLE_SLOT", "PENALTY_OR_COMPENSATION",
                     "CONTRADICTORY_DATA", "REGULATED_LOAD", "OTHER"]
Confidence = Literal["HIGH", "MEDIUM", "LOW"]


class ToolError(ValueError):
    """A call the tool refuses. The message goes back to the model; nothing was done."""


@dataclass
class ToolSession:
    conn: sqlite3.Connection
    driver_id: str
    thread_id: str
    now: datetime
    own: dict[str, dict[str, Any]]                    # shipment_id -> load (all of the driver's loads)
    active_ids: list[str]
    allowed_etas: dict[str, dict[str, tuple[str, str]]]   # shipment_id -> {"HH:MM": (confidence, "driver"|"system")}
    allowed_finishes: dict[str, set[str]]             # shipment_id -> {"HH:MM", "none"}
    finish_for: Callable[[str], Optional[datetime] | str]   # conversation/DB latest finish for a load ("none" = no limit)
    context: Callable[[], dict[str, Any]]
    on_search: Callable[[dict[str, Any], Constraints, dict[str, Any], str], Optional[str]]
    on_escalate: Callable[[str, str, Optional[dict[str, Any]]], dict[str, Any]]
    read_only: bool = False                           # coordinator owns the case, or no active load
    calls: list[dict[str, Any]] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    searches: list[dict[str, Any]] = field(default_factory=list)
    status_reads: list[str] = field(default_factory=list)   # loads get_booking_status was called for
    escalation: Optional[dict[str, Any]] = None
    focus: Optional[str] = None

    def load(self, shipment_id: str, *, active: bool = False) -> dict[str, Any]:
        sid = (shipment_id or "").strip().upper()
        sid = next((s for s, v in self.own.items() if sid in (s, v["order_reference"].upper())), sid)
        if sid not in self.own:
            raise ToolError(f"{shipment_id} is not one of this driver's loads. Own loads: {', '.join(self.active_ids)}")
        if active and sid not in self.active_ids:
            raise ToolError(f"{sid} is closed ({self.own[sid]['current_status']}); no slot can be checked for it")
        shp = engine.load_shipment(self.conn, sid)
        assert shp is not None
        return shp

    def constraints(self, shp: dict[str, Any], eta: str, latest_finish: Optional[str]) -> tuple[Constraints, str]:
        """Constraints from validated values. Returns (constraints, origin): 'driver' when the arrival is one the
        driver gave in this conversation, 'system' when it is the ETA the database already holds."""
        sid = shp["shipment_id"]
        allowed = self.allowed_etas.get(sid, {})
        if eta not in allowed:
            raise ToolError(f"eta {eta} is not a time the driver gave or the system holds for {sid}. "
                            f"Allowed: {sorted(allowed) or 'none (ask the driver for an arrival time)'}")
        conf, origin = allowed[eta]
        cons = engine.default_constraints(self.conn, shp)   # engine precedence: gate > override > warehouse > driver
        if cons.source in ("GATE_CHECKIN", "OPERATIONS_OVERRIDE", "WAREHOUSE_ESTIMATE"):
            origin = "system"
        else:
            cons.eta, cons.confidence = clock.at_time(self.now, *map(int, eta.split(":"))), conf
            cons.source = "DRIVER_DECLARED" if origin == "driver" else shp["eta_source"]
        if latest_finish is not None:
            if latest_finish not in self.allowed_finishes.get(sid, set()):
                raise ToolError(f"latest_finish {latest_finish} is not one the driver gave or the system holds. "
                                f"Allowed: {sorted(self.allowed_finishes.get(sid, set())) or 'none known'}")
            cons.latest_finish = None if latest_finish == "none" else clock.at_time(
                self.now, *map(int, latest_finish.split(":")))
        else:
            lf = self.finish_for(sid)
            if lf == "none":
                cons.latest_finish = None
            elif isinstance(lf, datetime):
                cons.latest_finish = lf
        return cons, origin


# ------------------------------------------------------------------------------------------------ args schemas

class NoArgs(BaseModel):
    pass


class ShipmentArgs(BaseModel):
    shipment_id: str = Field(description="one of the driver's own load ids (SHP####) or order references")


class SlotArgs(ShipmentArgs):
    eta: str = Field(description="arrival HH:MM, copied from allowed_etas")
    confidence: Confidence = Field(description="HIGH, MEDIUM or LOW (the system applies the confidence it holds)")
    latest_finish: Optional[str] = Field(None, description="HH:MM or 'none', copied from allowed_finishes; omit to "
                                                           "use what the system holds")

    @field_validator("eta")
    @classmethod
    def _eta(cls, v: str) -> str:
        out = _hhmm(v)
        if out is None:
            raise ValueError("eta is required (HH:MM)")
        return out

    @field_validator("latest_finish")
    @classmethod
    def _lf(cls, v: Optional[str]) -> Optional[str]:
        if v is None or str(v).strip().lower() == "none":
            return None if v is None else "none"
        return _hhmm(v)


class EscalateArgs(BaseModel):
    reason_code: ReasonCode
    summary: str = Field(min_length=3, max_length=400, description="one or two sentences for the coordinator")


# ------------------------------------------------------------------------------------------------ views

def _slot_text(a: dict[str, Any] | None) -> str | None:
    return f"{a['dock_code']} {a['start_hhmm']}–{a['end_hhmm']}" if a else None


def _load_view(shp: dict[str, Any]) -> dict[str, Any]:
    a, p = shp.get("appointment"), shp.get("pending_request")
    return {"shipment_id": shp["shipment_id"], "order_reference": shp["order_reference"],
            "status": shp["current_status"], "priority": shp["priority_code"],
            "product": shp["product_category"], "load_kg": shp["load_weight_kg"],
            "dock_type": shp["required_dock_type"], "reefer": bool(shp["temperature_control_required"]),
            "unload_min": shp["expected_unload_min"], "planned_eta": clock.hhmm(shp["original_eta_ts"]),
            "system_eta": shp["eta_hhmm"], "system_eta_source": shp["eta_source"],
            "booking": ({"slot": _slot_text(a), "status": a["status"]} if a else None),
            "pending_request": ({"slot": _slot_text(p), "status": p["status"]} if p else None)}


# ------------------------------------------------------------------------------------------------ registry

def build_tools(s: ToolSession) -> list[StructuredTool]:
    """The tools for one turn. A read-only session (the coordinator owns the case, or the driver has no active load)
    gets the subset without slot checks or searches."""

    def get_driver_context() -> dict[str, Any]:
        return s.context()

    def get_shipment(shipment_id: str) -> dict[str, Any]:
        shp = s.load(shipment_id)
        s.focus = s.focus or shp["shipment_id"]
        return _load_view(shp)

    def check_current_slot(shipment_id: str, eta: str, confidence: str,
                           latest_finish: Optional[str] = None) -> dict[str, Any]:
        shp = s.load(shipment_id, active=True)
        cons, origin = s.constraints(shp, eta, latest_finish)
        cur = shp.get("appointment")
        out: dict[str, Any] = {"shipment_id": shp["shipment_id"], "eta_used": clock.hhmm(cons.eta),
                               "confidence": cons.confidence, "eta_source": cons.source,
                               "latest_finish": clock.hhmm(cons.latest_finish) if cons.latest_finish else None}
        if not cur:
            out.update(has_booking=False, fits=False, reasons=["No current booking for this load."])
        else:
            chk = engine.check_slot(s.conn, shp, cur["slot_id"], cons, now=s.now)
            out.update(has_booking=True, slot=_slot_text(cur), booking_status=cur["status"], fits=chk.ok,
                       reasons=[r["text"] for r in chk.reasons])
        s.focus = shp["shipment_id"]
        s.checks.append({**out, "slot_id": cur["slot_id"] if cur else None, "cons": cons, "origin": origin})
        return out

    def search_options(shipment_id: str, eta: str, confidence: str,
                       latest_finish: Optional[str] = None) -> dict[str, Any]:
        shp = s.load(shipment_id, active=True)
        cons, origin = s.constraints(shp, eta, latest_finish)
        search = engine.search_options(s.conn, shp["shipment_id"], cons, now=s.now)
        offer_id = s.on_search(shp, cons, search, origin)
        s.focus = shp["shipment_id"]
        s.searches.append({"shipment_id": shp["shipment_id"], "cons": cons, "search": search, "offer_id": offer_id,
                           "origin": origin})
        opts = search["options"][:MAX_OPTIONS_SHOWN]
        return {"shipment_id": shp["shipment_id"], "offer_id": offer_id, "as_of": search["as_of_hhmm"],
                "eta_used": clock.hhmm(cons.eta), "confidence": cons.confidence,
                "latest_finish": clock.hhmm(cons.latest_finish) if cons.latest_finish else None,
                "options": [{"n": i + 1, "dock_code": o["dock_code"], "start_hhmm": o["start_hhmm"],
                             "end_hhmm": o["end_hhmm"], "needs_approval": o["needs_approval"], "why": o.get("why")}
                            for i, o in enumerate(opts)],
                "total_feasible": search["total_feasible"],
                "rejected_reasons": sorted({r["code"] for rej in search["rejected"] for r in rej["reasons"]})[:8],
                "note": "Showing options reserves nothing. Only the driver's Book tap or confirmation books."}

    def get_booking_status(shipment_id: str) -> dict[str, Any]:
        shp = s.load(shipment_id)
        s.focus = s.focus or shp["shipment_id"]
        s.status_reads.append(shp["shipment_id"])
        open_card = row(s.conn, "SELECT slip_no FROM coordinator_cards WHERE shipment_id=? AND status='OPEN' "
                                "ORDER BY created_at DESC LIMIT 1", (shp["shipment_id"],))
        return {**_load_view(shp), "coordinator_case_open": bool(open_card)}

    def facility_plan_hint(shipment_id: str) -> dict[str, Any]:
        shp = s.load(shipment_id, active=True)
        hint = scheduler.plan_hint(s.conn, shp["shipment_id"], now=s.now)
        if hint is None:
            return {"shipment_id": shp["shipment_id"], "placed": False, "reasons": ["no plan for this load"]}
        keep = ("placed", "shipment_id", "dock_code", "start_hhmm", "end_hhmm", "status", "reason", "reasons")
        return {k: hint[k] for k in keep if k in hint} | {"note": "A suggestion only. It books nothing."}

    def escalate(reason_code: str, summary: str) -> dict[str, Any]:
        if s.escalation is not None:
            return {"already_escalated": True, "slip_no": s.escalation.get("slip_no")}
        last = s.searches[-1] if s.searches else None
        s.escalation = s.on_escalate(reason_code, summary, last)
        return {"escalated": True, "reason_code": reason_code, "slip_no": s.escalation.get("slip_no")}

    specs: list[tuple[Callable[..., Any], type[BaseModel], str]] = [
        (get_driver_context, NoArgs, "The signed-in driver's loads and today's conversation facts."),
        (get_shipment, ShipmentArgs, "Details of one of the driver's own loads."),
        (check_current_slot, SlotArgs, "Does the load's current booking still fit this arrival? Read-only."),
        (search_options, SlotArgs, "Feasible dock slots for this arrival, best first. Records the driver's ETA and "
                                   "the offer. Reserves and books nothing."),
        (get_booking_status, ShipmentArgs, "Current booking and pending request of one of the driver's loads."),
        (facility_plan_hint, ShipmentArgs, "Read-only facility re-plan suggestion for one load."),
        (escalate, EscalateArgs, "Hand this case to the human coordinator (opens a card). The only write tool."),
    ]
    allowed = COORDINATOR_TOOLS if s.read_only else TOOL_NAMES
    return [StructuredTool.from_function(func=fn, name=fn.__name__, description=desc, args_schema=schema)
            for fn, schema, desc in specs if fn.__name__ in allowed]
